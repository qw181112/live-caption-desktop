"""
Hybrid A + B Video Pre-Translation Pipeline (YouTube & Bilibili -> 0ms Synced Subtitles)
- Route A (Fast Track): Extracts existing CC / auto-generated subtitles via yt-dlp in seconds.
- Route B (Raw Audio): Downloads audio via yt-dlp and transcribes with local faster-whisper
  (auto-registers NVIDIA CUDA 12 DLLs for RTX 3070 Ti / RTX GPUs; auto-falls back to CPU int8).
- Translation: 100% Free Tier Unlimited Gemini Live API (gemini-4-live) with user's JSON glossaries.
- Cache: Saves translated timeline to subtitle_cache/<video_id>.json for instant 0-second reload.
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "subtitle_cache"
CACHE_DIR.mkdir(exist_ok=True)


def extract_video_id(url: str) -> str:
    """Extracts a stable cache key from a YouTube or Bilibili URL."""
    url = (url or "").strip()
    if not url:
        return ""
    # YouTube watch?v=..., youtu.be/..., shorts/..., live/...
    m = re.search(r"(?:v=|youtu\.be/|youtube\.com/(?:shorts|live|embed)/)([A-Za-z0-9_-]{11})", url)
    if m:
        return f"yt_{m.group(1)}"
    # Bilibili BV... or av...
    m = re.search(r"(BV[0-9A-Za-z]{10})", url)
    if m:
        return f"bili_{m.group(1)}"
    m = re.search(r"bilibili\.com/video/(av\d+)", url, re.IGNORECASE)
    if m:
        return f"bili_{m.group(1).lower()}"
    # Fallback hash
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", url)[-32:]
    return f"vid_{safe}"


def get_cache_path(video_id: str) -> Path:
    CACHE_DIR.mkdir(exist_ok=True)
    return CACHE_DIR / f"{video_id}.json"


def load_cached_subtitles(video_id: str) -> Optional[dict]:
    if not video_id:
        return None
    p = get_cache_path(video_id)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_cached_subtitles(video_id: str, data: dict) -> Path:
    p = get_cache_path(video_id)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def _register_windows_nvidia_dlls(log_cb: Callable[[str], None]) -> None:
    """Registers pip-installed nvidia-cublas-cu12 / nvidia-cudnn-cu12 DLL folders on Windows."""
    if os.name != "nt" or not hasattr(os, "add_dll_directory"):
        return
    roots = [
        Path(sys.prefix) / "Lib" / "site-packages" / "nvidia",
        BASE_DIR / ".venv" / "Lib" / "site-packages" / "nvidia",
    ]
    added = []
    for root in roots:
        if not root.is_dir():
            continue
        for sub in ("cublas/bin", "cudnn/bin", "cuda_runtime/bin"):
            dll_dir = root / sub
            if dll_dir.is_dir():
                try:
                    os.add_dll_directory(str(dll_dir))
                    os.environ["PATH"] = str(dll_dir) + os.pathsep + os.environ.get("PATH", "")
                    added.append(str(dll_dir))
                except Exception:
                    pass
    if added:
        log_cb(f"已自動掛載 NVIDIA CUDA DLL 目錄（{len(added)} 個）")


def check_vod_dependencies() -> Tuple[bool, List[str]]:
    """Checks whether yt_dlp and faster_whisper are installed."""
    missing = []
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        missing.append("yt-dlp")
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        missing.append("faster-whisper")
    return (len(missing) == 0, missing)


def _parse_timestamp_to_sec(ts: str) -> float:
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def _clean_vtt_text(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", "", raw)
    txt = txt.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _infer_lang_from_title(title: str, source_lang: str) -> str:
    """Prevents Japanese livestreams from being misdetected as English when opening audio is BGM/English."""
    src = (source_lang or "").strip().lower()
    if src and src != "auto":
        return src.split("-")[0]
    t = (title or "").strip()
    if not t:
        return "auto"
    # Presence of Hiragana or Katakana in video title strongly indicates Japanese content
    if re.search(r"[\u3040-\u309f\u30a0-\u30ff]", t):
        return "ja"
    return "auto"


def _strip_rolling_overlap(prev_text: str, curr_text: str, min_overlap: int = 4) -> str:
    """Removes duplicated suffix-prefix overlap produced by YouTube 2-line rolling auto-captions."""
    p = (prev_text or "").strip()
    c = (curr_text or "").strip()
    if not p or not c:
        return c
    max_k = min(len(p), len(c))
    for k in range(max_k, min_overlap - 1, -1):
        if p.endswith(c[:k]):
            return c[k:].lstrip(" 、,，")
    return c


def parse_vtt_or_srt(file_path: Path) -> List[dict]:
    """Parses VTT or SRT subtitle files and deduplicates rolling YouTube auto-captions."""
    content = file_path.read_text(encoding="utf-8", errors="replace")
    time_re = re.compile(
        r"(\d{1,2}:\d{2}:\d{2}[.,]\d{3}|\d{2}:\d{2}[.,]\d{3})\s*-->\s*(\d{1,2}:\d{2}:\d{2}[.,]\d{3}|\d{2}:\d{2}[.,]\d{3})"
    )
    raw_cues: List[dict] = []
    lines = content.splitlines()
    i = 0
    while i < len(lines):
        m = time_re.search(lines[i])
        if m:
            start = _parse_timestamp_to_sec(m.group(1))
            end = _parse_timestamp_to_sec(m.group(2))
            i += 1
            text_lines = []
            while i < len(lines) and lines[i].strip() != "":
                cleaned = _clean_vtt_text(lines[i])
                if cleaned and not cleaned.isdigit():
                    text_lines.append(cleaned)
                i += 1
            text = " ".join(text_lines).strip()
            if text and end > start:
                raw_cues.append({"start": round(start, 2), "end": round(end, 2), "orig": text})
        else:
            i += 1

    # Deduplicate YouTube rolling auto-caption overlap
    deduped: List[dict] = []
    for cue in raw_cues:
        t = cue["orig"]
        if not deduped:
            deduped.append(cue)
            continue
        prev = deduped[-1]
        if t == prev["orig"]:
            prev["end"] = max(prev["end"], cue["end"])
            continue
        # If current cue starts with previous cue's text (rolling caption), replace text & extend end
        if len(prev["orig"]) >= 4 and t.startswith(prev["orig"]) and (cue["start"] - prev["start"] < 6.0):
            prev["orig"] = t
            prev["end"] = max(prev["end"], cue["end"])
            continue
        # Strip duplicated prefix from rolling 2-line captions (exact containment or suffix-prefix overlap)
        if prev["orig"] in t and len(prev["orig"]) >= 6:
            trimmed = t.replace(prev["orig"], "").strip()
            if trimmed:
                cue["orig"] = trimmed
            else:
                prev["end"] = max(prev["end"], cue["end"])
                continue
        else:
            trimmed = _strip_rolling_overlap(prev["orig"], t, min_overlap=4)
            if trimmed != t:
                if trimmed:
                    cue["orig"] = trimmed
                else:
                    prev["end"] = max(prev["end"], cue["end"])
                    continue
        if cue["start"] < prev["end"]:
            prev["end"] = round(cue["start"], 2)
        if prev["end"] <= prev["start"]:
            prev["end"] = round(prev["start"] + 0.5, 2)
        deduped.append(cue)

    # Merge ultra-short fragments (<1.2s and short text) into smoother sentences
    merged: List[dict] = []
    for cue in deduped:
        if (
            merged
            and (cue["start"] - merged[-1]["end"]) < 0.35
            and (merged[-1]["end"] - merged[-1]["start"]) < 2.2
            and len(merged[-1]["orig"]) + len(cue["orig"]) <= 52
            and not merged[-1]["orig"].endswith(("。", "？", "！", ".", "?", "!"))
        ):
            sep = "" if re.search(r"[\u3040-\u9fff]", merged[-1]["orig"]) else " "
            merged[-1]["orig"] = (merged[-1]["orig"] + sep + cue["orig"]).strip()
            merged[-1]["end"] = cue["end"]
        else:
            merged.append(cue)
    return merged


def _pick_best_subtitle_lang(sub_dict: dict, preferred_lang: str) -> Optional[str]:
    if not sub_dict:
        return None
    keys = [k for k in sub_dict.keys() if k.lower() not in ("live_chat", "danmaku")]
    if not keys:
        return None
    prefs = []
    if preferred_lang and preferred_lang != "auto":
        prefs.extend([preferred_lang, preferred_lang.split("-")[0]])
    prefs.extend(["ja", "ja-JP", "en", "en-US", "en-orig", "ko", "ko-KR", "zh-Hant", "zh-TW", "zh-Hans", "zh-CN"])
    for p in prefs:
        for k in keys:
            if k.lower() == p.lower() or k.lower().startswith(p.lower() + "-"):
                return k
    return keys[0] if keys else None


def extract_cues_route_a(
    url: str,
    source_lang: str,
    work_dir: Path,
    log_cb: Callable[[str], None],
) -> Tuple[Optional[List[dict]], str, str]:
    """Route A: Tries to download existing CC / auto subtitles via yt-dlp."""
    import yt_dlp

    log_cb("【路線 A】檢查影片是否有現成外文 CC / AI 字幕...")
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitlesformat": "vtt/srt/best",
        "outtmpl": str(work_dir / "sub.%(ext)s"),
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            title = info.get("title") or "未命名影片"
            effective_lang = _infer_lang_from_title(title, source_lang)
            manual_subs = info.get("subtitles") or {}
            auto_subs = info.get("automatic_captions") or {}

            chosen_lang = _pick_best_subtitle_lang(manual_subs, effective_lang)
            is_auto = False
            if not chosen_lang:
                chosen_lang = _pick_best_subtitle_lang(auto_subs, effective_lang)
                is_auto = True

            if not chosen_lang:
                log_cb("此影片沒有可用 CC 字幕，將自動切換【路線 B：本機 Whisper 轉錄】")
                return None, title, effective_lang if effective_lang != "auto" else ""

            # Skip low-accuracy YouTube auto-generated Japanese CC for livestreams/anime/games
            if is_auto and (effective_lang == "ja" or chosen_lang.lower().startswith("ja")):
                log_cb(
                    f"偵測到日文影片僅有 YouTube 自動 CC（{chosen_lang}，專有名詞與口語誤差高），"
                    "自動跳過路線 A，切換【路線 B：RTX 本機 Whisper 精準轉錄】"
                )
                return None, title, "ja"

            log_cb(f"找到{'自動生成' if is_auto else '官方'}字幕（{chosen_lang}），正在秒速下載...")
            dl_opts = dict(ydl_opts)
            dl_opts["subtitleslangs"] = [chosen_lang]
            with yt_dlp.YoutubeDL(dl_opts) as ydl2:
                ydl2.download([url])

            sub_files = list(work_dir.glob("sub*.vtt")) + list(work_dir.glob("sub*.srt"))
            if not sub_files:
                log_cb("字幕檔下載為空，切換【路線 B：本機 Whisper 轉錄】")
                return None, title, chosen_lang

            cues = parse_vtt_or_srt(sub_files[0])
            if len(cues) < 2:
                log_cb("字幕內容過少，切換【路線 B：本機 Whisper 轉錄】")
                return None, title, chosen_lang

            log_cb(f"【路線 A 成功】已取得 {len(cues)} 句精準時間軸原文！")
            return cues, title, chosen_lang
    except Exception as e:
        log_cb(f"路線 A 檢查異常（{e}），切換【路線 B：本機 Whisper】")
        return None, "未命名影片", ""


def _iter_audio_chunks_16k(
    audio_path: Path,
    chunk_sec: int = 1200,
    first_chunk_sec: int = 120,
    cancel_event: Optional[threading.Event] = None,
    stereo: bool = False,
):
    """
    Streams any audio file via PyAV (av 12~19+ compatible):
    - First chunk: 2 minutes (120s) so Whisper + Live API start watch-while-translating in seconds.
    - Subsequent chunks: 20 minutes (1200s) for minimal sentence cuts and peak RTX GPU efficiency.
    - When stereo=True, yields shape (2, N) float32 for stereo center-channel vocal isolation.
    """
    import av
    import numpy as np

    sample_rate = 16000
    channels = 2 if stereo else 1
    frame_bytes = 4 * channels  # float32 interleaved (stereo) or mono
    cur_sec = first_chunk_sec if first_chunk_sec > 0 else chunk_sec
    chunk_bytes_target = cur_sec * sample_rate * frame_bytes
    buf = bytearray()
    emitted_samples = 0
    resampler = av.audio.resampler.AudioResampler(
        format="flt" if stereo else "fltp",
        layout="stereo" if stereo else "mono",
        rate=sample_rate,
    )

    def _unpack(raw_bytes: bytes):
        arr = np.frombuffer(raw_bytes, dtype=np.float32).copy()
        if stereo:
            return arr.reshape(-1, 2).T.copy()  # (2, N)
        return arr

    with av.open(str(audio_path)) as container:
        if not container.streams.audio:
            return
        audio_stream = container.streams.audio[0]
        for frame in container.decode(audio_stream):
            if cancel_event and cancel_event.is_set():
                return
            resampled = resampler.resample(frame)
            if not isinstance(resampled, list):
                resampled = [resampled] if resampled is not None else []
            for rf in resampled:
                arr = rf.to_ndarray()
                if arr.ndim > 1:
                    arr = arr.reshape(-1)
                buf.extend(arr.astype(np.float32, copy=False).tobytes())
            while len(buf) >= chunk_bytes_target:
                chunk_raw = bytes(buf[:chunk_bytes_target])
                del buf[:chunk_bytes_target]
                offset_sec = emitted_samples / float(sample_rate)
                emitted_samples += cur_sec * sample_rate
                yield offset_sec, _unpack(chunk_raw)
                if cur_sec != chunk_sec:
                    cur_sec = chunk_sec
                    chunk_bytes_target = cur_sec * sample_rate * frame_bytes

        # Flush resampler tail
        tail = resampler.resample(None)
        if not isinstance(tail, list):
            tail = [tail] if tail is not None else []
        for rf in tail:
            arr = rf.to_ndarray()
            if arr.ndim > 1:
                arr = arr.reshape(-1)
            buf.extend(arr.astype(np.float32, copy=False).tobytes())

    if len(buf) >= frame_bytes:
        usable = (len(buf) // frame_bytes) * frame_bytes
        offset_sec = emitted_samples / float(sample_rate)
        yield offset_sec, _unpack(bytes(buf[:usable]))


def _isolate_center_vocals_stft(stereo_np, sample_rate: int = 16000):
    """
    Zero-install stereo center-channel vocal isolation + 110Hz~7200Hz voice band-pass in pure NumPy.
    Suppresses wide-panned stereo BGM/orchestra while preserving center-panned dialogue.
    """
    import numpy as np

    if stereo_np is None:
        return stereo_np
    if stereo_np.ndim == 1:
        return _apply_highpass_100hz(stereo_np, sample_rate)
    left = stereo_np[0].astype(np.float32, copy=False)
    right = stereo_np[1].astype(np.float32, copy=False)
    n = min(len(left), len(right))
    if n < 2048:
        return _apply_highpass_100hz(0.5 * (left[:n] + right[:n]), sample_rate)

    left = left[:n]
    right = right[:n]
    n_fft = 1024
    hop = 512
    win = np.hanning(n_fft).astype(np.float32)

    # Voice band-pass mask: gently attenuate <110Hz (bass/drums) and >7200Hz (cymbals/hiss)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate).astype(np.float32)
    band_mask = np.ones_like(freqs, dtype=np.float32)
    band_mask[freqs < 80.0] = 0.05
    lo_ramp = (freqs >= 80.0) & (freqs < 130.0)
    band_mask[lo_ramp] = 0.05 + 0.95 * ((freqs[lo_ramp] - 80.0) / 50.0)
    hi_ramp = (freqs > 6800.0) & (freqs <= 7500.0)
    band_mask[hi_ramp] = 1.0 - 0.85 * ((freqs[hi_ramp] - 6800.0) / 700.0)
    band_mask[freqs > 7500.0] = 0.15

    # Pad to cover complete frames
    pad_tail = (hop - (n - n_fft) % hop) % hop
    l_pad = np.pad(left, (0, pad_tail), mode="constant")
    r_pad = np.pad(right, (0, pad_tail), mode="constant")
    n_frames = 1 + (len(l_pad) - n_fft) // hop
    out = np.zeros(len(l_pad), dtype=np.float32)
    norm = np.zeros(len(l_pad), dtype=np.float32)
    win_sq = win * win

    # Process in mini-batches of 2048 frames to keep memory footprint tiny
    batch_frames = 2048
    for f0 in range(0, n_frames, batch_frames):
        f1 = min(n_frames, f0 + batch_frames)
        cnt = f1 - f0
        starts = (np.arange(f0, f1) * hop)[:, None] + np.arange(n_fft)[None, :]
        L = np.fft.rfft(l_pad[starts] * win[None, :], axis=1)
        R = np.fft.rfft(r_pad[starts] * win[None, :], axis=1)
        M = 0.5 * (L + R)
        S = 0.5 * (L - R)
        m_pow = (M.real * M.real + M.imag * M.imag)
        s_pow = (S.real * S.real + S.imag * S.imag)
        # Wiener-style center-coherence mask: suppresses stereo-spread BGM
        mask = np.clip((m_pow - 1.5 * s_pow) / (m_pow + s_pow + 1e-8), 0.08, 1.0)
        Y = M * (mask * band_mask[None, :])
        frames_out = np.fft.irfft(Y, n=n_fft, axis=1).astype(np.float32) * win[None, :]
        for bi in range(cnt):
            pos = (f0 + bi) * hop
            out[pos : pos + n_fft] += frames_out[bi]
            norm[pos : pos + n_fft] += win_sq

    valid = norm > 1e-6
    out[valid] /= norm[valid]
    return out[:n].astype(np.float32, copy=False)


def _try_ai_vocal_separation(
    audio_path: Path,
    work_dir: Path,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[int, str], None],
    cancel_event: threading.Event,
) -> Optional[Path]:
    """Uses audio-separator (UVR MDX-Net on RTX GPU) if optionally installed; otherwise returns None."""
    try:
        from audio_separator.separator import Separator
    except Exception:
        return None
    if cancel_event.is_set():
        raise InterruptedError("使用者已取消")
    try:
        sep_dir = work_dir / "vocals_ai"
        sep_dir.mkdir(parents=True, exist_ok=True)
        progress_cb(16, "AI 人聲分離中（去除背景音樂 BGM）...")
        log_cb("偵測到 AI 人聲分離套件（audio-separator），正在以 RTX GPU 剝離 BGM...")
        sep = Separator(output_dir=str(sep_dir), output_format="wav", output_single_stem="Vocals")
        sep.load_model("Kim_Vocal_2.onnx")
        out_files = sep.separate(str(audio_path))
        for f in out_files or []:
            p = Path(f)
            if not p.is_absolute():
                p = sep_dir / p
            if p.is_file():
                log_cb(f"AI 人聲分離完成（{p.name}），準備送入 Whisper 轉錄")
                return p
    except Exception as e:
        log_cb(f"AI 人聲分離略過（{e}），自動改用內建立體聲中置人聲分離")
    return None


def _apply_highpass_100hz(audio_np, sample_rate: int = 16000):
    """Lightweight ~100Hz high-pass filter to strip BGM bass/rumble before Whisper."""
    import numpy as np

    if audio_np is None or len(audio_np) < 128:
        return audio_np
    try:
        from scipy.signal import butter, sosfilt
        sos = butter(2, 100.0 / (sample_rate * 0.5), btype="highpass", output="sos")
        return sosfilt(sos, audio_np).astype(np.float32, copy=False)
    except Exception:
        # Pure NumPy O(N) symmetric moving-average subtraction (~100Hz cutoff at 16kHz, W=71)
        win = max(3, int(round(0.443 * sample_rate / 100.0)) | 1)
        half = win // 2
        x64 = audio_np.astype(np.float64, copy=False)
        padded = np.pad(x64, (half, half), mode="edge")
        cs = np.empty(len(padded) + 1, dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(padded, out=cs[1:])
        low = (cs[win:] - cs[:-win]) / float(win)
        return (x64 - low).astype(np.float32)


KOTOBA_WHISPER_MODEL = "kotoba-tech/kotoba-whisper-v2.0-faster"


def _build_whisper_initial_prompt(glossary_prompt: str, video_title: str = "", max_terms: int = 55) -> str:
    """
    Extracts high-priority source terms for Whisper initial_prompt to prevent homophone errors.
    Prioritizes: (1) terms appearing in video_title, (2) recent arc/character & slang terms from tail,
    (3) core head terms, so Ver.3.x/4.x characters are never crowded out by the first 45 Aeon entries.
    """
    if not glossary_prompt:
        return ""
    seen = set()
    ordered: List[str] = []
    for item in re.split(r"[,，\n;；]+", glossary_prompt):
        item = item.strip()
        if not item:
            continue
        src_tok = re.split(r"\s*(?:->|=>|→|➔|⇒|=|＝|:|：)\s*", item, maxsplit=1)[0].strip()
        if not src_tok or len(src_tok) > 16 or len(src_tok) < 2:
            continue
        k = src_tok.lower()
        if k not in seen:
            seen.add(k)
            ordered.append(src_tok)

    if not ordered:
        return ""

    title_low = (video_title or "").lower()
    picked: List[str] = []
    picked_set = set()

    def _add(tok: str):
        k = tok.lower()
        if k not in picked_set and len(picked) < max_terms:
            picked_set.add(k)
            picked.append(tok)

    # 1. Terms explicitly mentioned in the video title
    if title_low:
        for tok in ordered:
            if tok.lower() in title_low:
                _add(tok)

    # 2. Katakana proper nouns from recent arcs (Ver.3.x/4.x characters like ヒアンシー, ファイノン, キュレネ)
    kata_budget = len(picked) + 22
    for tok in reversed(ordered):
        if len(picked) >= kata_budget:
            break
        if _is_pure_katakana(tok) and len(tok) >= 3:
            _add(tok)

    # 3. High-frequency gameplay slang & recent arc kanji terms (tail of glossary)
    tail_budget = len(picked) + 18
    for tok in reversed(ordered):
        if len(picked) >= tail_budget:
            break
        _add(tok)

    # 4. Core head terms (Aeons, factions, Astral Express)
    for tok in ordered:
        if len(picked) >= max_terms:
            break
        _add(tok)

    return "、".join(picked)


_WHISPER_HALLUCINATION_EXACT = {
    "ご視聴ありがとうございました",
    "ご視聴ありがとうございました。",
    "ご視聴ありがとうございます",
    "ご視聴ありがとうございます。",
    "チャンネル登録お願いします",
    "チャンネル登録お願いします。",
    "チャンネル登録よろしくお願いします",
    "字幕作成者",
    "おやすみなさい",
}


def _is_whisper_hallucination(text: str, start_sec: float = 0.0, total_dur: float = 0.0) -> bool:
    """Filters well-known Whisper silence/BGM hallucinations when not near the actual video ending."""
    t = re.sub(r"[\s!！?？。、,.~～]+", "", text or "")
    if not t:
        return True
    if t in _WHISPER_HALLUCINATION_EXACT or (text or "").strip() in _WHISPER_HALLUCINATION_EXACT:
        # Allow genuine thank-you at the very end of the video (last 60s)
        if total_dur > 120.0 and (total_dur - start_sec) <= 60.0:
            return False
        return True
    return False


def _merge_short_ja_cues(raw_cues: List[dict], lang: str = "ja") -> List[dict]:
    """
    Intelligently merges fragmented Japanese spoken cues into natural complete clauses before translation,
    preventing S-O-V sentence-ending verbs/negations from being split across translation batches.
    """
    if not raw_cues:
        return raw_cues
    is_ja_lang = (lang or "").lower().startswith("ja")
    end_punct = ("。", "？", "！", "?", "!")
    merged: List[dict] = []
    for cue in raw_cues:
        item = dict(cue)
        txt = (item.get("orig") or "").strip()
        if not txt:
            continue
        item["orig"] = txt
        if not merged:
            merged.append(item)
            continue
        prev = merged[-1]
        prev_txt = prev["orig"]
        has_ja = is_ja_lang or bool(re.search(r"[\u3040-\u309f\u30a0-\u30ff]", prev_txt + txt))
        gap = float(item["start"]) - float(prev["end"])
        combined_dur = float(item["end"]) - float(prev["start"])
        combined_len = len(prev_txt) + len(txt)

        if (
            has_ja
            and gap <= 0.45
            and combined_dur <= 6.5
            and combined_len <= 42
            and not prev_txt.endswith(end_punct)
        ):
            sep = "" if re.search(r"[\u3040-\u9fff]$", prev_txt) else " "
            prev["orig"] = (prev_txt + sep + txt).strip()
            prev["end"] = max(float(prev["end"]), float(item["end"]))
        else:
            merged.append(item)
    return merged


def _resolve_ffmpeg_exe() -> Optional[str]:
    """Finds system ffmpeg or bundled imageio-ffmpeg binary so yt-dlp can merge HLS/m3u8 streams."""
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass
    return None


def extract_cues_route_b(
    url: str,
    source_lang: str,
    whisper_model_name: str,
    work_dir: Path,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[int, str], None],
    cancel_event: threading.Event,
    on_chunk_cues_cb: Optional[Callable[[List[dict], str, str, int], None]] = None,
    glossary_prompt: str = "",
    remove_bgm: bool = False,
) -> Tuple[List[dict], str, str]:
    """Route B: Downloads lightweight speech audio & transcribes (2-min opening + 20-min GPU chunks)."""
    import yt_dlp

    _register_windows_nvidia_dlls(log_cb)
    from faster_whisper import WhisperModel

    progress_cb(10, "正在下載輕量人聲音軌（yt-dlp）...")
    log_cb("【路線 B】正在抓取輕量人聲音軌（節省 2~3 倍下載時間）...")
    audio_out = work_dir / "audio.%(ext)s"
    ffmpeg_exe = _resolve_ffmpeg_exe()
    if ffmpeg_exe:
        log_cb(f"🎬 已掛載本機 ffmpeg（支援 m3u8 直播存檔串流合併）")
    download_profiles = [
        (
            "預設輕量音軌",
            {
                "quiet": True,
                "no_warnings": True,
                "format": "worstaudio[abr>=48][protocol!=m3u8_native][protocol!=m3u8]/bestaudio[abr<=96][protocol!=m3u8_native][protocol!=m3u8]/bestaudio[protocol!=m3u8_native][protocol!=m3u8]/bestaudio/best",
                "concurrent_fragment_downloads": 4,
                "outtmpl": str(audio_out),
            },
        ),
        (
            "YouTube 備援通道（android_vr / tv）",
            {
                "quiet": True,
                "no_warnings": True,
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "concurrent_fragment_downloads": 2,
                "extractor_args": {"youtube": {"player_client": ["android_vr", "tv"]}},
                "outtmpl": str(audio_out),
            },
        ),
        (
            "YouTube 備援通道（ios / mweb 單線程）",
            {
                "quiet": True,
                "no_warnings": True,
                "format": "bestaudio/best",
                "concurrent_fragment_downloads": 1,
                "extractor_args": {"youtube": {"player_client": ["ios", "mweb"]}},
                "outtmpl": str(audio_out),
            },
        ),
    ]
    if ffmpeg_exe:
        for _, opts in download_profiles:
            opts["ffmpeg_location"] = ffmpeg_exe
    title = "未命名影片"
    duration = 0.0
    last_dl_err: Optional[Exception] = None
    for idx_p, (prof_label, ydl_opts) in enumerate(download_profiles):
        if cancel_event.is_set():
            raise InterruptedError("使用者已取消")
        # Clean up any partial audio files from a previous failed attempt
        for stale in list(work_dir.glob("audio.*")):
            try:
                stale.unlink()
            except Exception:
                pass
        if idx_p > 0:
            log_cb(f"🔄 切換 {prof_label} 重新抓取音軌...")
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = info.get("title") or title
                duration = float(info.get("duration") or 0.0)
            last_dl_err = None
            break
        except Exception as dl_err:
            last_dl_err = dl_err
            err_s = str(dl_err)
            is_retryable = ("403" in err_s) or ("Forbidden" in err_s) or ("fragment" in err_s.lower()) or ("format" in err_s.lower()) or ("m3u8" in err_s.lower())
            if idx_p < len(download_profiles) - 1 and is_retryable:
                log_cb(f"⚠️ {prof_label} 下載受阻（{err_s[:90]}），自動切換備援通道...")
                continue
            raise
    if last_dl_err is not None:
        raise last_dl_err

    if cancel_event.is_set():
        raise InterruptedError("使用者已取消")

    audio_files = [f for f in work_dir.iterdir() if f.is_file() and f.name.startswith("audio.")]
    if not audio_files:
        raise RuntimeError("音軌下載失敗，請確認影片網址可正常公開存取。")
    audio_path = audio_files[0]
    log_cb(f"音軌下載完成（{audio_path.name}，約 {audio_path.stat().st_size / 1024 / 1024:.1f} MB）")

    effective_lang = _infer_lang_from_title(title, source_lang)
    lang_arg = None if (not effective_lang or effective_lang == "auto") else effective_lang.split("-")[0]
    if (not source_lang or source_lang == "auto") and lang_arg == "ja":
        log_cb("已由影片標題自動鎖定日文語系（ja），防止開場 BGM 誤判為英文")

    active_whisper_model = whisper_model_name
    if active_whisper_model == KOTOBA_WHISPER_MODEL and lang_arg and lang_arg != "ja":
        log_cb(f"偵測到非日文語系（{lang_arg}），自動將日文特化模型切換為通用 large-v3")
        active_whisper_model = "large-v3"

    model = None
    device_used = "cpu"
    model_candidates = [active_whisper_model]
    if active_whisper_model == KOTOBA_WHISPER_MODEL:
        model_candidates.append("large-v3")

    for cand_model in model_candidates:
        for dev, ctype in (("cuda", "float16"), ("cuda", "int8_float16"), ("cpu", "int8")):
            try:
                progress_cb(20, f"載入 Whisper 模型 {cand_model}（{dev.upper()}）...")
                log_cb(f"嘗試初始化 faster-whisper：{cand_model} ({dev} / {ctype})...")
                model = WhisperModel(cand_model, device=dev, compute_type=ctype)
                device_used = f"{dev.upper()} ({ctype})"
                active_whisper_model = cand_model
                log_cb(f"Whisper 引擎就緒：{cand_model} / {device_used}")
                break
            except Exception as e:
                log_cb(f"{cand_model} ({dev}/{ctype}) 不可用（{e}），嘗試下一模式...")
        if model is not None:
            break
    if model is None:
        raise RuntimeError("無法初始化 faster-whisper 模型。")

    detected_lang = lang_arg or "auto"
    total_dur = max(1.0, duration)
    first_chunk_sec = 120
    chunk_sec = 1200  # Opening 2-min fast start + 20-min GPU chunks for clean sentence boundaries
    whisper_init_prompt = _build_whisper_initial_prompt(glossary_prompt, video_title=title)
    if whisper_init_prompt:
        log_cb("已依影片標題與最新篇章導入核心專有名詞至 Whisper 聽寫提示")
    log_cb(f"啟動「首段 2 分＋後續每 20 分」GPU 邊轉邊翻管線（總長約 {int(total_dur)} 秒）...")

    use_stereo_vocal_iso = False
    if remove_bgm:
        ai_vocal_path = _try_ai_vocal_separation(audio_path, work_dir, log_cb, progress_cb, cancel_event)
        if ai_vocal_path is not None:
            audio_path = ai_vocal_path
        else:
            use_stereo_vocal_iso = True
            log_cb("已啟用內建「強制去 BGM（立體聲中置人聲分離＋110~7200Hz 人聲帶通）」")

    cues: List[dict] = []
    chunk_idx = 0
    for offset_sec, audio_np in _iter_audio_chunks_16k(
        audio_path,
        chunk_sec=chunk_sec,
        first_chunk_sec=first_chunk_sec,
        cancel_event=cancel_event,
        stereo=use_stereo_vocal_iso,
    ):
        if cancel_event.is_set():
            raise InterruptedError("使用者已取消")
        chunk_idx += 1
        n_samples = audio_np.shape[-1] if hasattr(audio_np, "shape") else len(audio_np)
        chunk_end_sec = offset_sec + (n_samples / 16000.0)
        progress_cb(
            min(58, 22 + int((offset_sec / total_dur) * 36)),
            f"GPU 轉錄第 {chunk_idx} 段（{int(offset_sec // 60)}~{int(chunk_end_sec // 60)} 分）...",
        )
        if use_stereo_vocal_iso:
            audio_clean = _isolate_center_vocals_stft(audio_np, sample_rate=16000)
        else:
            audio_clean = _apply_highpass_100hz(audio_np, sample_rate=16000)
        transcribe_kwargs = {
            "language": lang_arg if lang_arg else (None if detected_lang == "auto" else detected_lang),
            "vad_filter": True,
            "vad_parameters": {
                "threshold": 0.55,
                "min_speech_duration_ms": 250,
                "min_silence_duration_ms": 450,
            },
            "beam_size": 5 if (lang_arg == "ja" or detected_lang == "ja") else 3,
            "condition_on_previous_text": False,
            "repetition_penalty": 1.15,
            "no_speech_threshold": 0.6,
            "log_prob_threshold": -1.0,
        }
        if active_whisper_model == KOTOBA_WHISPER_MODEL:
            transcribe_kwargs["chunk_length"] = 15
        if whisper_init_prompt:
            transcribe_kwargs["initial_prompt"] = whisper_init_prompt
        segments, seg_info = model.transcribe(audio_clean, **transcribe_kwargs)
        if chunk_idx == 1:
            detected_lang = getattr(seg_info, "language", "") or detected_lang
            log_cb(f"偵測語系：{detected_lang}，RTX GPU 全速轉錄中（已啟用 100Hz 抗 BGM 濾波與嚴格 VAD）...")

        chunk_new_cues: List[dict] = []
        last_short_txt = ""
        repeat_short_cnt = 0
        dropped_bgm_cnt = 0
        for seg in segments:
            if cancel_event.is_set():
                raise InterruptedError("使用者已取消")
            txt = (seg.text or "").strip()
            if not txt:
                continue
            # Anti-BGM / music hallucination filter
            no_speech_prob = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            avg_logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
            comp_ratio = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
            if (no_speech_prob > 0.6 and avg_logprob < -0.85) or (comp_ratio > 2.4 and avg_logprob < -0.7):
                dropped_bgm_cnt += 1
                continue
            # Anti-hallucination guard: drop 3+ consecutive identical short tokens (e.g. "我" / "あ")
            if len(txt) <= 3 and txt == last_short_txt:
                repeat_short_cnt += 1
                if repeat_short_cnt >= 3:
                    continue
            else:
                last_short_txt = txt if len(txt) <= 3 else ""
                repeat_short_cnt = 1 if len(txt) <= 3 else 0
            abs_start = round(offset_sec + float(seg.start), 2)
            abs_end = round(offset_sec + float(seg.end), 2)
            if _is_whisper_hallucination(txt, abs_start, total_dur):
                dropped_bgm_cnt += 1
                continue
            item = {"start": abs_start, "end": abs_end, "orig": txt}
            chunk_new_cues.append(item)
            pct = min(58, 22 + int((abs_end / total_dur) * 36))
            progress_cb(pct, f"GPU 轉錄中... 已完成 {len(cues) + len(chunk_new_cues)} 句（{int(abs_end // 60)} / {max(1, int(total_dur // 60))} 分）")

        if dropped_bgm_cnt > 0:
            log_cb(f"第 {chunk_idx} 段已過濾 {dropped_bgm_cnt} 句低信心 BGM／音樂幻覺片段")
        if chunk_new_cues:
            raw_cnt = len(chunk_new_cues)
            chunk_new_cues = _merge_short_ja_cues(chunk_new_cues, detected_lang)
            if len(chunk_new_cues) < raw_cnt:
                log_cb(f"第 {chunk_idx} 段日文碎句智慧合併：{raw_cnt} 句 → {len(chunk_new_cues)} 句完整語意句")
            cues.extend(chunk_new_cues)
            if on_chunk_cues_cb:
                on_chunk_cues_cb(chunk_new_cues, title, detected_lang, chunk_idx)

    if not cues:
        raise RuntimeError("音軌未偵測到可辨識語音。")
    # Explicitly release Whisper CUDA VRAM before any downstream local LLM (Ollama) runs
    try:
        del model
        gc.collect()
    except Exception:
        pass
    log_cb(f"【路線 B 完成】Whisper 共轉出 {len(cues)} 句精準時間軸（已釋放 GPU 記憶體）！")
    return cues, title, detected_lang


def _count_glossary_terms(glossary_prompt: str) -> int:
    if not glossary_prompt:
        return 0
    return len([x for x in re.split(r"[,，\n;；]+", glossary_prompt) if x.strip()])


_MODEL_TEXT_MODE_SUPPORT: Dict[str, bool] = {}

_KATA_SMALL_MAP = str.maketrans({
    "ァ": "ア", "ィ": "イ", "ゥ": "ウ", "ェ": "エ", "ォ": "オ",
    "ャ": "ヤ", "ュ": "ユ", "ョ": "ヨ", "ッ": "ツ",
    "ヴ": "バ", "ヂ": "ジ", "ヅ": "ズ",
})


def _is_pure_katakana(tok: str) -> bool:
    return bool(tok) and bool(re.fullmatch(r"[ァ-ヴー・]+", tok))


def _normalize_katakana(tok: str) -> str:
    return tok.translate(_KATA_SMALL_MAP).replace("ー", "").replace("・", "")


def _levenshtein_le_1(a: str, b: str) -> bool:
    """Fast O(N) check whether Levenshtein edit distance between a and b is <= 1."""
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if a == b:
        return True
    if la == lb:
        diffs = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                diffs += 1
                if diffs > 1:
                    return False
        return True
    # Ensure a is shorter
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = diffs = 0
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def _needs_retranslation(cue: dict, source_lang: str = "ja") -> bool:
    """Detects empty translations OR untranslated Japanese kana leakage (e.g. raw Japanese echoed back)."""
    trans = (cue.get("trans") or "").strip()
    if not trans:
        return True
    orig = (cue.get("orig") or "").strip()
    is_ja = (source_lang or "").lower().startswith("ja") or bool(re.search(r"[\u3040-\u309f\u30a0-\u30ff]", orig))
    if not is_ja or len(trans) < 6:
        return False
    kana_cnt = len(re.findall(r"[\u3040-\u309f\u30a0-\u30ff]", trans))
    if trans == orig and kana_cnt >= 2:
        return True
    # Catch partial Japanese kana leakage inside an otherwise Chinese sentence (e.g. '你これまで跟著我...')
    if re.search(r"[\u3040-\u309f\u30a0-\u30ff]{3,}", trans):
        return True
    non_space = len(re.sub(r"\s+", "", trans))
    if non_space >= 6 and (kana_cnt / float(non_space)) >= 0.40:
        return True
    return False


def _match_glossary_items(glossary_prompt: str, batch_texts: List[str]) -> List[str]:
    """
    Returns glossary entries relevant to this batch with:
    1. Katakana boundary protection (prevents サム→薩姆 from matching サムネ/thumbnail).
    2. ASCII word boundary protection (prevents short slang like gg from matching inside normal words).
    3. Katakana phonetic fuzzy matching (edit distance <= 1 for >=4-char Katakana names, e.g. ヒヤンシー -> ヒアンシー→風堇).
    """
    if not glossary_prompt or not batch_texts:
        return []
    haystack_raw = " ".join(batch_texts)
    haystack = haystack_raw.lower()
    standalone_lines = {
        re.sub(r"[\s!！?？。、,.~～wW]+", "", t).lower()
        for t in batch_texts
    }
    katakana_runs = list(dict.fromkeys(re.findall(r"[ァ-ヴー・]{4,}", haystack_raw)))
    kata_runs_norm = [(run, _normalize_katakana(run)) for run in katakana_runs]

    matched = []
    seen = set()
    raw_items = re.split(r"[,，\n;；]+", glossary_prompt)
    for item in raw_items:
        item = item.strip()
        if not item or item in seen:
            continue
        # Support ASCII & Unicode arrows/separators: ->, =>, →, ➔, ⇒, =, ＝, :, ：
        src_raw = re.split(r"\s*(?:->|=>|→|➔|⇒|=|＝|:|：)\s*", item, maxsplit=1)[0].strip()
        src_tok = src_raw.lower()
        if not src_tok or not any(ch.isalnum() for ch in src_tok):
            continue

        if len(src_tok) == 1:
            if not src_tok.isascii() and src_tok in standalone_lines:
                seen.add(item)
                matched.append(item)
            continue

        if _is_pure_katakana(src_raw):
            # Strict katakana boundary check: cannot be adjacent to other katakana/long-vowel chars
            if re.search(rf"(?<![ァ-ヴー]){re.escape(src_raw)}(?![ァ-ヴー])", haystack_raw):
                seen.add(item)
                matched.append(item)
                continue
            # Phonetic fuzzy fallback for >=4-char katakana proper nouns (e.g. ヒヤンシー -> ヒアンシー)
            if len(src_raw) >= 4 and kata_runs_norm:
                src_norm = _normalize_katakana(src_raw)
                if len(src_norm) >= 4:
                    for run, run_norm in kata_runs_norm:
                        if run_norm == src_norm or _levenshtein_le_1(run_norm, src_norm):
                            seen.add(item)
                            matched.append(f"{item}（原文疑似誤聽為：{run}）")
                            break
        elif src_tok.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(src_tok)}(?![a-z0-9])", haystack):
                seen.add(item)
                matched.append(item)
        else:
            if src_tok in haystack:
                seen.add(item)
                matched.append(item)

    return matched[:35]


def _filter_glossary_for_batch(glossary_prompt: str, batch_texts: List[str]) -> str:
    """Only injects glossary terms that actually appear in this batch, saving ~85-90% TPM."""
    return "\n".join(_match_glossary_items(glossary_prompt, batch_texts))


async def _translate_batch_live_ws_once(
    api_key: str,
    model_id: str,
    sys_prompt: str,
    user_payload: str,
    expected_count: int,
    modality: str,
) -> List[str]:
    """Single WebSocket request to Free Tier Unlimited Live API in TEXT or AUDIO modality."""
    import websockets

    ws_url = (
        "wss://generativelanguage.googleapis.com/ws/"
        f"google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={api_key}"
    )
    setup_body: dict = {
        "model": f"models/{model_id}",
        "systemInstruction": {"parts": [{"text": sys_prompt}]},
        "generationConfig": {"responseModalities": [modality]},
    }
    if modality == "AUDIO":
        setup_body["outputAudioTranscription"] = {}

    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=15) as ws:
        await ws.send(json.dumps({"setup": setup_body}))

        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="ignore")
            data = json.loads(raw)
            if "error" in data:
                raise RuntimeError(data["error"].get("message", str(data["error"])))
            if "setupComplete" in data:
                break

        await ws.send(json.dumps({
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": user_payload}]}],
                "turnComplete": True,
            }
        }))

        chunks: List[str] = []
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=35)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="ignore")
            data = json.loads(raw)
            if "error" in data:
                raise RuntimeError(data["error"].get("message", str(data["error"])))
            sc = data.get("serverContent") or {}
            out_tr = sc.get("outputTranscription") or {}
            if out_tr.get("text"):
                chunks.append(out_tr["text"])
            mt = sc.get("modelTurn") or {}
            for part in mt.get("parts") or []:
                if part.get("text"):
                    chunks.append(part["text"])
            if sc.get("turnComplete") or sc.get("generationComplete"):
                break

        full_text = "".join(chunks).strip()
        parsed = _parse_numbered_translation(full_text, expected_count)
        if parsed:
            return parsed
        raise RuntimeError("模型回傳格式不完整，準備重試")


def _build_translation_prompts(
    batch_texts: List[str],
    glossary_prompt: str,
    context_lines: Optional[List[str]] = None,
    upcoming_lines: Optional[List[str]] = None,
    video_title: str = "",
) -> Tuple[str, str]:
    numbered = "\n".join(f"[{idx + 1}] {t}" for idx, t in enumerate(batch_texts))
    payload_sections: List[str] = []
    if context_lines:
        ctx_block = "\n".join(f"- {c}" for c in context_lines if c.strip())
        if ctx_block:
            payload_sections.append(f"[Previous Context - DO NOT translate]\n{ctx_block}")
    payload_sections.append(f"[Translate these lines]\n{numbered}")
    if upcoming_lines:
        up_block = "\n".join(f"- {u}" for u in upcoming_lines if u.strip())
        if up_block:
            payload_sections.append(f"[Upcoming Context - DO NOT translate]\n{up_block}")
    user_payload = "\n\n".join(payload_sections)

    active_glossary = _filter_glossary_for_batch(glossary_prompt, batch_texts)
    title_line = f"影片標題（判斷作品世界觀與篇章）：{video_title.strip()}\n" if (video_title or "").strip() else ""
    sys_prompt = (
        "你是一位資深的台灣繁體中文動漫／遊戲實況漢化組譯者。請將 `[Translate these lines]` 中的每句編號原文翻成自然道地、精準傳神的台灣繁體中文：\n"
        + title_line
        + "1. 忠實傳達原意、人稱與否定／疑問語氣，嚴禁無中生有、腦補加戲或直接照抄日文原文。\n"
        "2. 區分語氣：VTuber 本人的實況吐槽與驚呼請用自然生動的台灣口語；遊戲內角色台詞／劇情旁白則還原該作品（如《崩壞：星穹鐵道》台服）的正式文風與譯名。\n"
        "3. 原文來自語音辨識（Whisper），若出現明顯同音或一字音差誤聽（例如「シペン／シュペ」實為「シペ→希佩」、「ヒヤンシー」實為「ヒアンシー→風堇」、「漁師か炎か」在編隊選屬性實為「量子還是火」、「監凸」實為「完凸→滿星魂」、「軍政」實為「群星」、「優越」實為「愉悦→歡愉」），請依讀音與劇情語境還原正確詞彙後再翻譯。\n"
        "4. 善用 `[Previous Context]` 維持前文人稱與口吻一致，並參考 `[Upcoming Context]` 預判日文句尾的動詞、否定或轉折，但絕對不要翻譯或輸出這兩個參考區塊。\n"
        "5. 一律使用標準台灣繁體中文：嚴禁出現任何簡體字（如那个、厉害、什么、这个）；嚴禁偷懶把日文片假名或漢字翻成英文單字（例如禁止輸出 Fishing、Fire、Elemental、Assistant，一律翻成中文如「量子」「火」「魔術助手」）；數字與百分比保留阿拉伯數字，避免大陸用語與生硬翻譯腔。\n"
        "6. 僅在原文實際出現（或明顯為同音誤聽）下方 Glossary 中的專有名詞時才套用對應譯名，嚴禁強行套用到無關日常詞彙（例如「サムネ」是縮圖，絕非薩姆）。\n"
        "7. STRICT FORMAT: 嚴格只輸出對應的 `[1]`, `[2]`, ... 一行一句，不可漏行、不可合併、不加任何說明或開場白。\n"
        + (f"\nGlossary:\n{active_glossary}\n" if active_glossary else "")
    )
    return sys_prompt, user_payload


def _translate_batch_ollama_sync(
    ollama_model: str,
    batch_texts: List[str],
    glossary_prompt: str,
    context_lines: Optional[List[str]] = None,
    upcoming_lines: Optional[List[str]] = None,
    video_title: str = "",
    base_url: str = "http://127.0.0.1:11434",
) -> List[str]:
    """Pure-text local translation via Ollama on RTX 3070 Ti (zero TTS->ASR distortion, num_ctx=4096)."""
    sys_prompt, user_payload = _build_translation_prompts(
        batch_texts, glossary_prompt, context_lines, upcoming_lines, video_title
    )
    payload: dict = {
        "model": ollama_model,
        "stream": False,
        "keep_alive": "5m",
        "options": {"temperature": 0.2, "num_ctx": 2048},
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_payload},
        ],
    }
    if "qwen3" in (ollama_model or "").lower():
        payload["think"] = False

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    content = ((data.get("message") or {}).get("content") or "").strip()
    # Strip any accidental <think>...</think> block if present
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
    parsed = _parse_numbered_translation(content, len(batch_texts))
    if parsed:
        return parsed
    raise RuntimeError("Ollama 回傳格式不完整，準備重試")


def check_ollama_model_ready(
    ollama_model: str,
    base_url: str = "http://127.0.0.1:11434",
    timeout: float = 2.5,
) -> Tuple[bool, str, List[str]]:
    """Checks local Ollama reachability and whether the requested model is installed."""
    target = (ollama_model or "").strip()
    try:
        req = urllib.request.Request(f"{base_url.rstrip('/')}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return (
            False,
            "無法連線到本機 Ollama（http://127.0.0.1:11434），請確認電腦右下角的小羊駝圖示（Ollama）已啟動，或改用雲端 Gemini Live API。",
            [],
        )

    installed = [
        str(m.get("name") or "").strip()
        for m in (data.get("models") or [])
        if str(m.get("name") or "").strip()
    ]
    if not target:
        return bool(installed), ("已找到本機模型" if installed else "本機尚未下載任何 Ollama 模型"), installed

    target_low = target.lower()
    for name in installed:
        n_low = name.lower()
        if n_low == target_low or (":" not in target_low and n_low == f"{target_low}:latest"):
            return True, f"本機 Ollama 模型已就緒：{name}", installed

    avail_str = "、".join(installed) if installed else "（尚未下載任何模型）"
    return (
        False,
        f"本機 Ollama 尚未下載模型「{target}」（目前已安裝：{avail_str}）。\n"
        f"請展開進階設定改選已安裝的模型，或在 PowerShell 執行：ollama pull {target}",
        installed,
    )


def _unload_ollama_model(ollama_model: str, base_url: str = "http://127.0.0.1:11434") -> None:
    """Releases RTX GPU VRAM immediately after local Ollama translation finishes."""
    try:
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/api/generate",
            data=json.dumps({"model": ollama_model, "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception:
        pass


async def _translate_batch_live_ws(
    api_key: str,
    model_id: str,
    batch_texts: List[str],
    glossary_prompt: str,
    log_cb: Callable[[str], None],
    context_lines: Optional[List[str]] = None,
    upcoming_lines: Optional[List[str]] = None,
    video_title: str = "",
) -> List[str]:
    """
    Translates a batch using 100% Free Tier Unlimited Live API WebSocket.
    Prefers TEXT modality (zero TTS->ASR distortion on proper nouns & numbers) and seamlessly
    falls back to AUDIO+transcription if a model does not support TEXT modality.
    """
    sys_prompt, user_payload = _build_translation_prompts(
        batch_texts, glossary_prompt, context_lines, upcoming_lines, video_title
    )

    preferred_modalities = ["AUDIO"] if _MODEL_TEXT_MODE_SUPPORT.get(model_id) is False else ["TEXT", "AUDIO"]
    last_err: Optional[Exception] = None
    for mod in preferred_modalities:
        try:
            res = await _translate_batch_live_ws_once(
                api_key=api_key,
                model_id=model_id,
                sys_prompt=sys_prompt,
                user_payload=user_payload,
                expected_count=len(batch_texts),
                modality=mod,
            )
            if mod == "TEXT" and model_id not in _MODEL_TEXT_MODE_SUPPORT:
                _MODEL_TEXT_MODE_SUPPORT[model_id] = True
                log_cb(f"⚡ {model_id} 已啟用純文字（TEXT）零失真模式")
            return res
        except Exception as e:
            last_err = e
            err_low = str(e).lower()
            is_quota = ("quota" in err_low) or ("429" in err_low) or ("resource_exhausted" in err_low)
            if mod == "TEXT" and not is_quota:
                if _MODEL_TEXT_MODE_SUPPORT.get(model_id) is not False:
                    _MODEL_TEXT_MODE_SUPPORT[model_id] = False
                    log_cb(f"ℹ️ {model_id} 不支援純文字模態，自動切換為 AUDIO 轉錄通道")
                continue
            raise
    assert last_err is not None
    raise last_err


def _parse_numbered_translation(full_text: str, expected_count: int) -> List[str]:
    """Parses `[1] ...`, `[2] ...` output (inline or multiline) back into a fixed-length list."""
    mapping: Dict[int, str] = {}
    # Support both multiline and inline `[1] ... [2] ...` spoken transcription format
    matches = list(re.finditer(r"\[(\d+)\]\s*", full_text))
    if matches:
        for i, m in enumerate(matches):
            idx = int(m.group(1))
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(full_text)
            seg = full_text[start:end].strip()
            if 1 <= idx <= expected_count and seg:
                mapping[idx] = seg
    if len(mapping) >= max(1, (expected_count + 1) // 2):
        return [mapping.get(i + 1, "") for i in range(expected_count)]
    non_empty = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
    if len(non_empty) == expected_count:
        return [re.sub(r"^\[\d+\]\s*", "", ln) for ln in non_empty]
    return []


def export_to_srt(cues: List[dict], out_path: Path, bilingual: bool = False) -> Path:
    """Exports translated cues to a standard UTF-8 .srt subtitle file."""
    def fmt(sec: float) -> str:
        ms = int(round((sec - int(sec)) * 1000))
        s = int(sec)
        h, rem = divmod(s, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    blocks = []
    for idx, c in enumerate(cues, start=1):
        trans = (c.get("trans") or c.get("orig") or "").strip()
        orig = (c.get("orig") or "").strip()
        body = f"{trans}\n{orig}" if (bilingual and orig and orig != trans) else trans
        blocks.append(f"{idx}\n{fmt(c['start'])} --> {fmt(c['end'])}\n{body}\n")
    out_path.write_text("\n".join(blocks), encoding="utf-8")
    return out_path


def _get_partial_cache_path(video_id: str) -> Path:
    CACHE_DIR.mkdir(exist_ok=True)
    return CACHE_DIR / f"{video_id}_partial.json"


def _count_contiguous_translated(cues: List[dict]) -> int:
    """Returns how many cues from index 0 onward are contiguously translated (no gaps)."""
    cnt = 0
    for c in cues:
        if (c.get("trans") or "").strip():
            cnt += 1
        else:
            break
    return cnt


class _StreamingVodTranslator:
    """
    Thread-safe 3-worker Live API translator that accepts dynamically appended cues
    (for Route B Whisper chunk-by-chunk watch-while-translating) as well as static Route A cues.
    Guarantees:
    - Front-to-back chronological queue order
    - Watch-ready notification ONLY after the first N cues are contiguously translated (no raw foreign gap)
    - Automatic repair pass for any skipped/missing numbered lines (never silently writes raw Japanese as trans)
    """

    def __init__(
        self,
        cues: List[dict],
        cues_lock: threading.Lock,
        api_key: str,
        glossary_prompt: str,
        partial_path: Path,
        meta: dict,
        log_cb: Callable[[str], None],
        progress_cb: Callable[[int, str], None],
        cancel_event: threading.Event,
        partial_update_cb: Optional[Callable[[dict], None]] = None,
        translator_engine: str = "live_api",
        ollama_model: str = "qwen2.5:7b",
        ollama_cooldown_sec: float = 0.35,
    ):
        self.cues = cues
        self.cues_lock = cues_lock
        self.api_key = api_key
        self.glossary_prompt = glossary_prompt
        self.partial_path = partial_path
        self.meta = meta
        self.log_cb = log_cb
        self.progress_cb = progress_cb
        self.cancel_event = cancel_event
        self.partial_update_cb = partial_update_cb
        self.translator_engine = (translator_engine or "live_api").strip().lower()
        self.ollama_model = (ollama_model or "qwen2.5:7b").strip()
        self.ollama_cooldown_sec = max(0.0, float(ollama_cooldown_sec or 0.0))

        # Use single sequential GPU worker for local Ollama (peak tok/s, zero KV-cache VRAM bloat on 8GB)
        self.worker_count = 1 if self.translator_engine == "ollama" else 5
        self.batch_size = 10 if self.translator_engine == "ollama" else 6
        self.primary_models = ["gemini-4-live", "gemini-3.8-live", "gemini-3.1-flash-live-preview"]
        self.fallback_model = "gemini-3.1-flash-live-preview"
        self.glossary_total = _count_glossary_terms(glossary_prompt)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._queue: Optional[asyncio.Queue] = None
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._producer_done = False
        self._batch_counter = 0
        self._exc: Optional[BaseException] = None

        self.done_count = 0
        self.completed_batches = 0
        self.glossary_hit_batches = 0
        self.glossary_hit_terms = 0
        self.notified_watch_ready = False

    def start(self):
        if self.glossary_total > 0:
            self.log_cb(f"📚 本機詞庫已載入：共 {self.glossary_total} 詞（智慧過濾模式）")
        else:
            self.log_cb("ℹ️ 目前未勾選本機詞庫（純模型翻譯）")

        with self.cues_lock:
            self.done_count = sum(1 for c in self.cues if (c.get("trans") or "").strip())
            contig = _count_contiguous_translated(self.cues)
            total = len(self.cues)
            snapshot = [dict(c) for c in self.cues] if self.done_count > 0 else []

        if self.done_count > 0 and snapshot:
            self.log_cb(f"斷點續翻：已保留 {self.done_count} 句，剩餘 {total - self.done_count} 句...")
            ready_th = min(15, max(1, total))
            if self.partial_update_cb:
                self.partial_update_cb({
                    "video_id": self.meta.get("video_id", ""),
                    "title": self.meta.get("title", ""),
                    "cues": snapshot,
                    "translated_count": self.done_count,
                    "total_cues": total,
                    "ready_to_watch": contig >= ready_th,
                })
            if contig >= ready_th:
                self.notified_watch_ready = True
                self.log_cb(f"🎬 前段已有 {contig} 句連貫快取字幕，現在就能先開播「邊翻邊看」！")

        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._started.wait(timeout=5.0)

    def enqueue_indices(self, indices: List[int]):
        if not indices or not self._loop or not self._queue:
            return
        for i in range(0, len(indices), self.batch_size):
            batch = indices[i : i + self.batch_size]
            b_idx = self._batch_counter
            self._batch_counter += 1
            self._loop.call_soon_threadsafe(self._queue.put_nowait, (b_idx, batch))

    def finish_and_join(self):
        self._producer_done = True
        if self._loop and self._queue:
            for _ in range(self.worker_count):
                self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
        if self._thread:
            self._thread.join()
        if self._exc:
            raise self._exc

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._queue = asyncio.Queue()
        self._started.set()
        try:
            self._loop.run_until_complete(self._main_async())
        except BaseException as e:
            self._exc = e
        finally:
            self._loop.close()

    async def _translate_indices_once(self, b_idx: int, idx_list: List[int]) -> Optional[List[str]]:
        with self.cues_lock:
            texts = [self.cues[i]["orig"] for i in idx_list]
            first_i = idx_list[0] if idx_list else 0
            last_i = idx_list[-1] if idx_list else 0
            context_lines = []
            for j in range(max(0, first_i - 4), first_i):
                orig_j = (self.cues[j].get("orig") or "").strip()
                if not orig_j:
                    continue
                trans_j = (self.cues[j].get("trans") or "").strip()
                if trans_j and not _needs_retranslation(self.cues[j], str(self.meta.get("source_lang") or "")):
                    context_lines.append(f"{orig_j} => {trans_j}")
                else:
                    context_lines.append(orig_j)
            upcoming_lines = [
                (self.cues[j].get("orig") or "").strip()
                for j in range(last_i + 1, min(len(self.cues), last_i + 3))
                if (self.cues[j].get("orig") or "").strip()
            ]
        if self.translator_engine == "ollama":
            for attempt in range(3):
                if self.cancel_event.is_set():
                    return None
                try:
                    return await asyncio.to_thread(
                        _translate_batch_ollama_sync,
                        self.ollama_model,
                        texts,
                        self.glossary_prompt,
                        context_lines,
                        upcoming_lines,
                        str(self.meta.get("title") or ""),
                    )
                except Exception as e:
                    if attempt < 2:
                        await asyncio.sleep(1.0)
                    else:
                        self.log_cb(f"⚠️ 本機 Ollama 第 {idx_list[0] + 1}~{idx_list[-1] + 1} 句暫時失敗（{str(e)[:70]}）")
                        return [""] * len(idx_list)
            return None

        model_seq = [
            self.primary_models[b_idx % len(self.primary_models)],
            self.primary_models[(b_idx + 1) % len(self.primary_models)],
            self.fallback_model,
            self.primary_models[b_idx % len(self.primary_models)],
            self.primary_models[(b_idx + 1) % len(self.primary_models)],
        ]
        for attempt, mid in enumerate(model_seq):
            if self.cancel_event.is_set():
                return None
            try:
                return await _translate_batch_live_ws(
                    self.api_key,
                    mid,
                    texts,
                    self.glossary_prompt,
                    self.log_cb,
                    context_lines=context_lines,
                    upcoming_lines=upcoming_lines,
                    video_title=str(self.meta.get("title") or ""),
                )
            except Exception as e:
                err_low = str(e).lower()
                is_quota = ("quota" in err_low) or ("429" in err_low) or ("resource_exhausted" in err_low) or ("1011" in err_low)
                if attempt < len(model_seq) - 1:
                    wait_s = 15.0 if is_quota else 1.5
                    if attempt >= 2 and is_quota:
                        wait_s = 25.0
                    self.log_cb(f"第 {idx_list[0] + 1}~{idx_list[-1] + 1} 句遇單分鐘限流，冷卻 {int(wait_s)} 秒後換通道重試...")
                    for _ in range(int(wait_s * 2)):
                        if self.cancel_event.is_set():
                            return None
                        await asyncio.sleep(0.5)
                else:
                    self.log_cb(f"⚠️ 第 {idx_list[0] + 1}~{idx_list[-1] + 1} 句暫時失敗（{e}），稍後自動補翻")
                    return [""] * len(idx_list)
        return None

    async def _apply_batch_result(self, idx_list: List[int], translated: List[str], matched_cnt: int):
        with self.cues_lock:
            newly_done = 0
            for cue_i, tr in zip(idx_list, translated):
                clean_tr = (tr or "").strip()
                if clean_tr:
                    if not (self.cues[cue_i].get("trans") or "").strip():
                        newly_done += 1
                    self.cues[cue_i]["trans"] = clean_tr
            self.done_count += newly_done
            self.completed_batches += 1
            if matched_cnt > 0:
                self.glossary_hit_batches += 1
                self.glossary_hit_terms += matched_cnt
            total = len(self.cues)
            contig = _count_contiguous_translated(self.cues)
            snapshot = [dict(c) for c in self.cues]
            save_now = (self.completed_batches % 5 == 0)

        ready_th = min(15, max(1, total))
        is_ready = contig >= ready_th
        if not self.notified_watch_ready and is_ready:
            self.notified_watch_ready = True
            self.log_cb(f"🎬 前段字幕已就緒（前 {contig} 句已連貫翻完），現在就能切回瀏覽器先開播「邊翻邊看」！")

        if self._producer_done:
            watch_hint = " · 🎬 可先開播邊翻邊看" if self.notified_watch_ready else ""
            pct = 60 + int((self.done_count / max(1, total)) * 38)
            self.progress_cb(pct, f"穩速並發翻譯中：{self.done_count} / {total} 句{watch_hint}")

        if self.partial_update_cb:
            self.partial_update_cb({
                "video_id": self.meta.get("video_id", ""),
                "title": self.meta.get("title", ""),
                "cues": snapshot,
                "translated_count": self.done_count,
                "total_cues": total,
                "ready_to_watch": self.notified_watch_ready,
            })

        if save_now:
            try:
                self.partial_path.write_text(
                    json.dumps({**self.meta, "cues": snapshot}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass

    async def _worker(self):
        assert self._queue is not None
        while not self.cancel_event.is_set():
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            b_idx, idx_list = item
            with self.cues_lock:
                texts = [self.cues[i]["orig"] for i in idx_list]
            matched_cnt = len(_match_glossary_items(self.glossary_prompt, texts)) if self.glossary_total > 0 else 0
            translated = await self._translate_indices_once(b_idx, idx_list)
            if self.cancel_event.is_set() or translated is None:
                self._queue.task_done()
                return
            await self._apply_batch_result(idx_list, translated, matched_cnt)
            self._queue.task_done()
            if self.translator_engine == "ollama" and self.ollama_cooldown_sec > 0 and not self.cancel_event.is_set():
                await asyncio.sleep(self.ollama_cooldown_sec)

    async def _main_async(self):
        workers = [asyncio.create_task(self._worker()) for _ in range(self.worker_count)]
        await asyncio.gather(*workers)

        if self.cancel_event.is_set():
            with self.cues_lock:
                snapshot = [dict(c) for c in self.cues]
            try:
                self.partial_path.write_text(
                    json.dumps({**self.meta, "cues": snapshot}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass
            raise InterruptedError("使用者已取消")

        # Automatic repair pass for any missing/skipped OR untranslated Japanese leakage lines
        src_lang_meta = str(self.meta.get("source_lang") or "")
        with self.cues_lock:
            missing = [i for i, c in enumerate(self.cues) if _needs_retranslation(c, src_lang_meta)]
        if missing:
            self.log_cb(f"🔧 偵測到 {len(missing)} 句遺漏或日文殘留，啟動自動補翻...")
            repair_batches = [missing[i : i + 3] for i in range(0, len(missing), 3)]
            sem = asyncio.Semaphore(2)

            async def repair_one(r_idx: int, idx_list: List[int]):
                async with sem:
                    if self.cancel_event.is_set():
                        return
                    with self.cues_lock:
                        texts = [self.cues[i]["orig"] for i in idx_list]
                    matched_cnt = len(_match_glossary_items(self.glossary_prompt, texts)) if self.glossary_total > 0 else 0
                    translated = await self._translate_indices_once(r_idx + 1000, idx_list)
                    if translated:
                        await self._apply_batch_result(idx_list, translated, matched_cnt)

            await asyncio.gather(*(repair_one(ri, il) for ri, il in enumerate(repair_batches)))

        if self.cancel_event.is_set():
            raise InterruptedError("使用者已取消")

        if self.glossary_total > 0:
            self.log_cb(f"📚 詞庫套用統計：共 {self.glossary_hit_batches} 批次命中、累計注入 {self.glossary_hit_terms} 詞次")
        if self.translator_engine == "ollama":
            await asyncio.to_thread(_unload_ollama_model, self.ollama_model)
            self.log_cb(f"🧹 已自動卸載本機 Ollama 模型（{self.ollama_model}），完整釋放 8GB VRAM")


async def _translate_all_cues_concurrent(
    cues: List[dict],
    api_key: str,
    glossary_prompt: str,
    partial_path: Path,
    meta: dict,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[int, str], None],
    cancel_event: threading.Event,
    partial_update_cb: Optional[Callable[[dict], None]] = None,
) -> None:
    """Convenience wrapper around _StreamingVodTranslator for static cue lists (Route A / resume)."""
    cues_lock = threading.Lock()
    translator = _StreamingVodTranslator(
        cues=cues,
        cues_lock=cues_lock,
        api_key=api_key,
        glossary_prompt=glossary_prompt,
        partial_path=partial_path,
        meta=meta,
        log_cb=log_cb,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
        partial_update_cb=partial_update_cb,
    )
    pending_indices = [i for i, c in enumerate(cues) if not (c.get("trans") or "").strip()]
    translator.start()
    translator.enqueue_indices(pending_indices)
    translator.finish_and_join()


def _filter_in_game_hsr_dialogue(
    cues: List[dict],
    title: str,
    glossary_prompt: str,
    log_cb: Callable[[str], None],
) -> List[dict]:
    """
    When dual-track game OCR is active on an HSR Japanese VOD, strips official in-game voiced lines
    from Whisper cues so the bottom white VTuber subtitle won't duplicate the warm-gold official bar.
    """
    is_hsr = (
        any(k in (title or "") for k in ("スターレイル", "星穹鐵道", "崩鐵", "崩鉄", "Star Rail"))
        or ("星穹列車" in (glossary_prompt or ""))
    )
    if not is_hsr or not cues:
        return cues
    try:
        from hsr_textmap_sync import get_hsr_textmap_index

        tm_idx = get_hsr_textmap_index()
        if not tm_idx.get_stats().get("ready"):
            return cues
    except Exception:
        return cues

    filtered: List[dict] = []
    dropped_cnt = 0
    trimmed_cnt = 0
    for c in cues:
        orig = (c.get("orig") or "").strip()
        cleaned, modified = tm_idx.strip_official_ja_dialogue(orig)
        if modified:
            if not cleaned:
                dropped_cnt += 1
                continue
            trimmed_cnt += 1
            nc = dict(c)
            nc["orig"] = cleaned
            filtered.append(nc)
        else:
            filtered.append(c)

    if dropped_cnt > 0 or trimmed_cnt > 0:
        log_cb(
            f"🎮 雙軌去重：已自動過濾混入音軌的遊戲官方台詞（整句移除 {dropped_cnt} 句、裁切混合句 {trimmed_cnt} 句），避免與上方金色原句重複！"
        )
    return filtered


def run_vod_pretranslation(
    url: str,
    api_key: str,
    source_lang: str,
    mode: str,
    whisper_model: str,
    glossary_prompt: str,
    force_refresh: bool,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[int, str], None],
    cancel_event: threading.Event,
    partial_update_cb: Optional[Callable[[dict], None]] = None,
    remove_bgm: bool = False,
    retranslate_only: bool = False,
    translator_engine: str = "live_api",
    ollama_model: str = "qwen2.5:7b",
    ollama_cooldown_sec: float = 0.35,
    filter_game_dialogue: bool = True,
) -> dict:
    """
    Runs the complete Hybrid A + B pre-translation pipeline synchronously (call from worker thread).
    Supports Whisper raw-transcript caching, checkpoint resume, and retranslate_only (skip GPU ASR).
    """
    video_id = extract_video_id(url)
    if not video_id:
        raise ValueError("無法解析影片網址，請貼入 YouTube 或 B站影片連結。")

    if (translator_engine or "").strip().lower() == "ollama":
        ok_ol, msg_ol, _ = check_ollama_model_ready(ollama_model)
        if not ok_ol:
            raise RuntimeError(msg_ol)
        log_cb(f"🦙 {msg_ol}")

    partial_path = _get_partial_cache_path(video_id)
    if not force_refresh and not retranslate_only:
        cached = load_cached_subtitles(video_id)
        if cached and cached.get("cues"):
            log_cb(f"命中本機快取！0 秒載入《{cached.get('title', video_id)}》（共 {len(cached['cues'])} 句）")
            progress_cb(100, f"已從快取載入（{len(cached['cues'])} 句），可立即 0 延遲觀看！")
            return cached

    cues: Optional[List[dict]] = None
    title = "未命名影片"
    detected_lang = source_lang
    method_used = "route_a_cc"

    # Retranslate-only mode: reuse existing cached transcript (0s skip download & GPU Whisper!)
    if retranslate_only:
        base_data = load_cached_subtitles(video_id)
        if (not base_data or not base_data.get("cues")) and partial_path.is_file():
            try:
                base_data = json.loads(partial_path.read_text(encoding="utf-8"))
            except Exception:
                base_data = None
        if base_data and base_data.get("cues"):
            title = base_data.get("title", title)
            detected_lang = _infer_lang_from_title(title, base_data.get("source_lang", detected_lang))
            method_used = base_data.get("method", "route_b_whisper")
            raw_list = base_data["cues"]
            est_dur = max((float(c.get("end") or 0.0) for c in raw_list), default=0.0)
            cleaned = [
                {"start": float(c["start"]), "end": float(c["end"]), "orig": (c.get("orig") or "").strip()}
                for c in raw_list
                if (c.get("orig") or "").strip() and not _is_whisper_hallucination(c.get("orig", ""), float(c.get("start") or 0.0), est_dur)
            ]
            before_cnt = len(cleaned)
            if (detected_lang or "").lower().startswith("ja"):
                cleaned = _merge_short_ja_cues(cleaned, detected_lang)
            cues = cleaned
            log_cb(
                f"⚡ 僅重翻模式：沿用本機既有原文（{before_cnt} 句 → 合併整理後 {len(cues)} 句），"
                "0 秒跳過下載與顯卡轉錄，直接以最新詞庫與 5 通道重翻！"
            )
            progress_cb(58, f"已沿用快取原文（{len(cues)} 句），啟動 5 通道高速重翻...")
        else:
            log_cb("ℹ️ 尚無本機原文快取可沿用，將自動執行完整轉錄與翻譯流程")

    if not cues:
        ok, missing = check_vod_dependencies()
        if not ok:
            raise RuntimeError(
                f"尚未安裝影片預翻套件：{', '.join(missing)}。請點擊介面上的「📦 安裝預翻套件」或執行 install_vod_deps.bat。"
            )

    # Resume from partial Whisper/translation checkpoint if present
    if not cues and not force_refresh and not retranslate_only and partial_path.is_file():
        try:
            pdata = json.loads(partial_path.read_text(encoding="utf-8"))
            if pdata.get("cues"):
                cues = pdata["cues"]
                title = pdata.get("title", title)
                detected_lang = pdata.get("source_lang", detected_lang)
                method_used = pdata.get("method", "route_b_whisper")
                log_cb(f"命中 Whisper 中繼快取（共 {len(cues)} 句），跳過轉錄直接接續翻譯！")
                progress_cb(60, f"已載入中繼時間軸（{len(cues)} 句），接續高速翻譯...")
        except Exception:
            cues = None

    work_dir = Path(tempfile.mkdtemp(prefix="vod_pretrans_"))
    try:
        streamed_translator: Optional[_StreamingVodTranslator] = None
        cues_lock = threading.Lock()
        meta = {
            "video_id": video_id,
            "url": url,
            "title": title,
            "source_lang": detected_lang,
            "target_lang": "zh-Hant",
            "method": method_used,
        }

        if not cues:
            if mode == "hybrid":
                progress_cb(5, "【路線 A】檢查影片現有 CC 字幕...")
                cues, title, detected_lang = extract_cues_route_a(url, source_lang, work_dir, log_cb)

            if not cues:
                method_used = "route_b_whisper"
                meta["method"] = method_used
                shared_cues: List[dict] = []

                def on_whisper_chunk(chunk_cues: List[dict], v_title: str, det_lang: str, chunk_idx: int):
                    nonlocal streamed_translator, title, detected_lang
                    title = v_title
                    detected_lang = det_lang
                    meta["title"] = title
                    meta["source_lang"] = detected_lang
                    is_zh = detected_lang.lower() in ("zh-hant", "zh-tw", "zh-hk")
                    with cues_lock:
                        start_idx = len(shared_cues)
                        for item in chunk_cues:
                            if is_zh:
                                item["trans"] = item["orig"]
                            shared_cues.append(item)
                        new_indices = list(range(start_idx, len(shared_cues)))
                        snapshot = [dict(c) for c in shared_cues]

                    # Save Whisper progress immediately
                    try:
                        partial_path.write_text(
                            json.dumps({**meta, "cues": snapshot}, ensure_ascii=False),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass

                    if is_zh:
                        if partial_update_cb:
                            partial_update_cb({
                                "video_id": video_id,
                                "title": title,
                                "cues": snapshot,
                                "translated_count": len(snapshot),
                                "total_cues": len(snapshot),
                                "ready_to_watch": True,
                            })
                        return

                    if streamed_translator is None:
                        log_cb(f"🚀 第 1 段轉錄完成（{len(chunk_cues)} 句），立即啟動背景 3 通道同步翻譯！")
                        streamed_translator = _StreamingVodTranslator(
                            cues=shared_cues,
                            cues_lock=cues_lock,
                            api_key=api_key,
                            glossary_prompt=glossary_prompt,
                            partial_path=partial_path,
                            meta=meta,
                            log_cb=log_cb,
                            progress_cb=progress_cb,
                            cancel_event=cancel_event,
                            partial_update_cb=partial_update_cb,
                        )
                        streamed_translator.start()
                    else:
                        log_cb(f"➕ 第 {chunk_idx} 段轉錄完成（+{len(chunk_cues)} 句），已排入背景翻譯佇列！")
                    streamed_translator.enqueue_indices(new_indices)

                try:
                    # VRAM safety scheduling: when using local Ollama, finish & unload Whisper BEFORE launching Ollama
                    chunk_cb = None if translator_engine == "ollama" else on_whisper_chunk
                    if translator_engine == "ollama":
                        log_cb(f"🛡️ VRAM 錯峰調度：先完成 Whisper GPU 轉錄並釋放顯卡，再啟動本機 Ollama（{ollama_model}）全速翻譯")
                    rb_cues, title, detected_lang = extract_cues_route_b(
                        url, source_lang, whisper_model, work_dir, log_cb, progress_cb, cancel_event,
                        on_chunk_cues_cb=chunk_cb,
                        glossary_prompt=glossary_prompt,
                        remove_bgm=remove_bgm,
                    )
                    if chunk_cb is None:
                        shared_cues = rb_cues
                        try:
                            partial_path.write_text(
                                json.dumps({**meta, "title": title, "source_lang": detected_lang, "cues": shared_cues}, ensure_ascii=False),
                                encoding="utf-8",
                            )
                        except Exception:
                            pass
                except BaseException:
                    cancel_event.set()
                    if streamed_translator is not None:
                        try:
                            streamed_translator.finish_and_join()
                        except Exception:
                            pass
                    raise

                cues = shared_cues
                meta["title"] = title
                meta["source_lang"] = detected_lang
                if cancel_event.is_set():
                    if streamed_translator is not None:
                        streamed_translator.finish_and_join()
                    raise InterruptedError("使用者已取消")

                if streamed_translator is not None:
                    log_cb(f"全部音段轉錄完成（共 {len(cues)} 句），等待背景翻譯收尾...")
                    streamed_translator.finish_and_join()
                else:
                    log_cb("偵測到字幕已是繁體中文，直接完成載入！")
            else:
                meta["title"] = title
                meta["source_lang"] = detected_lang
                partial_path.write_text(json.dumps({**meta, "cues": cues}, ensure_ascii=False), encoding="utf-8")
                log_cb("已存檔時間軸中繼快取（支援斷點續翻）")
        else:
            meta["title"] = title
            meta["source_lang"] = detected_lang

        # Static translation path for Route A or resumed _partial.json
        if streamed_translator is None and method_used != "route_b_whisper" or (
            streamed_translator is None and any(not (c.get("trans") or "").strip() for c in cues)
        ):
            already_zh_hant = detected_lang.lower() in ("zh-hant", "zh-tw", "zh-hk")
            if already_zh_hant:
                for c in cues:
                    c["trans"] = c["orig"]
                log_cb("偵測到字幕已是繁體中文，直接完成載入！")
            else:
                if filter_game_dialogue and (detected_lang or "").lower().startswith("ja"):
                    cues = _filter_in_game_hsr_dialogue(cues, title, glossary_prompt, log_cb)
                if translator_engine == "ollama":
                    cool_txt = f"，🌿 護卡喘氣 {ollama_cooldown_sec:.2f}s/批" if ollama_cooldown_sec > 0 else ""
                    progress_cb(60, f"啟動本機 RTX Ollama 純文字翻譯（{ollama_model}）...")
                    log_cb(f"🚀 啟動本機 RTX Ollama 純文字零失真翻譯（{ollama_model}，{len(cues)} 句，每批 10 句 / ctx=2048{cool_txt}）...")
                else:
                    progress_cb(60, f"啟動 5 通道並發翻譯（gemini-4-live + 3.8-live + 3.1-flash-live）...")
                    log_cb(f"啟動 5 通道免費無限量並發翻譯（{len(cues)} 句，每批 6 句＋雙向滑動上下文）...")
                translator = _StreamingVodTranslator(
                    cues=cues,
                    cues_lock=cues_lock,
                    api_key=api_key,
                    glossary_prompt=glossary_prompt,
                    partial_path=partial_path,
                    meta=meta,
                    log_cb=log_cb,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                    partial_update_cb=partial_update_cb,
                    translator_engine=translator_engine,
                    ollama_model=ollama_model,
                    ollama_cooldown_sec=ollama_cooldown_sec,
                )
                pending = [i for i, c in enumerate(cues) if not (c.get("trans") or "").strip()]
                translator.start()
                translator.enqueue_indices(pending)
                translator.finish_and_join()

        result = {
            **meta,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "cues": cues,
        }
        save_cached_subtitles(video_id, result)
        try:
            if partial_path.exists():
                partial_path.unlink()
        except Exception:
            pass
        progress_cb(100, f"預翻完成！共 {len(cues)} 句，已快取並與瀏覽器同步就緒")
        log_cb(f"✅ 預翻完成並寫入快取：{video_id}.json（共 {len(cues)} 句）")
        return result
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
