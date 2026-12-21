"""
Anti-Cheat Safe Screen Region Translator (Game Chat & On-Screen Text)
- Pure Qt QScreen.grabWindow() capture (ZERO game memory access, ZERO DLL injection).
- Fast 64x32 grayscale pixel-diff detection: 0 API calls when chat box has no new messages.
- 100% Free Tier Unlimited Gemini Live API (gemini-4-live / gemini-3.8-live) native vision.
- Specialized for Korean slang (ㅋㅋ, ㄱㄱ, ㅅㄱ, ㅈㅅ), Brazilian Portuguese (kk, bora, mano, vlw),
  Japanese, and English in-game chat.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
import threading
from typing import List, Optional, Tuple

import numpy as np
from PySide6.QtCore import QBuffer, QIODevice, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QWidget


class RegionSelectorOverlay(QWidget):
    """Full-virtual-desktop translucent overlay for dragging a screen capture rectangle."""
    region_selected = Signal(int, int, int, int)  # global x, y, w, h
    cancelled = Signal()

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowStaysOnTopHint
            | Qt.FramelessWindowHint
            | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setCursor(Qt.CrossCursor)

        # Cover all connected monitors
        vrect = QRect()
        for scr in QGuiApplication.screens():
            vrect = vrect.united(scr.geometry())
        self._vrect = vrect
        self.setGeometry(vrect)

        self._dragging = False
        self._start_pt = QPoint()
        self._end_pt = QPoint()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 115))

        # Instruction banner at top center of primary screen
        primary = QGuiApplication.primaryScreen().geometry()
        local_top_x = primary.x() - self._vrect.x() + primary.width() // 2
        local_top_y = primary.y() - self._vrect.y() + 48
        banner = QRect(local_top_x - 240, local_top_y, 480, 42)
        painter.setBrush(QColor(15, 23, 42, 225))
        painter.setPen(QPen(QColor("#38bdf8"), 2))
        painter.drawRoundedRect(banner, 10, 10)
        painter.setPen(QColor("#f8fafc"))
        painter.setFont(QFont("Microsoft JhengHei", 11, QFont.Bold))
        painter.drawText(banner, Qt.AlignCenter, "拖曳滑鼠框選「遊戲聊天室」區域（按 ESC 取消）")

        if self._dragging:
            sel = QRect(self._start_pt, self._end_pt).normalized()
            if sel.width() > 4 and sel.height() > 4:
                painter.setCompositionMode(QPainter.CompositionMode_Clear)
                painter.fillRect(sel, Qt.transparent)
                painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
                painter.setPen(QPen(QColor("#10b981"), 3))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(sel)
                painter.setPen(QColor("#a7f3d0"))
                painter.setFont(QFont("Consolas", 10, QFont.Bold))
                painter.drawText(
                    sel.left() + 4,
                    max(20, sel.top() - 8),
                    f"{sel.width()} × {sel.height()} px",
                )

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._start_pt = event.position().toPoint()
            self._end_pt = self._start_pt
            self.update()
        elif event.button() == Qt.RightButton:
            self.close()
            self.cancelled.emit()

    def mouseMoveEvent(self, event):
        if self._dragging:
            self._end_pt = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._dragging:
            self._dragging = False
            sel = QRect(self._start_pt, self._end_pt).normalized()
            self.close()
            if sel.width() >= 24 and sel.height() >= 16:
                gx = sel.x() + self._vrect.x()
                gy = sel.y() + self._vrect.y()
                self.region_selected.emit(gx, gy, sel.width(), sel.height())
            else:
                self.cancelled.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
            self.cancelled.emit()


def capture_region(x: int, y: int, w: int, h: int) -> Tuple[Optional[QPixmap], bytes, Optional[np.ndarray]]:
    """
    Captures global desktop rectangle (x, y, w, h) safely using Qt QScreen.grabWindow.
    Returns (QPixmap, jpeg_bytes, 64x32 grayscale numpy array for change detection).
    """
    center = QPoint(x + w // 2, y + h // 2)
    screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
    if screen is None:
        return None, b"", None
    sg = screen.geometry()
    # Coordinates relative to that screen
    rx = x - sg.x()
    ry = y - sg.y()
    pix = screen.grabWindow(0, rx, ry, w, h)
    if pix.isNull():
        return None, b"", None

    # Encode JPEG (cap max width at 960px to keep token usage low & crisp)
    send_pix = pix
    if send_pix.width() > 960:
        send_pix = send_pix.scaledToWidth(960, Qt.SmoothTransformation)
    qbuf = QBuffer()
    qbuf.open(QIODevice.WriteOnly)
    send_pix.save(qbuf, "JPG", 82)
    jpeg_bytes = bytes(qbuf.data())
    qbuf.close()

    # Build tiny 64x32 grayscale array for fast pixel-diff
    small = pix.toImage().scaled(64, 32, Qt.IgnoreAspectRatio, Qt.FastTransformation).convertToFormat(QImage.Format_Grayscale8)
    bpl = small.bytesPerLine()
    ptr = small.constBits()
    arr = np.frombuffer(ptr, dtype=np.uint8, count=bpl * 32).reshape((32, bpl))[:, :64].copy()
    return pix, jpeg_bytes, arr


def compute_frame_diff(prev_thumb: Optional[np.ndarray], cur_thumb: Optional[np.ndarray]) -> float:
    """Returns mean absolute grayscale pixel difference (0.0 ~ 255.0)."""
    if prev_thumb is None or cur_thumb is None:
        return 255.0
    if prev_thumb.shape != cur_thumb.shape:
        return 255.0
    return float(np.mean(np.abs(prev_thumb.astype(np.float32) - cur_thumb.astype(np.float32))))


async def _vision_translate_once_ws(
    api_key: str,
    model_id: str,
    jpeg_bytes: bytes,
    recent_lines: List[str],
    lang_hint: str,
    glossary_prompt: str,
    force_all: bool = False,
) -> List[str]:
    """Sends a cropped game-chat JPEG to 100% Free Unlimited Gemini Live API and returns translated lines."""
    import websockets

    ws_url = (
        "wss://generativelanguage.googleapis.com/ws/"
        f"google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={api_key}"
    )

    recent_block = ""
    if recent_lines and not force_all:
        joined = "\n".join(f"- {ln}" for ln in recent_lines[-6:])
        recent_block = (
            "\nAlready translated recently (DO NOT repeat these unless there is genuinely new text below them):\n"
            f"{joined}\n"
        )

    sys_prompt = (
        "You are a fast, street-smart game chat translator for Taiwan gamers (繁體中文、台灣口語). "
        "Look at the cropped in-game chat / screen image and translate foreign text (Korean, Brazilian Portuguese, "
        "English, Japanese, etc.) accurately into natural Taiwan Traditional Chinese.\n"
        "Understand gaming slang & abbreviations naturally:\n"
        "- Korean: ㅋㅋ/ㅎㅎ (笑/哈哈), ㄱㄱ (衝/走起), ㅅㄱ (辛苦了), ㅈㅅ (抱歉), ㅇㅇ (嗯/好), ㅂㅂ (掰), ㄷㄷ (抖/扯), ㅁㅊ (瘋了), 님 (哥/大佬).\n"
        "- Brazilian Portuguese: kk/kkk/rs (哈哈), bora/vamo (走起/衝), mano/cara (兄弟/老兄), vlw (謝啦), mds (天啊), pqp/fdp/vsf (保留原語氣翻成口語罵人話).\n"
        "STRICT OUTPUT RULES:\n"
        "1. Output ONLY the translated lines, one message per line (format: `玩家名: 翻譯內容` or just `翻譯內容`).\n"
        "2. If there is NO readable foreign text or NO NEW messages compared to the already-translated list, output ONLY: NO_NEW_TEXT\n"
        "3. ZERO explanations, ZERO greetings, ZERO markdown fences.\n"
        + (f"\nFocus language hint: {lang_hint}\n" if lang_hint else "")
        + (f"\nGlossary:\n{glossary_prompt[:1200]}\n" if glossary_prompt else "")
        + recent_block
    )

    b64_img = base64.b64encode(jpeg_bytes).decode("ascii")
    user_instruction = (
        "Read and translate all visible foreign messages in this game screenshot into Taiwan Traditional Chinese."
        if force_all
        else "Translate ONLY the newest foreign chat message(s) at the bottom of this screenshot into Taiwan Traditional Chinese. If nothing new, reply NO_NEW_TEXT."
    )

    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=15) as ws:
        setup_msg = {
            "setup": {
                "model": f"models/{model_id}",
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "outputAudioTranscription": {},
                "generationConfig": {"responseModalities": ["AUDIO"]},
            }
        }
        await ws.send(json.dumps(setup_msg))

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
                "turns": [{
                    "role": "user",
                    "parts": [
                        {"inlineData": {"mimeType": "image/jpeg", "data": b64_img}},
                        {"text": user_instruction},
                    ],
                }],
                "turnComplete": True,
            }
        }))

        chunks: List[str] = []
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=25)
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
        if not full_text or "NO_NEW_TEXT" in full_text.upper():
            return []

        lines = []
        for ln in full_text.splitlines():
            clean = re.sub(r"^[-•*]\s*", "", ln.strip())
            if clean and "NO_NEW_TEXT" not in clean.upper():
                lines.append(clean)
        return lines


def translate_screen_image_sync(
    api_key: str,
    jpeg_bytes: bytes,
    recent_lines: List[str],
    lang_hint: str = "",
    glossary_prompt: str = "",
    force_all: bool = False,
) -> List[str]:
    """Synchronous wrapper with automatic fallback across gemini-4-live -> gemini-3.8-live."""
    loop = asyncio.new_event_loop()
    try:
        last_err = None
        for mid in ("gemini-4-live", "gemini-3.8-live", "gemini-3.1-flash-live-preview"):
            try:
                return loop.run_until_complete(
                    _vision_translate_once_ws(
                        api_key=api_key,
                        model_id=mid,
                        jpeg_bytes=jpeg_bytes,
                        recent_lines=recent_lines,
                        lang_hint=lang_hint,
                        glossary_prompt=glossary_prompt,
                        force_all=force_all,
                    )
                )
            except Exception as e:
                last_err = e
        raise RuntimeError(str(last_err or "視覺翻譯連線失敗"))
    finally:
        loop.close()


def crop_video_dialogue_from_jpeg(
    full_jpeg_bytes: bytes,
    video_rect: dict,
) -> Tuple[bytes, Optional[np.ndarray]]:
    """
    Thread-safe QImage cropper (no Pillow needed, safe in HTTP worker threads).
    Crops the lower-center game dialogue box region (y: 64%~94%, x: 10%~90%) of the
    browser <video> element from a captureVisibleTab JPEG, avoiding Vtuber avatars & UI corners.
    Returns (cropped_jpeg_bytes, 64x32 grayscale thumb array).
    """
    img = QImage.fromData(full_jpeg_bytes)
    if img.isNull():
        return b"", None

    iw, ih = img.width(), img.height()
    dpr = float(video_rect.get("dpr") or 1.0)
    vx = float(video_rect.get("left") or 0.0) * dpr
    vy = float(video_rect.get("top") or 0.0) * dpr
    vw = float(video_rect.get("width") or 0.0) * dpr
    vh = float(video_rect.get("height") or 0.0) * dpr

    if vw < 120 or vh < 80:
        vx, vy, vw, vh = 0.0, 0.0, float(iw), float(ih)

    # Target the lower-center RPG dialogue box (y: 65%~85%, x: 6%~94%) to capture full long lines
    cx = max(0, int(round(vx + vw * 0.06)))
    cy = max(0, int(round(vy + vh * 0.65)))
    cw = min(iw - cx, int(round(vw * 0.88)))
    ch = min(ih - cy, int(round(vh * 0.20)))
    if cw < 64 or ch < 28:
        return b"", None

    cropped = img.copy(cx, cy, cw, ch)
    if cropped.isNull():
        return b"", None

    send_img = cropped
    if send_img.width() > 960:
        send_img = send_img.scaledToWidth(960, Qt.SmoothTransformation)

    qbuf = QBuffer()
    qbuf.open(QIODevice.WriteOnly)
    send_img.save(qbuf, "JPG", 84)
    jpeg_bytes = bytes(qbuf.data())
    qbuf.close()

    small = cropped.scaled(64, 32, Qt.IgnoreAspectRatio, Qt.FastTransformation).convertToFormat(QImage.Format_Grayscale8)
    bpl = small.bytesPerLine()
    ptr = small.constBits()
    arr = np.frombuffer(ptr, dtype=np.uint8, count=bpl * 32).reshape((32, bpl))[:, :64].copy()
    return jpeg_bytes, arr


async def _game_dialogue_vision_once_ws(
    api_key: str,
    model_id: str,
    jpeg_bytes: bytes,
    glossary_prompt: str,
    video_title: str = "",
    prev_dialogue: str = "",
) -> str:
    """Reads & translates an in-game Japanese RPG dialogue box via 100% Free Unlimited Live API."""
    import websockets

    ws_url = (
        "wss://generativelanguage.googleapis.com/ws/"
        f"google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={api_key}"
    )

    title_line = f"影片標題（作品世界觀參考）：{video_title.strip()}\n" if (video_title or "").strip() else ""
    prev_line = f"上一句已翻譯的遊戲台詞（若畫面仍是同一句或無新對話請直接回 NO_DIALOGUE）：{prev_dialogue}\n" if prev_dialogue else ""
    sys_prompt = (
        "你是一位資深的台灣繁體中文日系遊戲劇情譯者（精通《崩壞：星穹鐵道》台服譯名與文風）。\n"
        + title_line
        + "請仔細閱讀截圖中「原本遊戲內的日文對話框（含說話角色名與台詞）」，精準翻譯成自然道地的台灣繁體中文：\n"
        "1. 若對話框上方有說話角色名，請嚴格輸出格式：`【角色名】台詞翻譯`；若無角色名只輸出台詞翻譯。\n"
        "2. 請「完全忽略」畫面上可能疊加的半透明黑底繁體中文字幕條（那是我們自己疊加的語音字幕），只讀取原本遊戲內的日文／外文台詞。\n"
        "3. 如果畫面上沒有清晰可讀的遊戲劇情對話框（例如純戰鬥畫面、選單、黑屏、只有零散 UI 按鈕或數字），請嚴格只輸出：`NO_DIALOGUE`。\n"
        "4. 數字一律保留阿拉伯數字，嚴禁腦補、解釋或加任何前後綴，只輸出單行結果。\n"
        + prev_line
        + (f"\n崩鐵／遊戲專有名詞表（請嚴格套用官方繁體中文譯名）：\n{glossary_prompt[:6000]}\n" if glossary_prompt else "")
    )

    b64_img = base64.b64encode(jpeg_bytes).decode("ascii")
    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=12) as ws:
        setup_msg = {
            "setup": {
                "model": f"models/{model_id}",
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "outputAudioTranscription": {},
                "generationConfig": {"responseModalities": ["AUDIO"]},
            }
        }
        await ws.send(json.dumps(setup_msg))

        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=12)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="ignore")
            data = json.loads(raw)
            if "error" in data:
                raise RuntimeError(data["error"].get("message", str(data["error"])))
            if "setupComplete" in data:
                break

        await ws.send(json.dumps({
            "clientContent": {
                "turns": [{
                    "role": "user",
                    "parts": [
                        {"inlineData": {"mimeType": "image/jpeg", "data": b64_img}},
                        {"text": "請讀取並翻譯畫面中原本遊戲的日文對話框台詞；若無遊戲對話請回 NO_DIALOGUE。"},
                    ],
                }],
                "turnComplete": True,
            }
        }))

        chunks: List[str] = []
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=20)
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

        full_text = " ".join(ln.strip() for ln in "".join(chunks).splitlines() if ln.strip()).strip()
        if not full_text or "NO_DIALOGUE" in full_text.upper() or "NO_NEW_TEXT" in full_text.upper():
            return ""
        return full_text


def translate_game_dialogue_frame_sync(
    api_key: str,
    jpeg_bytes: bytes,
    glossary_prompt: str = "",
    video_title: str = "",
    prev_dialogue: str = "",
) -> str:
    """Synchronous wrapper for game dialogue box vision translation across free Live API models."""
    loop = asyncio.new_event_loop()
    try:
        last_err = None
        for mid in ("gemini-4-live", "gemini-3.8-live", "gemini-3.1-flash-live-preview"):
            try:
                return loop.run_until_complete(
                    _game_dialogue_vision_once_ws(
                        api_key=api_key,
                        model_id=mid,
                        jpeg_bytes=jpeg_bytes,
                        glossary_prompt=glossary_prompt,
                        video_title=video_title,
                        prev_dialogue=prev_dialogue,
                    )
                )
            except Exception as e:
                last_err = e
        raise RuntimeError(str(last_err or "遊戲畫面視覺翻譯連線失敗"))
    finally:
        loop.close()


_OCR_LOCK = threading.Lock()
_JA_OCR_ENGINE = None
_JA_OCR_FAILED = False

OCR_MODELS_DIR = Path(__file__).resolve().parent / "ocr_models"
JA_REC_MODEL_PATH = OCR_MODELS_DIR / "japan_PP-OCRv3_rec_infer.onnx"
JA_REC_DICT_PATH = OCR_MODELS_DIR / "japan_dict.txt"


def _get_ja_ocr_engine():
    """Lazy-loads thread-safe local Japanese RapidOCR (PP-OCRv3 Japanese rec model, use_cls=False for speed)."""
    global _JA_OCR_ENGINE, _JA_OCR_FAILED
    if _JA_OCR_ENGINE is not None:
        return _JA_OCR_ENGINE
    if _JA_OCR_FAILED:
        return None
    with _OCR_LOCK:
        if _JA_OCR_ENGINE is not None:
            return _JA_OCR_ENGINE
        try:
            from rapidocr_onnxruntime import RapidOCR
            kwargs = {"use_cls": False}
            if JA_REC_MODEL_PATH.is_file() and JA_REC_DICT_PATH.is_file():
                kwargs["rec_model_path"] = str(JA_REC_MODEL_PATH)
                kwargs["rec_keys_path"] = str(JA_REC_DICT_PATH)
            _JA_OCR_ENGINE = RapidOCR(**kwargs)
            return _JA_OCR_ENGINE
        except Exception:
            _JA_OCR_FAILED = True
            return None


def run_local_ja_ocr(jpeg_bytes: bytes) -> Optional[List[str]]:
    """
    Runs ultra-fast local Japanese OCR on a cropped dialogue-box JPEG.
    Returns list of recognized lines sorted top-to-bottom, or None if RapidOCR is unavailable.
    """
    engine = _get_ja_ocr_engine()
    if engine is None or not jpeg_bytes:
        return None
    with _OCR_LOCK:
        res, _ = engine(jpeg_bytes)
    if not res:
        return []
    # Sort detected boxes top-to-bottom by y-center so speaker name is always before dialogue body
    items = []
    for box, txt, score in res:
        t = (txt or "").strip()
        if not t or float(score or 0.0) < 0.45:
            continue
        try:
            yc = sum(pt[1] for pt in box) / float(len(box))
        except Exception:
            yc = 0.0
        items.append((yc, t))
    items.sort(key=lambda x: x[0])
    return [t for _, t in items]
