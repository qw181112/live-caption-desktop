"""
Ultra-Lightweight Local HTTP Sync Bridge (127.0.0.1:18765)
Connects Chrome Extension (YouTube & Bilibili <video> playback time) with the
Windows Desktop App so pre-translated subtitles stay 0ms-synced across pause,
scrubbing, seeking, and playback speed changes.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from hsr_textmap_sync import get_hsr_textmap_index
from screen_translator import (
    compute_frame_diff,
    crop_video_dialogue_from_jpeg,
    run_local_ja_ocr,
    translate_game_dialogue_frame_sync,
)
from vod_pipeline import get_cache_path, load_cached_subtitles


SYNC_BRIDGE_PORT = 18765

_chrome_logger_lock = threading.Lock()
_chrome_logger: Optional[logging.Logger] = None


def _get_chrome_logger() -> logging.Logger:
    global _chrome_logger
    with _chrome_logger_lock:
        if _chrome_logger is not None:
            return _chrome_logger
        log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "chrome_bridge.log")
        logger = logging.getLogger("live_caption.chrome_bridge")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not logger.handlers:
            handler = RotatingFileHandler(
                log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
            )
            handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
            logger.addHandler(handler)
        _chrome_logger = logger
        return logger


class SyncBridgeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.browser_url: str = ""
        self.browser_video_id: str = ""
        self.browser_title: str = ""
        self.current_time: float = 0.0
        self.paused: bool = True
        self.last_ping: float = 0.0
        self.browser_tabs: dict = {}

        self.active_video_id: str = ""
        self.active_cues: list = []
        self.cues_version: int = 0
        self.translated_count: int = 0
        self.total_cues: int = 0
        self.display_mode: str = "both"  # browser_bar | desktop_overlay | both
        self.bilingual: bool = False
        self.job_video_id: str = ""
        self.job_status: str = "idle"  # idle | running | ready | error
        self.job_progress: int = 0
        self.job_message: str = "待命中"

        self.on_sync_cb: Optional[Callable[[dict], None]] = None
        self.on_trigger_pretranslate_cb: Optional[Callable[[str], None]] = None

        # Dual-track in-game dialogue box vision translation (Scheme 2)
        self.game_ocr_enabled: bool = False
        self.game_dialogue_text: str = ""
        self.game_dialogue_video_id: str = ""
        self.game_dialogue_updated_at: float = 0.0
        self.get_ocr_context_cb: Optional[Callable[[], tuple]] = None  # returns (api_key, glossary_prompt)
        self.on_ocr_log_cb: Optional[Callable[[str], None]] = None
        self._ocr_busy: bool = False
        self._ocr_last_thumb = None
        self._ocr_cache: OrderedDict = OrderedDict()  # thumb_hash -> translated text


def _thumb_dhash(thumb) -> str:
    """Computes a compact 64-bit difference hash from a 64x32 grayscale thumb for instant replay cache."""
    if thumb is None:
        return ""
    try:
        # Downsample 64x32 -> 9x8 by stride
        small = thumb[::4, ::7][:8, :9]
        bits = (small[:, 1:] > small[:, :-1]).flatten()
        val = 0
        for b in bits:
            val = (val << 1) | int(bool(b))
        return f"{val:016x}"
    except Exception:
        return ""


class LocalSyncBridgeServer:
    def __init__(self, state: SyncBridgeState, port: int = SYNC_BRIDGE_PORT):
        self.state = state
        self.port = port
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        if self._server is not None:
            return True
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return  # Keep console clean

            def _send_json(self, code: int, payload: dict):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self):
                self._send_json(200, {"ok": True})

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/status":
                    qs = parse_qs(parsed.query)
                    q_vid = (qs.get("video_id") or [""])[0].strip()
                    with state.lock:
                        payload = {
                            "ok": True,
                            "active_video_id": state.active_video_id,
                            "display_mode": state.display_mode,
                            "bilingual": state.bilingual,
                            "game_ocr_enabled": state.game_ocr_enabled,
                            "game_dialogue_text": state.game_dialogue_text,
                            "game_dialogue_video_id": state.game_dialogue_video_id,
                            "job_video_id": state.job_video_id,
                            "job_status": state.job_status,
                            "job_progress": state.job_progress,
                            "job_message": state.job_message,
                            "cue_count": len(state.active_cues),
                            "cues_version": state.cues_version,
                            "translated_count": state.translated_count,
                            "total_cues": state.total_cues,
                        }
                        is_q_running = bool(q_vid and state.job_status == "running" and state.job_video_id == q_vid)
                        is_q_active = bool(q_vid and state.active_video_id == q_vid and state.active_cues)
                        active_len = len(state.active_cues)
                        active_done = state.translated_count
                        active_total = state.total_cues or active_len

                    if q_vid:
                        tab_cached = False
                        tab_cues = 0
                        tab_translated = 0
                        if is_q_running:
                            tab_cues = active_total if is_q_active else 0
                            tab_translated = active_done if is_q_active else 0
                        elif is_q_active:
                            tab_cached = True
                            tab_cues = active_len
                            tab_translated = active_len
                        else:
                            cached = load_cached_subtitles(q_vid)
                            if cached and cached.get("cues"):
                                tab_cached = True
                                tab_cues = len(cached["cues"])
                                tab_translated = tab_cues
                        payload["tab_video_id"] = q_vid
                        payload["tab_video_is_running"] = is_q_running
                        payload["tab_video_cached"] = tab_cached
                        payload["tab_video_cues"] = tab_cues
                        payload["tab_video_translated"] = tab_translated

                    self._send_json(200, payload)
                    return

                if parsed.path == "/subtitles":
                    qs = parse_qs(parsed.query)
                    vid = (qs.get("video_id") or [""])[0].strip()
                    with state.lock:
                        if vid and vid == state.active_video_id and state.active_cues:
                            self._send_json(200, {
                                "found": True,
                                "video_id": vid,
                                "display_mode": state.display_mode,
                                "bilingual": state.bilingual,
                                "cues_version": state.cues_version,
                                "translated_count": state.translated_count,
                                "total_cues": state.total_cues or len(state.active_cues),
                                "is_partial": state.job_status == "running",
                                "cues": state.active_cues,
                            })
                            return
                        dm = state.display_mode
                        bi = state.bilingual
                    cached = load_cached_subtitles(vid)
                    if cached and cached.get("cues"):
                        with state.lock:
                            state.active_video_id = vid
                            state.active_cues = cached["cues"]
                            state.cues_version += 1
                            state.translated_count = len(cached["cues"])
                            state.total_cues = len(cached["cues"])
                            ver = state.cues_version
                        self._send_json(200, {
                            "found": True,
                            "video_id": vid,
                            "title": cached.get("title", ""),
                            "display_mode": dm,
                            "bilingual": bi,
                            "cues_version": ver,
                            "translated_count": len(cached["cues"]),
                            "total_cues": len(cached["cues"]),
                            "is_partial": False,
                            "cues": cached["cues"],
                        })
                    else:
                        self._send_json(200, {"found": False, "video_id": vid, "cues": []})
                    return

                self._send_json(404, {"error": "not_found"})

            def do_POST(self):
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    body = {}

                if parsed.path == "/sync":
                    now_ts = time.time()
                    vid = str(body.get("video_id") or "")
                    has_disk_cache = bool(vid and get_cache_path(vid).is_file())
                    with state.lock:
                        if vid:
                            state.browser_tabs[vid] = {
                                "url": str(body.get("url") or ""),
                                "video_id": vid,
                                "title": str(body.get("title") or ""),
                                "currentTime": float(body.get("currentTime") or 0.0),
                                "paused": bool(body.get("paused", True)),
                                "last_ping": now_ts,
                                "has_cache": has_disk_cache,
                            }
                        # Prune stale tabs (> 5s without heartbeat)
                        stale_keys = [k for k, v in state.browser_tabs.items() if now_ts - v.get("last_ping", 0.0) > 5.0]
                        for k in stale_keys:
                            state.browser_tabs.pop(k, None)

                        # Choose the winning tab by priority so side-by-side Chrome windows never flicker:
                        # 1) Currently pre-translating job video
                        # 2) Playing + has subtitles
                        # 3) Playing (beats paused)
                        # 4) Has subtitles (beats untranslated)
                        def _prio(item: dict) -> tuple:
                            iv = item.get("video_id", "")
                            is_job = 1 if (state.job_status == "running" and state.job_video_id == iv) else 0
                            is_play = 0 if item.get("paused", True) else 1
                            has_sub = 1 if (item.get("has_cache") or (iv == state.active_video_id and bool(state.active_cues))) else 0
                            return (is_job, 1 if (is_play and has_sub) else 0, is_play, has_sub, item.get("last_ping", 0.0))

                        winner = max(state.browser_tabs.values(), key=_prio) if state.browser_tabs else body
                        state.browser_url = str(winner.get("url") or "")
                        state.browser_video_id = str(winner.get("video_id") or "")
                        state.browser_title = str(winner.get("title") or "")
                        state.current_time = float(winner.get("currentTime") or 0.0)
                        state.paused = bool(winner.get("paused", True))
                        state.last_ping = now_ts
                        cb = state.on_sync_cb
                        winner_payload = dict(winner)
                        resp = {
                            "ok": True,
                            "active_video_id": state.active_video_id,
                            "cues_version": state.cues_version,
                            "translated_count": state.translated_count,
                            "total_cues": state.total_cues,
                            "display_mode": state.display_mode,
                            "bilingual": state.bilingual,
                            "game_ocr_enabled": state.game_ocr_enabled,
                            "game_dialogue_text": state.game_dialogue_text,
                            "game_dialogue_video_id": state.game_dialogue_video_id,
                            "job_video_id": state.job_video_id,
                            "job_status": state.job_status,
                            "job_progress": state.job_progress,
                            "job_message": state.job_message,
                        }
                    if cb:
                        try:
                            cb(winner_payload)
                        except Exception:
                            pass
                    self._send_json(200, resp)
                    return

                if parsed.path == "/start_pretranslate":
                    url = str(body.get("url") or "").strip()
                    with state.lock:
                        cb = state.on_trigger_pretranslate_cb
                    if url and cb:
                        try:
                            cb(url)
                        except Exception:
                            pass
                        self._send_json(200, {"ok": True, "started": True})
                    else:
                        self._send_json(400, {"ok": False, "error": "missing_url"})
                    return

                if parsed.path == "/game_dialogue_frame":
                    with state.lock:
                        enabled = state.game_ocr_enabled
                        cur_text = state.game_dialogue_text
                        ctx_cb = state.get_ocr_context_cb
                        log_cb = state.on_ocr_log_cb
                    if not enabled:
                        self._send_json(200, {"ok": True, "enabled": False, "dialogue_text": ""})
                        return

                    img_data_url = str(body.get("image") or "")
                    rect = body.get("rect") or {}
                    vid = str(body.get("video_id") or "")
                    title = str(body.get("title") or "")
                    if not img_data_url:
                        self._send_json(400, {"ok": False, "error": "missing_image"})
                        return

                    try:
                        b64_part = img_data_url.split(",", 1)[1] if "," in img_data_url else img_data_url
                        full_jpg = base64.b64decode(b64_part)
                    except Exception:
                        self._send_json(400, {"ok": False, "error": "invalid_image"})
                        return

                    cropped_jpg, thumb = crop_video_dialogue_from_jpeg(full_jpg, rect)
                    if not cropped_jpg or thumb is None:
                        self._send_json(200, {"ok": True, "skipped": True, "dialogue_text": cur_text})
                        return

                    hkey = f"{vid}:{_thumb_dhash(thumb)}"
                    with state.lock:
                        if hkey in state._ocr_cache:
                            cached_txt = state._ocr_cache[hkey]
                            state._ocr_cache.move_to_end(hkey)
                            state.game_dialogue_text = cached_txt
                            state.game_dialogue_video_id = vid
                            state.game_dialogue_updated_at = time.time()
                            state._ocr_last_thumb = thumb
                            self._send_json(200, {"ok": True, "cached": True, "dialogue_text": cached_txt})
                            return

                        diff = compute_frame_diff(state._ocr_last_thumb, thumb)
                        if diff < 0.8 and vid == state.game_dialogue_video_id:
                            self._send_json(200, {"ok": True, "skipped": True, "diff": round(diff, 2), "dialogue_text": state.game_dialogue_text})
                            return

                        if state._ocr_busy:
                            self._send_json(200, {"ok": True, "busy": True, "dialogue_text": state.game_dialogue_text})
                            return

                        state._ocr_busy = True
                        state._ocr_last_thumb = thumb
                        prev_txt = state.game_dialogue_text if vid == state.game_dialogue_video_id else ""

                    # Fast Path (~80-150ms, 0 API calls): run local RapidOCR + Official HSR TextMap synchronously
                    # so the browser receives the exact updated dialogue (or immediate clear) on THIS response!
                    tm_index = get_hsr_textmap_index()
                    tm_ready = bool(tm_index.get_stats().get("ready"))
                    is_hsr_video = any(
                        k in (title or "")
                        for k in ("スターレイル", "星穹鐵道", "崩鐵", "崩鉄", "Star Rail")
                    )

                    try:
                        ocr_lines = run_local_ja_ocr(cropped_jpg)
                    except Exception:
                        ocr_lines = None

                    if ocr_lines is not None:
                        ja_chars = sum(
                            len(re.findall(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]", ln))
                            for ln in ocr_lines
                        )
                        fast_resolved = False
                        result_txt = ""
                        if not ocr_lines or ja_chars < 3:
                            # Cutscene / CG / menu with no dialogue text -> clear gold bar immediately
                            result_txt = ""
                            fast_resolved = True
                        elif tm_ready:
                            hit = tm_index.lookup_dialogue_lines(ocr_lines)
                            if hit:
                                result_txt = hit
                                fast_resolved = True
                            elif is_hsr_video:
                                # On HSR videos with official TextMap ready, unmatched screens (party setup / combat / menus)
                                # should clear the gold bar immediately instead of stalling on cloud vision fallback.
                                result_txt = ""
                                fast_resolved = True

                        if fast_resolved:
                            with state.lock:
                                state._ocr_cache[hkey] = result_txt
                                while len(state._ocr_cache) > 120:
                                    state._ocr_cache.popitem(last=False)
                                if state.game_ocr_enabled:
                                    state.game_dialogue_text = result_txt
                                    state.game_dialogue_video_id = vid
                                    state.game_dialogue_updated_at = time.time()
                                state._ocr_busy = False
                            if result_txt and result_txt != prev_txt and log_cb:
                                log_cb(f"🎮 官方原句：{result_txt}")
                            self._send_json(200, {"ok": True, "official": True, "dialogue_text": result_txt})
                            return

                    # Async Fallback Path: Free Gemini Live API vision (for non-HSR games or unsynced lines)
                    def _ocr_worker():
                        try:
                            api_key, glossary_prompt = ctx_cb() if ctx_cb else ("", "")
                            if not api_key:
                                return
                            result_txt = translate_game_dialogue_frame_sync(
                                api_key=api_key,
                                jpeg_bytes=cropped_jpg,
                                glossary_prompt=glossary_prompt,
                                video_title=title,
                                prev_dialogue=prev_txt,
                            )
                            with state.lock:
                                state._ocr_cache[hkey] = result_txt
                                while len(state._ocr_cache) > 120:
                                    state._ocr_cache.popitem(last=False)
                                if state.game_ocr_enabled:
                                    state.game_dialogue_text = result_txt
                                    state.game_dialogue_video_id = vid
                                    state.game_dialogue_updated_at = time.time()
                            if result_txt and log_cb:
                                log_cb(f"🎮 視覺翻譯：{result_txt}")
                        except Exception as e:
                            if log_cb:
                                log_cb(f"⚠️ 遊戲畫面翻譯略過：{str(e)[:80]}")
                        finally:
                            with state.lock:
                                state._ocr_busy = False

                    threading.Thread(target=_ocr_worker, daemon=True).start()
                    self._send_json(200, {"ok": True, "queued": True, "dialogue_text": cur_text})
                    return

                if parsed.path == "/client_log":
                    events = body.get("events")
                    if not isinstance(events, list):
                        events = [body] if isinstance(body, dict) and body else []
                    logger = _get_chrome_logger()
                    written = 0
                    for ev in events[:50]:
                        if not isinstance(ev, dict):
                            continue
                        lvl = str(ev.get("level", "INFO")).upper()
                        ver = str(ev.get("ver", "")).strip()
                        vid = str(ev.get("vid", "")).strip() or "-"
                        t_val = ev.get("t")
                        t_str = f"t={float(t_val):.1f}s" if isinstance(t_val, (int, float)) else "t=-"
                        ev_name = str(ev.get("event", "log")).strip()
                        msg = str(ev.get("msg", "")).replace("\r", " ").replace("\n", " ").strip()[:400]
                        ver_tag = f"[v{ver}] " if ver else ""
                        line = f"{ver_tag}[{vid} {t_str}] [{ev_name}] {msg}"
                        if lvl == "ERROR":
                            logger.error(line)
                        elif lvl in ("WARN", "WARNING"):
                            logger.warning(line)
                        else:
                            logger.info(line)
                        written += 1
                    self._send_json(200, {"ok": True, "written": written})
                    return

                self._send_json(404, {"error": "not_found"})

        try:
            self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
            return True
        except Exception:
            self._server = None
            return False

    def stop(self):
        if self._server:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
