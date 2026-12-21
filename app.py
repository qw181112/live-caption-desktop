# app.py - Live Caption Windows Desktop Control Panel (100% Free Tier Unlimited Live API + Local Glossaries)

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import subprocess
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, Signal, QObject, QSize, QTimer, QEvent
from PySide6.QtGui import QIcon, QPixmap, QPainter, QColor, QAction
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QComboBox,
    QCheckBox,
    QSlider,
    QProgressBar,
    QGroupBox,
    QListWidget,
    QListWidgetItem,
    QDialog,
    QTextEdit,
    QMessageBox,
    QSystemTrayIcon,
    QMenu,
    QTabWidget,
    QFileDialog,
    QScrollArea,
    QFrame,
)

from audio_capture import AudioCaptureEngine
from audio_output import AudioOutputPlayer
from audio_shared import terminate_shared_pyaudio
from live_client import GeminiLiveClient, UNLIMITED_LIVE_MODELS, PRESET_VOICES, discover_live_models, redact_api_key
from overlay_window import SubtitleOverlayWindow
from hotkeys import GlobalHotkeyManager
from vod_pipeline import (
    CACHE_DIR as VOD_CACHE_DIR,
    check_ollama_model_ready,
    check_vod_dependencies,
    export_to_srt,
    extract_video_id,
    load_cached_subtitles,
    run_vod_pretranslation,
)
from sync_bridge_server import LocalSyncBridgeServer, SYNC_BRIDGE_PORT, SyncBridgeState
from hsr_glossary_sync import sync_hsr_official_glossaries
from hsr_textmap_sync import get_hsr_textmap_index, sync_hsr_official_textmap
from screen_translator import (
    RegionSelectorOverlay,
    capture_region,
    compute_frame_diff,
    translate_screen_image_sync,
)


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR = get_base_dir()
CONFIG_PATH = BASE_DIR / "config.json"
GLOSSARY_DIR = BASE_DIR / "glossaries"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "app.log"


def _init_file_logger() -> logging.Logger:
    logger = logging.getLogger("live_caption_desktop")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            str(LOG_FILE),
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
    except Exception:
        pass
    logger.propagate = False
    return logger


_FILE_LOGGER = _init_file_logger()


def _write_file_log(level: str, message: str):
    """Writes API-key-redacted logs to logs/app.log for instant local debugging."""
    try:
        safe_msg = redact_api_key(message)
        lvl = (level or "INFO").upper()
        if lvl in ("ERROR", "ERR", "CRITICAL"):
            _FILE_LOGGER.error(safe_msg)
        elif lvl in ("WARN", "WARNING"):
            _FILE_LOGGER.warning(safe_msg)
        else:
            _FILE_LOGGER.info(safe_msg)
    except Exception:
        pass


def _install_global_excepthooks():
    orig_sys_hook = sys.excepthook

    def _sys_hook(exc_type, exc_val, exc_tb):
        tb_txt = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
        _write_file_log("ERROR", f"[Uncaught Exception]\n{tb_txt}")
        orig_sys_hook(exc_type, exc_val, exc_tb)

    sys.excepthook = _sys_hook
    if hasattr(threading, "excepthook"):
        orig_th_hook = threading.excepthook

        def _th_hook(args):
            tb_txt = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
            _write_file_log("ERROR", f"[Uncaught Thread Exception: {args.thread}]\n{tb_txt}")
            orig_th_hook(args)

        threading.excepthook = _th_hook


_install_global_excepthooks()


def create_app_icon() -> QIcon:
    ico_file = BASE_DIR / "app_icon.ico"
    if ico_file.exists():
        return QIcon(str(ico_file))
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#4f46e5"))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(2, 2, 60, 60, 14, 14)
    p.setBrush(QColor("#ffffff"))
    p.drawRoundedRect(12, 34, 40, 8, 4, 4)
    p.setBrush(QColor("#67e8f9"))
    p.drawRoundedRect(12, 46, 26, 8, 4, 4)
    p.end()
    return QIcon(pix)


class WorkerSignals(QObject):
    caption_received = Signal(str, str)
    interim_received = Signal(str)
    status_changed = Signal(str, str, str)
    vu_updated = Signal(int, str)
    audio_error = Signal(str)
    log_emitted = Signal(str, str)
    models_discovered = Signal(list, str)
    speak_caption_received = Signal(str, str)
    speak_status_changed = Signal(str, str, str)
    speak_vu_updated = Signal(int, str)


class VodSignals(QObject):
    progress = Signal(int, str)
    log = Signal(str)
    partial_update = Signal(dict)
    finished = Signal(dict)
    error = Signal(str)
    sync_tick = Signal(dict)
    browser_trigger = Signal(str)


class ScreenSignals(QObject):
    translated = Signal(list)
    log = Signal(str)
    error = Signal(str)
    busy_changed = Signal(bool)


class HsrSyncSignals(QObject):
    done = Signal(dict)
    error = Signal(str)


class _NoWheelGuard(QObject):
    """Prevents accidental mouse-wheel changes on QComboBox / QSlider across the entire app."""

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Wheel and isinstance(obj, (QComboBox, QSlider)):
            parent = obj.parent()
            while parent is not None:
                if isinstance(parent, QScrollArea):
                    QApplication.sendEvent(parent.viewport(), event)
                    return True
                parent = parent.parent()
            event.ignore()
            return True
        return super().eventFilter(obj, event)


class GlossaryEditorDialog(QDialog):
    """Pure local glossary manager: dropdown target + safe append mode by default (0 API calls)."""

    NEW_ITEM_SENTINEL = "__NEW__"

    def __init__(self, parent=None, glossary_files=None, preselect=""):
        super().__init__(parent)
        self.setWindowTitle("管理本機詞庫（安全疊加 · 0 API 消耗）")
        self.resize(500, 420)
        self.setStyleSheet(parent.styleSheet() if parent else "")
        self.glossary_files = glossary_files or {}

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        # Target glossary dropdown
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("目標詞庫："))
        self.target_combo = QComboBox()
        for fname, terms in self.glossary_files.items():
            self.target_combo.addItem(f"{fname.replace('.json', '')}（現有 {len(terms)} 詞）", fname)
        self.target_combo.addItem("➕ 建立全新詞庫...", self.NEW_ITEM_SENTINEL)
        self.target_combo.currentIndexChanged.connect(self._on_target_or_mode_changed)
        row1.addWidget(self.target_combo, 1)
        layout.addLayout(row1)

        # New filename input (only visible when creating a new glossary)
        self.new_name_row = QWidget()
        nr_h = QHBoxLayout(self.new_name_row)
        nr_h.setContentsMargins(0, 0, 0, 0)
        nr_h.addWidget(QLabel("新詞庫名："))
        self.new_name_input = QLineEdit()
        self.new_name_input.setPlaceholderText("例如：鳴潮、英文財經、自訂補充")
        nr_h.addWidget(self.new_name_input, 1)
        self.new_name_row.hide()
        layout.addWidget(self.new_name_row)

        # Safe Append vs Full Edit mode selector
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("操作方式："))
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("➕ 安全追加（保留原本詞庫，只疊加下面新貼的詞）", "append")
        self.mode_combo.addItem("✏️ 檢視／完整編輯（載入全部舊詞，可修改或刪除）", "replace")
        self.mode_combo.currentIndexChanged.connect(self._on_target_or_mode_changed)
        row2.addWidget(self.mode_combo, 1)
        layout.addLayout(row2)

        self.hint_lbl = QLabel("請「一行輸入一組對照詞」（句中含逗號也不會被切斷）：")
        self.hint_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
        layout.addWidget(self.hint_lbl)

        self.text_edit = QTextEdit()
        self.text_edit.setPlaceholderText("例如：\n群星→群星\nこの旅が、いつか群星に辿り着かんことを→願此行，終抵群星")
        layout.addWidget(self.text_edit, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("取消")
        self.save_btn = QPushButton("➕ 安全追加並儲存")
        self.save_btn.setObjectName("PrimaryBtn")
        cancel_btn.clicked.connect(self.reject)
        self.save_btn.clicked.connect(self.accept)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.save_btn)
        layout.addLayout(btns)

        if preselect:
            idx = self.target_combo.findData(preselect)
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)
        self._on_target_or_mode_changed()

    def _on_target_or_mode_changed(self):
        target = self.target_combo.currentData()
        is_new = target == self.NEW_ITEM_SENTINEL
        self.new_name_row.setVisible(is_new)
        self.mode_combo.setEnabled(not is_new)

        if is_new:
            self.save_btn.setText("建立並儲存新詞庫")
            self.hint_lbl.setText("請「一行輸入一組對照詞」來建立新詞庫：")
            self.text_edit.clear()
        elif self.mode_combo.currentData() == "append":
            self.save_btn.setText("➕ 安全追加並儲存（不覆蓋舊詞）")
            count = len(self.glossary_files.get(target, []))
            self.hint_lbl.setText(f"將保留原本 {count} 詞，只把下方新貼的詞疊加進去（一行一組）：")
            self.text_edit.clear()
        else:
            self.save_btn.setText("💾 覆寫儲存完整編輯")
            self.hint_lbl.setText("已載入全部詞彙（一行一組），修改完按儲存即可：")
            self.text_edit.setPlainText("\n".join(self.glossary_files.get(target, [])))

    def get_result(self):
        target = self.target_combo.currentData()
        is_new = target == self.NEW_ITEM_SENTINEL
        name = self.new_name_input.text().strip() if is_new else target.replace(".json", "")
        mode = "replace" if is_new else self.mode_combo.currentData()

        raw_lines = self.text_edit.toPlainText().splitlines()
        parsed = []
        for line in raw_lines:
            s = line.strip()
            if len(s) >= 2:
                parsed.append(s)

        if mode == "append":
            base = list(self.glossary_files.get(target, []))
            combined = base + parsed
        else:
            combined = parsed

        seen = set()
        unique = []
        for t in combined:
            k = t.lower()
            if k not in seen:
                seen.add(k)
                unique.append(t)
        return name, unique



class DiagnosticsLogWindow(QDialog):
    """Read-only model status & runtime diagnostic log window (API Keys auto-redacted)."""

    MAX_LOG_LINES = 500

    def __init__(self, parent=None, on_discover=None):
        super().__init__(parent)
        self.setWindowTitle("模型狀態與運行日誌（唯讀診斷）")
        self.resize(620, 440)
        self.setStyleSheet(parent.styleSheet() if parent else "")
        self.on_discover = on_discover
        self._lines = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        top = QHBoxLayout()
        hdr = QLabel("📊 目前模型與運行日誌（唯讀診斷）")
        hdr.setStyleSheet("font-size: 15px; font-weight: 700; color: #67e8f9;")
        self.refresh_btn = QPushButton("🔄 探索最新模型")
        self.refresh_btn.clicked.connect(lambda: self.on_discover(manual=True) if self.on_discover else None)
        top.addWidget(hdr)
        top.addStretch(1)
        top.addWidget(self.refresh_btn)
        layout.addLayout(top)

        self.info_model = QLabel("🌐 當前使用模型：待命中")
        self.info_chain = QLabel("⚡ 備援探索順序：--")
        self.info_chain.setWordWrap(True)
        self.info_stats = QLabel("📚 本機詞庫統計：--")
        for lbl in (self.info_model, self.info_chain, self.info_stats):
            lbl.setStyleSheet("color: #cbd5e1; font-size: 12px;")
            layout.addWidget(lbl)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("📜 運行日誌（已自動隱藏 API Key，最多保留 500 行）"))
        bar.addStretch(1)
        copy_btn = QPushButton("複製日誌")
        copy_btn.clicked.connect(self._copy_logs)
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._clear_logs)
        bar.addWidget(copy_btn)
        bar.addWidget(clear_btn)
        layout.addLayout(bar)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setStyleSheet(
            "background-color: #020617; color: #e2e8f0; border: 1px solid #334155; "
            "border-radius: 8px; font-family: Consolas, 'Cascadia Mono', monospace; font-size: 12px; padding: 8px;"
        )
        layout.addWidget(self.log_view, 1)

    def append_log(self, level: str, message: str):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        safe_msg = redact_api_key(message)
        line = f"[{ts}] [{level}] {safe_msg}"
        self._lines.append(line)
        if len(self._lines) > self.MAX_LOG_LINES:
            self._lines = self._lines[-self.MAX_LOG_LINES:]
        self.log_view.setPlainText("\n".join(self._lines))
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def update_summary(self, active_model: str, status_text: str, chain: list, term_count: int, discovered_count: int):
        self.info_model.setText(f"🌐 當前 Live 模型：{active_model}（狀態：{status_text}）")
        preview_chain = " → ".join(chain[:4]) + (" → ..." if len(chain) > 4 else "")
        self.info_chain.setText(f"⚡ 備援與探索順序：{preview_chain}")
        disc_txt = f"已探索 {discovered_count} 個官方 Live 模型" if discovered_count > 0 else "使用內建清單（可按上方探索更新）"
        self.info_stats.setText(f"📚 本機詞庫：已勾選 {term_count} 詞 ｜ {disc_txt}")

    def _copy_logs(self):
        QApplication.clipboard().setText("\n".join(self._lines))

    def _clear_logs(self):
        self._lines.clear()
        self.log_view.clear()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Live Caption 桌面版 v2.8.6（雙軌零延遲字幕 + 8GB VRAM Gemma2 9B）")
        self.setWindowIcon(create_app_icon())
        self.resize(560, 680)
        self.setMinimumSize(520, 520)

        # Install global wheel guard so mouse scrolling NEVER accidentally changes QComboBox/QSlider values
        self._wheel_guard = _NoWheelGuard(self)
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.installEventFilter(self._wheel_guard)

        self.config = self._load_config()
        self.is_running = False
        self.loopback_devices = []
        self.mic_devices = []
        self.glossary_files = {}  # name -> list[str]

        self.signals = WorkerSignals()
        self.signals.caption_received.connect(self._on_caption)
        self.signals.interim_received.connect(self._on_interim)
        self.signals.status_changed.connect(self._on_status)
        self.signals.vu_updated.connect(self._on_vu)
        self.signals.audio_error.connect(self._on_audio_error)
        self.signals.log_emitted.connect(self._on_log)
        self.signals.models_discovered.connect(self._on_models_discovered)
        self._discovered_count = 0

        self.output_devices = []
        self.is_speak_running = False
        self.speak_mic_muted = False

        self.signals.speak_caption_received.connect(self._on_speak_caption)
        self.signals.speak_status_changed.connect(self._on_speak_status)
        self.signals.speak_vu_updated.connect(self._on_speak_vu)

        self.listen_player = AudioOutputPlayer(sample_rate=24000)
        self.speak_player = AudioOutputPlayer(sample_rate=24000)

        self.audio_engine = AudioCaptureEngine(
            on_pcm_chunk=self._on_pcm_chunk,
            on_vu_update=lambda p, d: self.signals.vu_updated.emit(p, d),
            on_error=lambda m: self.signals.audio_error.emit(m),
            on_log=lambda lv, msg: self.signals.log_emitted.emit(lv, msg),
        )
        self.live_client = GeminiLiveClient(
            on_caption=lambda t, s: self.signals.caption_received.emit(t, s),
            on_status=lambda st, txt, m: self.signals.status_changed.emit(st, txt, m),
            on_interim=lambda txt: self.signals.interim_received.emit(txt),
            on_log=lambda lv, msg: self.signals.log_emitted.emit(lv, msg),
            on_audio=self._on_listen_audio,
        )
        self.speak_audio_engine = AudioCaptureEngine(
            on_pcm_chunk=self._on_speak_pcm_chunk,
            on_vu_update=lambda p, d: self.signals.speak_vu_updated.emit(p, d),
            on_error=lambda m: self.signals.log_emitted.emit("ERROR", f"發言麥克風錯誤：{m}"),
        )
        self.speak_client = GeminiLiveClient(
            on_caption=lambda t, s: self.signals.speak_caption_received.emit(t, s),
            on_status=lambda st, txt, m: self.signals.speak_status_changed.emit(st, txt, m),
            on_log=lambda lv, msg: self.signals.log_emitted.emit(lv, f"[發言口譯] {msg}"),
            on_audio=self._on_speak_audio,
        )
        self.overlay = SubtitleOverlayWindow()

        self._restoring_ui = True
        self._build_ui()
        self._apply_dark_theme()
        self._refresh_devices()
        self._scan_glossaries()
        self._restore_ui_from_config()
        self._restoring_ui = False
        self.diag_win = DiagnosticsLogWindow(self, on_discover=self.start_model_discovery)
        self._setup_tray()
        self.vod_signals = VodSignals()
        self.vod_signals.progress.connect(self._on_vod_progress)
        self.vod_signals.log.connect(self._on_vod_log)
        self.vod_signals.partial_update.connect(self._on_vod_partial_update)
        self.vod_signals.finished.connect(self._on_vod_finished)
        self.vod_signals.error.connect(self._on_vod_error)
        self.vod_signals.sync_tick.connect(self._on_browser_sync_tick)
        self.vod_signals.browser_trigger.connect(self._on_browser_trigger_pretranslate)
        self.hsr_sync_signals = HsrSyncSignals()
        self.hsr_sync_signals.done.connect(self._on_hsr_sync_done)
        self.hsr_sync_signals.error.connect(self._on_hsr_sync_error)
        self._hsr_sync_running = False
        self._vod_cancel_event = threading.Event()
        self._vod_worker_thread = None
        self._vod_last_result = None
        self._vod_last_overlay_idx = -1
        self._vod_last_overlay_text = ""

        self.sync_state = SyncBridgeState()
        self.sync_state.display_mode = self.vod_disp_combo.currentData() or "both"
        self.sync_state.bilingual = self.vod_bilingual_chk.isChecked()
        self.sync_state.game_ocr_enabled = self.vod_game_ocr_chk.isChecked()
        self.sync_state.on_sync_cb = lambda payload: self.vod_signals.sync_tick.emit(payload)
        self.sync_state.on_trigger_pretranslate_cb = lambda url: self.vod_signals.browser_trigger.emit(url)
        self.sync_state.get_ocr_context_cb = self._get_vod_ocr_context
        self.sync_state.on_ocr_log_cb = lambda m: self.vod_signals.log.emit(m)
        self.sync_bridge = LocalSyncBridgeServer(self.sync_state, port=SYNC_BRIDGE_PORT)
        bridge_ok = self.sync_bridge.start()
        self._update_vod_dep_banner()
        if bridge_ok:
            self._on_vod_log(f"本機瀏覽器同步橋接已啟動（http://127.0.0.1:{SYNC_BRIDGE_PORT}）")
        else:
            self._on_vod_log(f"⚠️ 本機同步埠 {SYNC_BRIDGE_PORT} 啟動失敗（可能已被另一個視窗佔用）")
        self.scr_signals = ScreenSignals()
        self.scr_signals.translated.connect(self._on_scr_translated)
        self.scr_signals.log.connect(self._on_scr_log)
        self.scr_signals.error.connect(self._on_scr_error)
        self.scr_signals.busy_changed.connect(self._on_scr_busy_changed)
        self._scr_region = self.config.get("scr_region")
        self._scr_monitoring = False
        self._scr_busy = False
        self._scr_prev_thumb = None
        self._scr_recent_lines = []
        self._scr_selector = None
        self._scr_timer = QTimer(self)
        self._scr_timer.timeout.connect(self._on_scr_poll_tick)
        if self._scr_region and len(self._scr_region) == 4:
            x, y, w, h = self._scr_region
            self.scr_region_lbl.setText(f"已鎖定：({x}, {y}) · {w}×{h} px")
            self.scr_region_lbl.setStyleSheet("color: #34d399; font-size: 11px; font-weight: 600;")
        self._on_log('INFO', 'Live Caption 桌面版 v2.8.6 啟動完成（雙軌零延遲字幕 + 8GB VRAM Gemma2 9B）')
        if self.api_key_input.text().strip():
            self.start_model_discovery(manual=False)

    def _load_config(self) -> dict:
        if CONFIG_PATH.exists():
            try:
                return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {
            "api_key": "",
            "source_type": "loopback",
            "vocal_enhance": False,
            "source_lang": "ja",
            "display_mode": "zh-only",
            "model_id": "gemini-4-live-translate",
            "overlay_mode": "chat",
            "snap_window": False,
            "font_size": 19,
            "movie_font_size": 28,
            "box_width": 400,
            "bg_opacity": 50,
            "chat_ttl_sec": 30,
            "seamless_handoff": True,
            "auto_fallback": True,
            "enabled_glossaries": ["直播常用黑話.json", "崩壞星穹鐵道.json"],
            "vod_enabled_glossaries": ["直播常用黑話.json", "崩壞星穹鐵道.json"],
            "listen_tts_enabled": False,
            "listen_tts_volume": 90,
            "speak_target_lang": "en-US",
            "speak_tts_volume": 100,
            "listen_voice": "",
            "speak_voice": "",
            "vod_source_lang": "auto",
            "vod_mode": "hybrid",
            "vod_whisper_model": "large-v3",
            "vod_display_mode": "both",
            "vod_bilingual": False,
            "vod_remove_bgm": True,
            "vod_game_ocr_enabled": True,
            "vod_translator_engine": "live_api",
            "vod_ollama_cooldown": True,
        }

    def _save_config(self):
        if getattr(self, "_restoring_ui", False):
            return
        self.config["api_key"] = self.api_key_input.text().strip()
        self.config["source_type"] = "loopback" if self.src_type_combo.currentIndex() == 0 else "mic"
        self.config["vocal_enhance"] = self.vocal_chk.isChecked()
        self.config["source_lang"] = self.lang_combo.currentData()
        self.config["display_mode"] = self.disp_combo.currentData()
        self.config["model_id"] = self.model_combo.currentData()
        self.config["overlay_mode"] = self.overlay_mode_combo.currentData()
        self.config["snap_window"] = self.snap_chk.isChecked()
        self.config["font_size"] = self.font_slider.value()
        self.config["box_width"] = self.width_slider.value()
        self.config["bg_opacity"] = self.opacity_slider.value()
        self.config["chat_ttl_sec"] = self.ttl_combo.currentData()
        self.config["seamless_handoff"] = self.handoff_chk.isChecked()
        self.config["auto_fallback"] = self.fallback_chk.isChecked()
        self.config["enabled_glossaries"] = self._get_checked_glossary_names()
        if hasattr(self, "vod_glossary_list"):
            self.config["vod_enabled_glossaries"] = self._get_checked_vod_glossary_names()
        if hasattr(self, "listen_tts_chk"):
            self.config["listen_tts_enabled"] = self.listen_tts_chk.isChecked()
            self.config["listen_tts_volume"] = self.listen_vol_slider.value()
            self.config["speak_target_lang"] = self.speak_target_combo.currentData()
            self.config["speak_tts_volume"] = self.speak_vol_slider.value()
            self.config["listen_voice"] = self.listen_voice_combo.currentData() or ""
            self.config["speak_voice"] = self.speak_voice_combo.currentData() or ""

        if hasattr(self, "vod_lang_combo"):
            self.config["vod_source_lang"] = self.vod_lang_combo.currentData()
            self.config["vod_mode"] = self.vod_mode_combo.currentData()
            self.config["vod_whisper_model"] = self.vod_whisper_combo.currentData()
            self.config["vod_display_mode"] = self.vod_disp_combo.currentData()
            self.config["vod_bilingual"] = self.vod_bilingual_chk.isChecked()
            self.config["vod_remove_bgm"] = self.vod_remove_bgm_chk.isChecked()
            self.config["vod_game_ocr_enabled"] = self.vod_game_ocr_chk.isChecked()
            if hasattr(self, "vod_trans_engine_combo"):
                self.config["vod_translator_engine"] = self.vod_trans_engine_combo.currentData()
            if hasattr(self, "vod_ollama_cool_chk"):
                self.config["vod_ollama_cooldown"] = self.vod_ollama_cool_chk.isChecked()

        if hasattr(self, "_scr_region"):
            self.config["scr_region"] = self._scr_region
        try:
            CONFIG_PATH.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_v = QVBoxLayout(central)
        main_v.setContentsMargins(14, 14, 14, 14)
        main_v.setSpacing(10)

        # ---- Top Status + Primary Run Button ----
        top_row = QHBoxLayout()
        title_lbl = QLabel("Live Caption 桌面即時翻譯")
        title_lbl.setStyleSheet("font-size: 16px; font-weight: 700; color: #ffffff;")
        self.status_badge = QLabel("● 未連線")
        self.status_badge.setStyleSheet(
            "padding: 3px 10px; border-radius: 10px; background: #1e293b; color: #cbd5e1; font-size: 12px;"
        )
        top_row.addWidget(title_lbl)
        top_row.addStretch(1)
        self.log_btn = QPushButton('📊 狀態與日誌')
        self.log_btn.clicked.connect(self._open_diagnostics)
        top_row.addWidget(self.log_btn)
        top_row.addWidget(self.status_badge)
        main_v.addLayout(top_row)

        action_row = QHBoxLayout()
        self.run_btn = QPushButton("開始即時翻譯")
        self.run_btn.setObjectName("StartBtn")
        self.run_btn.setMinimumHeight(40)
        self.run_btn.clicked.connect(self.toggle_translation)

        self.hide_btn = QPushButton("👁️ 隱藏/顯示 (Alt+H)")
        self.hide_btn.setMinimumHeight(40)
        self.hide_btn.clicked.connect(self.toggle_overlay_visibility)

        self.lock_btn = QPushButton("穿透鎖定 (Alt+L)")
        self.lock_btn.setMinimumHeight(40)
        self.lock_btn.clicked.connect(self.toggle_click_through)

        action_row.addWidget(self.run_btn, 2)
        action_row.addWidget(self.hide_btn, 1)
        action_row.addWidget(self.lock_btn, 1)
        main_v.addLayout(action_row)

        # VU Meter
        vu_row = QHBoxLayout()
        vu_row.addWidget(QLabel("收音音量："))
        self.vu_bar = QProgressBar()
        self.vu_bar.setRange(0, 100)
        self.vu_bar.setValue(0)
        self.vu_bar.setTextVisible(False)
        self.vu_bar.setFixedHeight(10)
        self.vu_lbl = QLabel("--")
        self.vu_lbl.setFixedWidth(42)
        self.vu_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        vu_row.addWidget(self.vu_bar, 1)
        vu_row.addWidget(self.vu_lbl)
        main_v.addLayout(vu_row)

        self.tabs = QTabWidget()
        main_v.addWidget(self.tabs, 1)

        tab1 = QWidget()
        tab1_v = QVBoxLayout(tab1)
        tab1_v.setContentsMargins(6, 8, 6, 6)
        tab1_v.setSpacing(8)
        self.tabs.addTab(tab1, "字幕與收音")

        # ---- Group 1: API Key & Audio Source ----
        g_conn = QGroupBox("🔑 API Key（遮罩保密）與收音來源")
        grid1 = QGridLayout(g_conn)
        grid1.setSpacing(6)

        self.api_key_input = QLineEdit()
        self.api_key_input.setEchoMode(QLineEdit.Password)
        self.api_key_input.setPlaceholderText("貼上 Google AI Studio API Key（僅存本機 config.json）")
        self.api_key_input.textChanged.connect(self._save_config)

        vis_btn = QPushButton("顯示")
        vis_btn.setFixedWidth(52)
        vis_btn.clicked.connect(self._toggle_key_vis)
        self._vis_btn = vis_btn

        grid1.addWidget(QLabel("API Key："), 0, 0)
        grid1.addWidget(self.api_key_input, 0, 1)
        grid1.addWidget(vis_btn, 0, 2)

        self.src_type_combo = QComboBox()
        self.src_type_combo.addItems(["🔊 電腦系統聲音（遊戲／電影／直播全抓）", "🎙️ 麥克風收音"])
        self.src_type_combo.currentIndexChanged.connect(self._on_source_type_changed)

        self.device_combo = QComboBox()
        ref_dev_btn = QPushButton("重掃")
        ref_dev_btn.setFixedWidth(52)
        ref_dev_btn.clicked.connect(self._refresh_devices)

        grid1.addWidget(QLabel("收音模式："), 1, 0)
        grid1.addWidget(self.src_type_combo, 1, 1, 1, 2)
        grid1.addWidget(QLabel("音訊裝置："), 2, 0)
        grid1.addWidget(self.device_combo, 2, 1)
        grid1.addWidget(ref_dev_btn, 2, 2)

        self.vocal_chk = QCheckBox("開啟本地人聲強化＋音量平衡（濾掉低頻爆炸與背景雜音）")
        self.vocal_chk.setChecked(False)
        self.vocal_chk.stateChanged.connect(self._save_config)
        grid1.addWidget(self.vocal_chk, 3, 0, 1, 3)

        tab1_v.addWidget(g_conn)

        # ---- Group 2: Language & Unlimited Live Models ----
        g_model = QGroupBox("🌐 翻譯設定（100% 鎖定 Free Tier 無限量 Live 模型）")
        grid2 = QGridLayout(g_model)
        grid2.setSpacing(6)

        self.lang_combo = QComboBox()
        for code, lbl in [
            ("ja", "🇯🇵 專屬日文（直播／遊戲優化）"),
            ("en", "🇺🇸 專屬英文（演講／電影優化）"),
            ("auto", "🌐 自動偵測 (Auto)"),
            ("ko", "🇰🇷 韓文"),
            ("fr", "🇫🇷 法文"),
            ("de", "🇩🇪 德文"),
            ("es", "🇪🇸 西班牙文"),
        ]:
            self.lang_combo.addItem(lbl, code)
        self.lang_combo.currentIndexChanged.connect(self._on_live_setting_changed)

        self.disp_combo = QComboBox()
        self.disp_combo.addItem("純繁中字幕", "zh-only")
        self.disp_combo.addItem("雙語對照（原文＋繁中）", "bilingual")
        self.disp_combo.currentIndexChanged.connect(self._on_overlay_setting_changed)

        self.model_combo = QComboBox()
        for mid, label in UNLIMITED_LIVE_MODELS:
            self.model_combo.addItem(label, mid)
        self.model_combo.currentIndexChanged.connect(self._on_live_setting_changed)

        self.handoff_chk = QCheckBox("每 8.5 分鐘雙線無縫接力不斷線")
        self.handoff_chk.setChecked(True)
        self.handoff_chk.stateChanged.connect(self._save_config)

        self.fallback_chk = QCheckBox("異常自動切換備援 Live 模型")
        self.fallback_chk.setChecked(True)
        self.fallback_chk.stateChanged.connect(self._save_config)

        grid2.addWidget(QLabel("來源語言："), 0, 0)
        grid2.addWidget(self.lang_combo, 0, 1)
        grid2.addWidget(QLabel("字幕語言："), 0, 2)
        grid2.addWidget(self.disp_combo, 0, 3)
        grid2.addWidget(QLabel("Live 模型："), 1, 0)
        self.discover_btn = QPushButton('🔄 探索')
        self.discover_btn.setToolTip('向官方免費查詢最新支援 Live API 的模型清單')
        self.discover_btn.clicked.connect(lambda: self.start_model_discovery(manual=True))
        grid2.addWidget(self.model_combo, 1, 1, 1, 2)
        grid2.addWidget(self.discover_btn, 1, 3)
        grid2.addWidget(self.handoff_chk, 2, 0, 1, 2)
        grid2.addWidget(self.fallback_chk, 2, 2, 1, 2)

        tab1_v.addWidget(g_model)

        # ---- Group 3: Modular Local Glossaries (0 API calls) ----
        g_glos = QGroupBox("本機模組化詞庫包（勾選即套用 · 0 次額外 API 呼叫）")
        glos_v = QVBoxLayout(g_glos)
        glos_v.setSpacing(6)

        glos_top = QHBoxLayout()
        self.term_count_lbl = QLabel("已勾選 0 詞")
        self.term_count_lbl.setStyleSheet("color: #67e8f9; font-weight: 700;")
        add_glos_btn = QPushButton("新增／編輯詞庫")
        add_glos_btn.clicked.connect(self._open_glossary_editor)
        open_dir_btn = QPushButton("📂 開啟資料夾")
        open_dir_btn.clicked.connect(self._open_glossary_folder)
        rescan_btn = QPushButton("重新掃描")
        rescan_btn.clicked.connect(self._scan_glossaries)

        glos_top.addWidget(self.term_count_lbl)
        glos_top.addStretch(1)
        glos_top.addWidget(add_glos_btn)
        glos_top.addWidget(open_dir_btn)
        glos_top.addWidget(rescan_btn)
        glos_v.addLayout(glos_top)

        self.glossary_list = QListWidget()
        self.glossary_list.setMaximumHeight(95)
        self.glossary_list.itemChanged.connect(self._on_glossary_check_changed)
        glos_v.addWidget(self.glossary_list)

        tab1_v.addWidget(g_glos)

        # ---- Group 4: Overlay Appearance & Hotkeys ----
        g_ui = QGroupBox("🎨 懸浮字幕版型（熱鍵：Alt+S 切模式 / Alt+H 隱藏 / Alt+L 穿透）")
        grid4 = QGridLayout(g_ui)
        grid4.setSpacing(6)

        self.overlay_mode_combo = QComboBox()
        self.overlay_mode_combo.addItem("💬 滾動翻譯聊天室（直播／演講推薦）", "chat")
        self.overlay_mode_combo.addItem("🎬 電影底部透明字幕（追劇／看片推薦）", "movie")
        self.overlay_mode_combo.currentIndexChanged.connect(self._on_overlay_mode_changed)

        self.ttl_combo = QComboBox()
        self.ttl_combo.addItem("停留 15 秒", 15)
        self.ttl_combo.addItem("停留 30 秒", 30)
        self.ttl_combo.addItem("停留 60 秒", 60)
        self.ttl_combo.setCurrentIndex(1)
        self.ttl_combo.currentIndexChanged.connect(self._on_overlay_setting_changed)

        self.snap_chk = QCheckBox("聊天室改用一般視窗框（支援 Windows 畫面分割排版）")
        self.snap_chk.stateChanged.connect(self._on_overlay_mode_changed)

        self.font_slider = QSlider(Qt.Horizontal)
        self.font_slider.setRange(14, 34)
        self.font_slider.setValue(19)
        self.font_val_lbl = QLabel("19px")
        self.font_slider.valueChanged.connect(self._on_overlay_setting_changed)

        self.width_slider = QSlider(Qt.Horizontal)
        self.width_slider.setRange(260, 680)
        self.width_slider.setValue(400)
        self.width_val_lbl = QLabel("400px")
        self.width_slider.valueChanged.connect(self._on_overlay_setting_changed)

        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setRange(0, 85)
        self.opacity_slider.setValue(50)
        self.opacity_val_lbl = QLabel("50%")
        self.opacity_slider.valueChanged.connect(self._on_overlay_setting_changed)

        reset_pos_btn = QPushButton("重設字幕位置")
        reset_pos_btn.clicked.connect(self.overlay.reset_position)
        clear_btn = QPushButton("清空字幕")
        clear_btn.clicked.connect(self.overlay.clear_captions)

        grid4.addWidget(QLabel("顯示版型："), 0, 0)
        grid4.addWidget(self.overlay_mode_combo, 0, 1, 1, 2)
        grid4.addWidget(self.ttl_combo, 0, 3)

        grid4.addWidget(self.snap_chk, 1, 0, 1, 4)

        grid4.addWidget(QLabel("字體大小："), 2, 0)
        grid4.addWidget(self.font_slider, 2, 1, 1, 2)
        grid4.addWidget(self.font_val_lbl, 2, 3)

        grid4.addWidget(QLabel("聊天室寬度："), 3, 0)
        grid4.addWidget(self.width_slider, 3, 1, 1, 2)
        grid4.addWidget(self.width_val_lbl, 3, 3)

        grid4.addWidget(QLabel("底色透明度："), 4, 0)
        grid4.addWidget(self.opacity_slider, 4, 1, 1, 2)
        grid4.addWidget(self.opacity_val_lbl, 4, 3)

        btn_row = QHBoxLayout()
        btn_row.addWidget(reset_pos_btn)
        btn_row.addWidget(clear_btn)
        grid4.addLayout(btn_row, 5, 0, 1, 4)

        tab1_v.addWidget(g_ui)

        # ---- Tab 2: 雙向會議翻譯官 (單向耳機朗讀 + 雙向對講口譯) ----
        tab2 = QWidget()
        tab2_v = QVBoxLayout(tab2)
        tab2_v.setContentsMargins(8, 10, 8, 8)
        tab2_v.setSpacing(10)
        self.tabs.addTab(tab2, "雙向會議翻譯官")

        # Section A: Listen (Foreign -> Chinese Speech to Headphones)
        g_listen = QGroupBox("🎧 通道 A：聽對方（外語 → 繁體中文語音唸給你聽）")
        gl_grid = QGridLayout(g_listen)
        gl_grid.setSpacing(7)

        self.listen_tts_chk = QCheckBox("開啟語音朗讀中文翻譯（同步播報主翻譯通道，請務必戴耳機防回音）")
        self.listen_tts_chk.stateChanged.connect(self._on_listen_tts_toggled)

        self.listen_out_combo = QComboBox()
        self.listen_out_combo.currentIndexChanged.connect(self._on_listen_out_changed)
        ref_out_btn = QPushButton("重掃裝置")
        ref_out_btn.clicked.connect(self._refresh_devices)

        self.listen_vol_slider = QSlider(Qt.Horizontal)
        self.listen_vol_slider.setRange(10, 150)
        self.listen_vol_slider.setValue(90)
        self.listen_vol_lbl = QLabel("90%")
        self.listen_vol_slider.valueChanged.connect(self._on_listen_vol_changed)

        gl_grid.addWidget(self.listen_tts_chk, 0, 0, 1, 3)
        gl_grid.addWidget(QLabel("播放耳機："), 1, 0)
        gl_grid.addWidget(self.listen_out_combo, 1, 1)
        gl_grid.addWidget(ref_out_btn, 1, 2)
        self.listen_voice_combo = QComboBox()
        for v_id, v_lbl in PRESET_VOICES:
            self.listen_voice_combo.addItem(v_lbl, v_id)
        self.listen_voice_combo.currentIndexChanged.connect(self._on_live_setting_changed)

        gl_grid.addWidget(QLabel("播報聲線："), 2, 0)
        gl_grid.addWidget(self.listen_voice_combo, 2, 1, 1, 2)
        gl_grid.addWidget(QLabel("播報音量："), 3, 0)
        gl_grid.addWidget(self.listen_vol_slider, 3, 1)
        gl_grid.addWidget(self.listen_vol_lbl, 3, 2)
        tab2_v.addWidget(g_listen)

        # Section B: Speak (Your Chinese Mic -> Foreign Speech to VB-Cable / Meeting App)
        g_speak = QGroupBox("🎙️ 通道 B：你發言（你講中文 → 即時口譯外語送給會議對方）")
        gs_grid = QGridLayout(g_speak)
        gs_grid.setSpacing(7)

        speak_ctrl = QHBoxLayout()
        self.speak_run_btn = QPushButton("▶ 啟動發言口譯")
        self.speak_run_btn.setObjectName("PrimaryBtn")
        self.speak_run_btn.setMinimumHeight(34)
        self.speak_run_btn.clicked.connect(self.toggle_speak_interpreter)

        self.speak_mute_btn = QPushButton("🎙️ 麥克風開啟中 (Alt+M 閉麥)")
        self.speak_mute_btn.setMinimumHeight(34)
        self.speak_mute_btn.clicked.connect(self.toggle_speak_mic_mute)

        self.speak_status_lbl = QLabel("● 待命中")
        self.speak_status_lbl.setStyleSheet("color: #94a3b8; font-weight: 600;")

        speak_ctrl.addWidget(self.speak_run_btn, 1)
        speak_ctrl.addWidget(self.speak_mute_btn, 1)
        speak_ctrl.addWidget(self.speak_status_lbl)
        gs_grid.addLayout(speak_ctrl, 0, 0, 1, 3)

        self.speak_target_combo = QComboBox()
        self.speak_target_combo.addItem("🇺🇸 英文 (English)", "en-US")
        self.speak_target_combo.addItem("🇯🇵 日文 (日本語)", "ja-JP")
        self.speak_target_combo.addItem("🇰🇷 韓文 (한국어)", "ko-KR")
        self.speak_target_combo.currentIndexChanged.connect(self._on_speak_setting_changed)

        self.speak_mic_combo = QComboBox()
        self.speak_out_combo = QComboBox()

        self.speak_vol_slider = QSlider(Qt.Horizontal)
        self.speak_vol_slider.setRange(10, 150)
        self.speak_vol_slider.setValue(100)
        self.speak_vol_lbl = QLabel("100%")
        self.speak_vol_slider.valueChanged.connect(self._on_speak_vol_changed)

        self.speak_vu_bar = QProgressBar()
        self.speak_vu_bar.setRange(0, 100)
        self.speak_vu_bar.setTextVisible(False)
        self.speak_vu_bar.setFixedHeight(8)
        self.speak_vu_lbl = QLabel("--")
        self.speak_vu_lbl.setFixedWidth(38)

        self.speak_voice_combo = QComboBox()
        for v_id, v_lbl in PRESET_VOICES:
            self.speak_voice_combo.addItem(v_lbl, v_id)
        self.speak_voice_combo.currentIndexChanged.connect(self._on_speak_setting_changed)

        gs_grid.addWidget(QLabel("翻給對方："), 1, 0)
        gs_grid.addWidget(self.speak_target_combo, 1, 1)
        gs_grid.addWidget(self.speak_voice_combo, 1, 2)
        gs_grid.addWidget(QLabel("你的麥克風："), 2, 0)
        gs_grid.addWidget(self.speak_mic_combo, 2, 1, 1, 2)
        gs_grid.addWidget(QLabel("語音輸出至："), 3, 0)
        gs_grid.addWidget(self.speak_out_combo, 3, 1, 1, 2)
        gs_grid.addWidget(QLabel("輸出音量："), 4, 0)
        gs_grid.addWidget(self.speak_vol_slider, 4, 1)
        gs_grid.addWidget(self.speak_vol_lbl, 4, 2)
        gs_grid.addWidget(QLabel("麥克風音量："), 5, 0)
        gs_grid.addWidget(self.speak_vu_bar, 5, 1)
        gs_grid.addWidget(self.speak_vu_lbl, 5, 2)

        tip_lbl = QLabel("💡 會議設定：輸出選「CABLE Input (VB-Audio)」，在 Zoom / Meet / Discord 將麥克風設為「CABLE Output」；未裝 VB-Cable 也可先選喇叭自己試聽！")
        tip_lbl.setWordWrap(True)
        tip_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
        gs_grid.addWidget(tip_lbl, 6, 0, 1, 3)

        self.speak_preview = QTextEdit()
        self.speak_preview.setReadOnly(True)
        self.speak_preview.setMaximumHeight(110)
        self.speak_preview.setPlaceholderText("你講中文後，AI 幫你翻成外語講出去的內容會即時顯示在這裡...")
        gs_grid.addWidget(self.speak_preview, 7, 0, 1, 3)

        tab2_v.addWidget(g_speak)
        tab2_v.addStretch(1)

        # ---- Tab 3: 影片預翻（YT / B站 0延遲同步字幕） ----
        tab3_scroll = QScrollArea()
        tab3_scroll.setObjectName("VodScrollArea")
        tab3_scroll.setWidgetResizable(True)
        tab3_scroll.setFrameShape(QFrame.NoFrame)
        tab3_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        tab3 = QWidget()
        tab3.setObjectName("VodScrollContent")
        tab3_v = QVBoxLayout(tab3)
        tab3_v.setContentsMargins(12, 8, 12, 8)
        tab3_v.setSpacing(8)
        tab3_scroll.setWidget(tab3)
        self.tabs.insertTab(0, tab3_scroll, "影片預翻（YT / B站）")
        self.tabs.setCurrentIndex(0)

        # ---- Quick Scene Presets ----
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        preset_lbl = QLabel("場景：")
        preset_lbl.setStyleSheet("color: #94a3b8; font-size: 12px; font-weight: 600;")
        preset_hsr_btn = QPushButton("🌟 崩鐵日文 Vtuber")
        preset_hsr_btn.setToolTip("一鍵帶入最佳崩鐵設定：日文、智慧雙軌、large-v3、本機 Ollama（若已安裝）、去 BGM、雙軌遊戲台詞、自動勾選崩鐵與直播黑話詞庫")
        preset_hsr_btn.clicked.connect(lambda: self._apply_vod_preset("hsr_ja"))
        preset_en_btn = QPushButton("🎙️ 英文／一般影片")
        preset_en_btn.setToolTip("一鍵切換為一般英文／外語影片設定：自動語系、智慧雙軌、關閉遊戲畫面 OCR、勾選英文詞庫")
        preset_en_btn.clicked.connect(lambda: self._apply_vod_preset("en_general"))
        preset_row.addWidget(preset_lbl)
        preset_row.addWidget(preset_hsr_btn, 1)
        preset_row.addWidget(preset_en_btn, 1)
        tab3_v.addLayout(preset_row)

        self.vod_summary_lbl = QLabel("")
        self.vod_summary_lbl.setWordWrap(True)
        self.vod_summary_lbl.setStyleSheet(
            "background: #252a30; color: #cfe8f7; border: 1px solid #384452; "
            "border-radius: 5px; padding: 6px 9px; font-size: 11px;"
        )
        tab3_v.addWidget(self.vod_summary_lbl)

        # ---- Core URL & Quick Toggles ----
        url_row = QHBoxLayout()
        url_row.setSpacing(6)
        self.vod_url_input = QLineEdit()
        self.vod_url_input.setPlaceholderText("貼入 YouTube 或 B站影片網址，或點右側自動帶入...")
        grab_btn = QPushButton("帶入瀏覽器影片")
        grab_btn.clicked.connect(self._grab_browser_url)
        url_row.addWidget(QLabel("影片網址："))
        url_row.addWidget(self.vod_url_input, 1)
        url_row.addWidget(grab_btn)
        tab3_v.addLayout(url_row)

        self.vod_game_ocr_chk = QCheckBox("🎮 遊戲劇情雙軌翻譯（治變聲器／BGM，秒出官方繁中原句）")
        self.vod_game_ocr_chk.setToolTip("看影片時自動讀取畫面遊戲對話框，秒查官方繁中原句並顯示在暖金色上排；切走分頁自動休眠 0 消耗")
        self.vod_game_ocr_chk.stateChanged.connect(self._on_vod_game_ocr_toggled)

        self.vod_retranslate_only_chk = QCheckBox("⚡ 僅重翻文字（沿用快取原文，免重跑顯卡）")
        self.vod_retranslate_only_chk.setToolTip("直接沿用本機既有 Whisper 原文時間軸，以最新詞庫與選定引擎重新翻譯（0 秒跳過下載與顯卡轉錄）")

        tab3_v.addWidget(self.vod_game_ocr_chk)
        tab3_v.addWidget(self.vod_retranslate_only_chk)

        # Action bar & progress
        act_row = QHBoxLayout()
        self.vod_start_btn = QPushButton("開始預先翻譯")
        self.vod_start_btn.setObjectName("StartBtn")
        self.vod_start_btn.setFixedHeight(36)
        self.vod_start_btn.clicked.connect(self.start_vod_pretranslate)

        self.vod_cancel_btn = QPushButton("取消")
        self.vod_cancel_btn.setObjectName("StopBtn")
        self.vod_cancel_btn.setFixedHeight(36)
        self.vod_cancel_btn.setEnabled(False)
        self.vod_cancel_btn.clicked.connect(self.cancel_vod_pretranslate)

        self.vod_export_btn = QPushButton("匯出 .srt")
        self.vod_export_btn.setFixedHeight(36)
        self.vod_export_btn.setEnabled(False)
        self.vod_export_btn.clicked.connect(self._export_vod_srt)

        act_row.addWidget(self.vod_start_btn, 2)
        act_row.addWidget(self.vod_cancel_btn, 1)
        act_row.addWidget(self.vod_export_btn, 1)
        tab3_v.addLayout(act_row)

        self.vod_progress = QProgressBar()
        self.vod_progress.setRange(0, 100)
        self.vod_progress.setValue(0)
        self.vod_progress.setFixedHeight(12)
        tab3_v.addWidget(self.vod_progress)

        self.vod_status_lbl = QLabel("待命中 · 貼上 YT / B站網址或在瀏覽器點「🎬 預翻字幕」即可開始")
        self.vod_status_lbl.setStyleSheet("color: #38bdf8; font-weight: 600;")
        tab3_v.addWidget(self.vod_status_lbl)

        self.vod_sync_lbl = QLabel("🔌 Chrome 同步橋接：等待 YT / B站 分頁連線（請載入 chrome_sync_bridge 擴充功能）")
        self.vod_sync_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
        tab3_v.addWidget(self.vod_sync_lbl)

        # ---- Collapsible Advanced Settings & Glossaries (collapsed by default!) ----
        self.vod_adv_toggle_btn = QPushButton("▶ 展開進階設定與詞庫（語系 / Whisper / 引擎 / 詞庫 / 工具）")
        self.vod_adv_toggle_btn.setStyleSheet(
            "text-align: left; padding: 6px 10px; color: #cbd5e1; "
            "background: #272727; border: 1px solid #3a3a3a; border-radius: 5px; font-weight: 600;"
        )
        self.vod_adv_toggle_btn.clicked.connect(self._toggle_vod_advanced)
        tab3_v.addWidget(self.vod_adv_toggle_btn)

        self.vod_adv_container = QWidget()
        adv_v = QVBoxLayout(self.vod_adv_container)
        adv_v.setContentsMargins(0, 2, 0, 2)
        adv_v.setSpacing(8)

        self.vod_dep_banner = QLabel("")
        self.vod_dep_banner.setWordWrap(True)
        self.vod_dep_banner.setStyleSheet(
            "background: #252a30; color: #cfe8f7; border: 1px solid #384452; "
            "border-radius: 5px; padding: 6px 9px; font-size: 11px;"
        )
        adv_v.addWidget(self.vod_dep_banner)

        g_vod_src = QGroupBox("進階引擎設定（滑鼠滾輪已鎖定，需點擊展開修改）")
        vg = QGridLayout(g_vod_src)
        vg.setSpacing(6)

        self.vod_lang_combo = QComboBox()
        for code, lbl in (("auto", "自動偵測語系"), ("ja", "日文 (日本語)"), ("en", "英文 (English)"), ("ko", "韓文 (한국어)")):
            self.vod_lang_combo.addItem(lbl, code)

        self.vod_mode_combo = QComboBox()
        self.vod_mode_combo.addItem("智慧雙軌（日文生肉自動走 Whisper；官方人工 CC 秒載）", "hybrid")
        self.vod_mode_combo.addItem("強制本機 Whisper 音訊轉錄（純生肉推薦）", "whisper_only")

        self.vod_lang_combo.currentIndexChanged.connect(lambda _: (self._save_config(), self._update_vod_summary()))
        self.vod_mode_combo.currentIndexChanged.connect(lambda _: (self._save_config(), self._update_vod_summary()))

        self.vod_whisper_combo = QComboBox()
        self.vod_whisper_combo.addItem("large-v3（崩鐵劇情／最高精準首選・32層）", "large-v3")
        self.vod_whisper_combo.addItem("kotoba-whisper-v2.0（日文極速純雜談・速度優先）", "kotoba-tech/kotoba-whisper-v2.0-faster")
        self.vod_whisper_combo.addItem("large-v3-turbo（極速模式・速度優先）", "large-v3-turbo")
        self.vod_whisper_combo.addItem("medium（平衡模式）", "medium")
        self.vod_whisper_combo.addItem("small（輕量快速 / 無獨顯推薦）", "small")
        self.vod_whisper_combo.currentIndexChanged.connect(lambda _: (self._save_config(), self._update_vod_summary()))

        self.vod_disp_combo = QComboBox()
        self.vod_disp_combo.addItem("網頁影片正下方單行字幕 + 透明視窗（推薦）", "both")
        self.vod_disp_combo.addItem("僅網頁影片正下方單行字幕（支援全螢幕）", "browser_bar")
        self.vod_disp_combo.addItem("僅電腦版透明字幕視窗", "desktop_overlay")
        self.vod_disp_combo.currentIndexChanged.connect(self._on_vod_display_changed)

        self.vod_trans_engine_combo = QComboBox()
        self.vod_trans_engine_combo.addItem("雲端免費 Gemini Live API（5 通道並發・免裝 Ollama）", "live_api")
        self.vod_trans_engine_combo.addItem("本機 RTX Ollama · gemma2:9b（Google 9B・5.4GB 全顯卡高精準）", "ollama:gemma2:9b")
        self.vod_trans_engine_combo.addItem("本機 RTX Ollama · qwen3:8b（5.2GB 全顯卡・新世代）", "ollama:qwen3:8b")
        self.vod_trans_engine_combo.addItem("本機 RTX Ollama · qwen2.5:7b（4.7GB 全顯卡・極速）", "ollama:qwen2.5:7b")
        self.vod_trans_engine_combo.currentIndexChanged.connect(lambda _: (self._save_config(), self._update_vod_summary()))

        self.vod_bilingual_chk = QCheckBox("顯示外文原文對照")
        self.vod_bilingual_chk.stateChanged.connect(self._on_vod_display_changed)
        self.vod_force_chk = QCheckBox("強制重抓音軌與重轉")
        self.vod_remove_bgm_chk = QCheckBox("強制去 BGM（人聲分離）")
        self.vod_remove_bgm_chk.setToolTip("過場動畫或背景音樂很大聲時勾選：內建立體聲中置人聲分離（免裝套件）；若已執行 install_bgm_ai.bat 會自動升級 RTX GPU AI 人聲分離")
        self.vod_remove_bgm_chk.stateChanged.connect(lambda _: (self._save_config(), self._update_vod_summary()))
        self.vod_ollama_cool_chk = QCheckBox("🌿 護卡降溫節流（每批喘氣 0.35s）")
        self.vod_ollama_cool_chk.setToolTip("本機 Ollama 每翻完 6 句讓顯卡喘氣 0.35 秒，降低持續滿載溫度且幾乎不影響總耗時")
        self.vod_ollama_cool_chk.setChecked(True)
        self.vod_ollama_cool_chk.stateChanged.connect(lambda _: (self._save_config(), self._update_vod_summary()))

        vg.addWidget(QLabel("影片語系："), 0, 0)
        vg.addWidget(self.vod_lang_combo, 0, 1)
        vg.addWidget(QLabel("預翻策略："), 1, 0)
        vg.addWidget(self.vod_mode_combo, 1, 1)
        vg.addWidget(QLabel("Whisper 模型："), 2, 0)
        vg.addWidget(self.vod_whisper_combo, 2, 1)
        vg.addWidget(QLabel("字幕顯示："), 3, 0)
        vg.addWidget(self.vod_disp_combo, 3, 1)
        vg.addWidget(QLabel("翻譯引擎："), 4, 0)
        vg.addWidget(self.vod_trans_engine_combo, 4, 1)

        chk_row = QHBoxLayout()
        chk_row.addWidget(self.vod_bilingual_chk)
        chk_row.addWidget(self.vod_remove_bgm_chk)
        chk_row.addStretch(1)
        vg.addLayout(chk_row, 5, 0, 1, 2)

        chk_row2 = QHBoxLayout()
        chk_row2.addWidget(self.vod_ollama_cool_chk)
        chk_row2.addWidget(self.vod_force_chk)
        chk_row2.addStretch(1)
        vg.addLayout(chk_row2, 6, 0, 1, 2)
        adv_v.addWidget(g_vod_src)

        # ---- Group 2: Independent VOD Glossaries ----
        g_vod_glos = QGroupBox("本片套用詞庫（與直播收音獨立記憶 · 智慧過濾）")
        vod_glos_v = QVBoxLayout(g_vod_glos)
        vod_glos_v.setSpacing(5)
        vod_glos_top = QHBoxLayout()
        self.vod_term_count_lbl = QLabel("已勾選 0 詞")
        self.vod_term_count_lbl.setStyleSheet("color: #34d399; font-weight: 700; font-size: 12px;")
        self.vod_sync_hsr_btn = QPushButton("同步崩鐵詞庫")
        self.vod_sync_hsr_btn.setToolTip("從 GitHub (StarRailRes) 一鍵同步最新官方日→繁中角色、命途與遺器套裝詞庫（0 API 消耗）")
        self.vod_sync_hsr_btn.clicked.connect(self._start_hsr_glossary_sync)
        self.vod_sync_tm_btn = QPushButton("同步官方台詞庫")
        self.vod_sync_tm_btn.setToolTip("從 GitHub (TurnBasedGameData) 下載官方 TextMapJP↔CHT 建立 0 延遲崩鐵官方繁中台詞秒查庫")
        self.vod_sync_tm_btn.clicked.connect(self._start_hsr_textmap_sync)
        vod_add_glos_btn = QPushButton("新增／編輯詞庫")
        vod_add_glos_btn.clicked.connect(lambda: self._open_glossary_editor(for_vod=True))
        vod_rescan_btn = QPushButton("重新掃描")
        vod_rescan_btn.clicked.connect(self._scan_glossaries)
        vod_glos_top.addWidget(self.vod_term_count_lbl)
        vod_glos_top.addStretch(1)
        vod_glos_top.addWidget(self.vod_sync_hsr_btn)
        vod_glos_top.addWidget(self.vod_sync_tm_btn)
        vod_glos_top.addWidget(vod_add_glos_btn)
        vod_glos_top.addWidget(vod_rescan_btn)
        vod_glos_v.addLayout(vod_glos_top)

        self.vod_glossary_list = QListWidget()
        self.vod_glossary_list.setMaximumHeight(74)
        self.vod_glossary_list.itemChanged.connect(self._on_vod_glossary_check_changed)
        vod_glos_v.addWidget(self.vod_glossary_list)
        adv_v.addWidget(g_vod_glos)

        util_row = QHBoxLayout()
        install_vod_btn = QPushButton("一鍵安裝預翻與 RTX 加速套件")
        install_vod_btn.clicked.connect(self._run_install_vod_deps)
        open_ext_btn = QPushButton("開啟 Chrome 橋接資料夾")
        open_ext_btn.clicked.connect(self._open_chrome_bridge_folder)
        open_cache_btn = QPushButton("開啟快取資料夾")
        open_cache_btn.clicked.connect(self._open_vod_cache_folder)
        util_row.addWidget(install_vod_btn)
        util_row.addWidget(open_ext_btn)
        util_row.addWidget(open_cache_btn)
        adv_v.addLayout(util_row)

        self.vod_adv_container.hide()
        tab3_v.addWidget(self.vod_adv_container)

        self.vod_log_view = QTextEdit()
        self.vod_log_view.setReadOnly(True)
        self.vod_log_view.setMinimumHeight(95)
        self.vod_log_view.setMaximumHeight(135)
        self.vod_log_view.setPlaceholderText("預翻進度、路線 A/B 切換與 GPU 加速狀態會即時記錄在這裡...")
        tab3_v.addWidget(self.vod_log_view, 1)

        # ---- Tab 4: 螢幕框選翻譯（遊戲聊天室 / 韓文 / 巴西葡文 / 100% 防反作弊純截圖） ----
        tab4 = QWidget()
        tab4_v = QVBoxLayout(tab4)
        tab4_v.setContentsMargins(8, 10, 8, 8)
        tab4_v.setSpacing(9)
        self.tabs.addTab(tab4, "螢幕框選翻譯")

        g_scr_reg = QGroupBox("📐 1. 框選遊戲聊天室（純截圖・不碰遊戲記憶體・100% 防反作弊）")
        sg1 = QGridLayout(g_scr_reg)
        self.scr_select_btn = QPushButton("📐 框選遊戲聊天室區域")
        self.scr_select_btn.setObjectName("PrimaryBtn")
        self.scr_select_btn.setFixedHeight(34)
        self.scr_select_btn.clicked.connect(self._start_scr_region_select)

        self.scr_region_lbl = QLabel("尚未框選（建議遊戲設「無邊框視窗化」）")
        self.scr_region_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")

        self.scr_preview_lbl = QLabel("框選後這裡會顯示聊天室截圖預覽")
        self.scr_preview_lbl.setAlignment(Qt.AlignCenter)
        self.scr_preview_lbl.setFixedHeight(88)
        self.scr_preview_lbl.setStyleSheet("background: #020617; border: 1px dashed #334155; border-radius: 8px; color: #64748b;")

        sg1.addWidget(self.scr_select_btn, 0, 0)
        sg1.addWidget(self.scr_region_lbl, 0, 1)
        sg1.addWidget(self.scr_preview_lbl, 1, 0, 1, 2)
        tab4_v.addWidget(g_scr_reg)

        g_scr_cfg = QGroupBox("⚙️ 2. 遊戲聊天室監控設定（畫面有變動才翻譯，平時 0 消耗）")
        sg2 = QGridLayout(g_scr_cfg)
        self.scr_lang_combo = QComboBox()
        self.scr_lang_combo.addItem("韓文＋巴西葡文＋英文（永恆輪迴 / 跨國服推薦）", "Korean and Brazilian Portuguese gaming chat (Eternal Return / online games)")
        self.scr_lang_combo.addItem("全語系自動偵測（韓 / 葡 / 英 / 日）", "Auto-detect Korean, Portuguese, English, Japanese game chat")
        self.scr_lang_combo.addItem("日文遊戲對話 / 劇情介面", "Japanese game dialogue and UI text")

        self.scr_interval_combo = QComboBox()
        for ms, lbl in ((1500, "每 1.5 秒檢查"), (2000, "每 2.0 秒檢查（推薦）"), (3000, "每 3.0 秒檢查"), (5000, "每 5.0 秒檢查")):
            self.scr_interval_combo.addItem(lbl, ms)
        self.scr_interval_combo.setCurrentIndex(1)

        self.scr_sens_slider = QSlider(Qt.Horizontal)
        self.scr_sens_slider.setRange(1, 15)
        self.scr_sens_slider.setValue(4)
        self.scr_sens_val = QLabel("4")
        self.scr_sens_slider.valueChanged.connect(lambda val: self.scr_sens_val.setText(str(val)))

        sg2.addWidget(QLabel("主力語系："), 0, 0)
        sg2.addWidget(self.scr_lang_combo, 0, 1, 1, 2)
        sg2.addWidget(QLabel("檢查頻率："), 1, 0)
        sg2.addWidget(self.scr_interval_combo, 1, 1, 1, 2)
        sg2.addWidget(QLabel("變動靈敏度："), 2, 0)
        sg2.addWidget(self.scr_sens_slider, 2, 1)
        sg2.addWidget(self.scr_sens_val, 2, 2)
        tab4_v.addWidget(g_scr_cfg)

        scr_act = QHBoxLayout()
        self.scr_start_btn = QPushButton("▶ 開始監控翻譯")
        self.scr_start_btn.setObjectName("StartBtn")
        self.scr_start_btn.setFixedHeight(36)
        self.scr_start_btn.clicked.connect(self._toggle_scr_monitoring)

        self.scr_once_btn = QPushButton("📸 立即翻譯一次")
        self.scr_once_btn.setFixedHeight(36)
        self.scr_once_btn.clicked.connect(self._scr_translate_once)

        scr_act.addWidget(self.scr_start_btn, 2)
        scr_act.addWidget(self.scr_once_btn, 1)
        tab4_v.addLayout(scr_act)

        self.scr_log_view = QTextEdit()
        self.scr_log_view.setReadOnly(True)
        self.scr_log_view.setMaximumHeight(130)
        self.scr_log_view.setPlaceholderText("偵測到新的韓文 / 巴西葡文 / 英文遊戲訊息時，翻譯會顯示在這裡與透明字幕視窗...")
        tab4_v.addWidget(self.scr_log_view)
        tab4_v.addStretch(1)

    def _apply_dark_theme(self):
        self.setStyleSheet("""
            QMainWindow, QDialog {
                background-color: #202020;
                color: #f3f3f3;
                font-family: "Microsoft JhengHei UI", "Segoe UI", "Noto Sans TC", sans-serif;
            }
            QScrollArea, QScrollArea > QWidget > QWidget, #VodScrollContent {
                background-color: #202020;
                border: none;
            }
            QGroupBox {
                border: 1px solid #353535;
                border-radius: 7px;
                margin-top: 10px;
                padding: 12px 10px 8px 10px;
                font-weight: 700;
                color: #ffffff;
                background-color: #272727;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 6px;
                color: #e5e5e5;
            }
            QLabel { color: #d4d4d4; font-size: 12px; }
            QLineEdit, QComboBox, QTextEdit, QListWidget {
                background-color: #1b1b1b;
                color: #f3f3f3;
                border: 1px solid #3a3a3a;
                border-radius: 5px;
                padding: 5px 8px;
                font-size: 12px;
            }
            QLineEdit:focus, QComboBox:focus, QTextEdit:focus, QListWidget:focus {
                border-color: #60cdff;
            }
            QComboBox QAbstractItemView {
                background-color: #2c2c2c;
                color: #f3f3f3;
                selection-background-color: #3a3a3a;
                selection-color: #60cdff;
                border: 1px solid #454545;
                padding: 4px;
                outline: none;
            }
            QComboBox QAbstractItemView::item {
                min-height: 26px;
                padding: 4px 8px;
                color: #f3f3f3;
            }
            QComboBox QAbstractItemView::item:selected {
                background-color: #3a3a3a;
                color: #60cdff;
            }
            QMenu {
                background-color: #2c2c2c;
                color: #f3f3f3;
                border: 1px solid #454545;
            }
            QMenu::item:selected {
                background-color: #3a3a3a;
                color: #60cdff;
            }
            QPushButton {
                background-color: #2d2d2d;
                color: #f3f3f3;
                border: 1px solid #3d3d3d;
                border-radius: 5px;
                padding: 5px 11px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #383838;
                border-color: #4a4a4a;
                color: #ffffff;
            }
            QPushButton:disabled {
                background-color: #252525;
                color: #6b6b6b;
                border-color: #2f2f2f;
            }
            QPushButton#StartBtn, QPushButton#PrimaryBtn {
                background-color: #60cdff;
                border-color: #60cdff;
                color: #000000;
                font-size: 13px;
                font-weight: 700;
            }
            QPushButton#StartBtn:hover, QPushButton#PrimaryBtn:hover {
                background-color: #77d5ff;
                border-color: #77d5ff;
                color: #000000;
            }
            QPushButton#StopBtn {
                background-color: #362728;
                border-color: #5c3236;
                color: #ff99a4;
                font-size: 13px;
                font-weight: 700;
            }
            QPushButton#StopBtn:hover {
                background-color: #4a2f32;
                border-color: #7a3b42;
                color: #ffb3bc;
            }
            QCheckBox { color: #e5e5e5; font-size: 12px; spacing: 8px; }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border-radius: 4px;
                border: 1.5px solid #8a8a8a;
                background-color: #1b1b1b;
            }
            QCheckBox::indicator:hover { border-color: #60cdff; }
            QCheckBox::indicator:checked {
                background-color: #60cdff;
                border-color: #60cdff;
            }
            QProgressBar {
                background-color: #333333;
                border-radius: 3px;
                border: none;
            }
            QProgressBar::chunk {
                background-color: #60cdff;
                border-radius: 3px;
            }
            QTabWidget::pane {
                border: 1px solid #353535;
                border-radius: 7px;
                background: #202020;
            }
            QTabBar::tab {
                background: transparent;
                color: #9e9e9e;
                padding: 8px 14px;
                border-top-left-radius: 5px;
                border-top-right-radius: 5px;
                margin-right: 4px;
                font-weight: 600;
            }
            QTabBar::tab:hover {
                background: #2a2a2a;
                color: #e5e5e5;
            }
            QTabBar::tab:selected {
                background: #2d2d2d;
                color: #ffffff;
                border-bottom: 2px solid #60cdff;
            }
        """)

    def _setup_tray(self):
        self.tray = QSystemTrayIcon(create_app_icon(), self)
        menu = QMenu()
        act_show = QAction("顯示主控台", self)
        act_show.triggered.connect(self.showNormal)
        act_diag = QAction("開啟模型狀態與日誌", self)
        act_diag.triggered.connect(self._open_diagnostics)
        act_mode = QAction("切換字幕模式 (Alt+S)", self)
        act_mode.triggered.connect(self.hotkey_toggle_mode)
        act_quit = QAction("結束程式", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_show)
        menu.addAction(act_diag)
        menu.addAction(act_mode)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.showNormal() if reason == QSystemTrayIcon.DoubleClick else None)
        self.tray.show()

    def _toggle_key_vis(self):
        is_pwd = self.api_key_input.echoMode() == QLineEdit.Password
        self.api_key_input.setEchoMode(QLineEdit.Normal if is_pwd else QLineEdit.Password)
        self._vis_btn.setText("隱藏" if is_pwd else "顯示")

    def _refresh_devices(self):
        try:
            self.loopback_devices, self.mic_devices = AudioCaptureEngine.list_devices()
            self.output_devices = AudioOutputPlayer.list_output_devices()
        except Exception:
            self.loopback_devices, self.mic_devices, self.output_devices = [], [], []
        self._populate_device_combo()
        self._populate_interpreter_combos()

    def _populate_device_combo(self):
        self.device_combo.clear()
        use_loopback = self.src_type_combo.currentIndex() == 0
        devs = self.loopback_devices if use_loopback else self.mic_devices
        self.device_combo.addItem("系統預設（推薦）", None)
        for d in devs:
            prefix = "★ " if d.get("is_default") else ""
            self.device_combo.addItem(f"{prefix}{d['name']}", d["index"])


    def _populate_interpreter_combos(self):
        if not hasattr(self, "listen_out_combo"):
            return
        self.listen_out_combo.blockSignals(True)
        self.listen_out_combo.clear()
        self.listen_out_combo.addItem("系統預設耳機／喇叭（推薦）", None)
        for d in self.output_devices:
            prefix = "★ " if d.get("is_default") else ""
            self.listen_out_combo.addItem(f"{prefix}{d['name']}", d["index"])
        self.listen_out_combo.blockSignals(False)

        self.speak_mic_combo.clear()
        self.speak_mic_combo.addItem("系統預設麥克風", None)
        for d in self.mic_devices:
            prefix = "★ " if d.get("is_default") else ""
            self.speak_mic_combo.addItem(f"{prefix}{d['name']}", d["index"])

        self.speak_out_combo.clear()
        vb_idx = -1
        self.speak_out_combo.addItem("系統預設喇叭（自己試聽用）", None)
        for idx_i, d in enumerate(self.output_devices, start=1):
            prefix = "🔌 [虛擬線] " if d.get("is_vbcable") else ""
            self.speak_out_combo.addItem(f"{prefix}{d['name']}", d["index"])
            if d.get("is_vbcable") and vb_idx < 0:
                vb_idx = idx_i
        if vb_idx >= 0:
            self.speak_out_combo.setCurrentIndex(vb_idx)

    def _on_listen_tts_toggled(self):
        enabled = self.listen_tts_chk.isChecked()
        self._save_config()
        if enabled and self.is_running:
            self.listen_player.start(
                device_index=self.listen_out_combo.currentData(),
                volume=self.listen_vol_slider.value() / 100.0,
            )
            self._on_log("INFO", "已開啟單向中文語音播報（通道 A）")
        else:
            self.listen_player.stop()

    def _on_listen_out_changed(self):
        if self.listen_tts_chk.isChecked() and self.is_running:
            self.listen_player.start(
                device_index=self.listen_out_combo.currentData(),
                volume=self.listen_vol_slider.value() / 100.0,
            )

    def _on_listen_vol_changed(self):
        v = self.listen_vol_slider.value()
        self.listen_vol_lbl.setText(f"{v}%")
        self.listen_player.set_volume(v / 100.0)
        self._save_config()

    def _on_listen_audio(self, pcm24k: bytes):
        if hasattr(self, "listen_tts_chk") and self.listen_tts_chk.isChecked():
            self.listen_player.enqueue_pcm(pcm24k)

    def _on_speak_vol_changed(self):
        v = self.speak_vol_slider.value()
        self.speak_vol_lbl.setText(f"{v}%")
        self.speak_player.set_volume(v / 100.0)
        self._save_config()

    def _on_speak_setting_changed(self):
        self._save_config()
        if self.is_speak_running:
            self._start_speak_client()

    def _start_speak_client(self):
        self.speak_client.start(
            api_key=self.api_key_input.text().strip(),
            model_id="gemini-4-live-translate",
            src_lang="auto",
            glossary=self._get_merged_glossary_string(),
            seamless_handoff=self.handoff_chk.isChecked(),
            auto_fallback=self.fallback_chk.isChecked(),
            target_lang=self.speak_target_combo.currentData() or "en-US",
            voice_name=self.speak_voice_combo.currentData() or "",
        )

    def toggle_speak_interpreter(self):
        if self.is_speak_running:
            self.stop_speak_interpreter()
        else:
            self.start_speak_interpreter()

    def start_speak_interpreter(self):
        api_key = self.api_key_input.text().strip()
        if not api_key:
            QMessageBox.warning(self, "缺少 API Key", "請先在「字幕與收音」分頁貼上 Google AI Studio API Key！")
            return
        self._save_config()
        self.is_speak_running = True
        self.speak_run_btn.setText("■ 停止發言口譯")
        self.speak_run_btn.setObjectName("StopBtn")
        self.speak_run_btn.style().unpolish(self.speak_run_btn)
        self.speak_run_btn.style().polish(self.speak_run_btn)

        self.speak_player.start(
            device_index=self.speak_out_combo.currentData(),
            volume=self.speak_vol_slider.value() / 100.0,
        )
        self._start_speak_client()
        self.speak_audio_engine.start(
            device_index=self.speak_mic_combo.currentData(),
            use_loopback=False,
            vocal_enhance=False,
        )
        self._on_log("INFO", f"已啟動發言口譯（中文 → {self.speak_target_combo.currentText()}）")

    def stop_speak_interpreter(self):
        self.is_speak_running = False
        self.speak_audio_engine.stop()
        self.speak_client.stop()
        self.speak_player.stop()
        self.speak_vu_bar.setValue(0)
        self.speak_vu_lbl.setText("--")
        self.speak_status_lbl.setText("● 待命中")
        self.speak_run_btn.setText("▶ 啟動發言口譯")
        self.speak_run_btn.setObjectName("PrimaryBtn")
        self.speak_run_btn.style().unpolish(self.speak_run_btn)
        self.speak_run_btn.style().polish(self.speak_run_btn)

    def toggle_speak_mic_mute(self):
        self.speak_mic_muted = not self.speak_mic_muted
        if self.speak_mic_muted:
            self.speak_mute_btn.setText("🔇 已閉麥靜音 (Alt+M 開麥)")
        else:
            self.speak_mute_btn.setText("🎙️ 麥克風開啟中 (Alt+M 閉麥)")

    def _on_speak_pcm_chunk(self, pcm_bytes: bytes):
        if self.is_speak_running and not self.speak_mic_muted:
            self.speak_client.push_audio(pcm_bytes)

    def _on_speak_audio(self, pcm24k: bytes):
        if self.is_speak_running:
            self.speak_player.enqueue_pcm(pcm24k)

    def _on_speak_caption(self, translated: str, source: str):
        line = f"你：{source}  ➜  {translated}" if source else translated
        self.speak_preview.append(line)

    def _on_speak_status(self, status_type: str, text: str, model_id: str):
        self.speak_status_lbl.setText(f"● {text}")

    def _on_speak_vu(self, pct: int, db_text: str):
        if self.speak_mic_muted:
            self.speak_vu_bar.setValue(0)
            self.speak_vu_lbl.setText("閉麥")
        else:
            self.speak_vu_bar.setValue(pct)
            self.speak_vu_lbl.setText(db_text)

    def _on_source_type_changed(self):
        self._populate_device_combo()
        self._save_config()

    def _scan_glossaries(self):
        GLOSSARY_DIR.mkdir(parents=True, exist_ok=True)
        if self.glossary_list.count() > 0:
            checked_tab1 = set(self._get_checked_glossary_names())
        else:
            checked_tab1 = set(self.config.get("enabled_glossaries", []))

        has_vod_list = hasattr(self, "vod_glossary_list")
        if has_vod_list:
            if self.vod_glossary_list.count() > 0:
                checked_vod = set(self._get_checked_vod_glossary_names())
            elif "vod_enabled_glossaries" in self.config:
                checked_vod = set(self.config.get("vod_enabled_glossaries", []))
            else:
                checked_vod = {"直播常用黑話.json", "崩壞星穹鐵道.json"}
        else:
            checked_vod = set()

        self.glossary_list.blockSignals(True)
        self.glossary_list.clear()
        if has_vod_list:
            self.vod_glossary_list.blockSignals(True)
            self.vod_glossary_list.clear()
        self.glossary_files.clear()

        for path in sorted(GLOSSARY_DIR.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                terms = data.get("flat_terms") or []
                if not terms and isinstance(data.get("categories"), dict):
                    for arr in data["categories"].values():
                        terms.extend(arr)
                self.glossary_files[path.name] = terms

                item = QListWidgetItem(f"{path.stem}（{len(terms)} 詞）")
                item.setData(Qt.UserRole, path.name)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if path.name in checked_tab1 else Qt.Unchecked)
                self.glossary_list.addItem(item)

                if has_vod_list:
                    vitem = QListWidgetItem(f"{path.stem}（{len(terms)} 詞）")
                    vitem.setData(Qt.UserRole, path.name)
                    vitem.setFlags(vitem.flags() | Qt.ItemIsUserCheckable)
                    vitem.setCheckState(Qt.Checked if path.name in checked_vod else Qt.Unchecked)
                    self.vod_glossary_list.addItem(vitem)
            except Exception:
                continue

        self.glossary_list.blockSignals(False)
        self._update_glossary_count()
        if has_vod_list:
            self.vod_glossary_list.blockSignals(False)
            self._update_vod_glossary_count()

    def _get_checked_glossary_names(self):
        names = []
        for i in range(self.glossary_list.count()):
            it = self.glossary_list.item(i)
            if it.checkState() == Qt.Checked:
                names.append(it.data(Qt.UserRole))
        return names

    def _get_checked_vod_glossary_names(self):
        if not hasattr(self, "vod_glossary_list"):
            return self._get_checked_glossary_names()
        names = []
        for i in range(self.vod_glossary_list.count()):
            it = self.vod_glossary_list.item(i)
            if it.checkState() == Qt.Checked:
                names.append(it.data(Qt.UserRole))
        return names

    def _merge_glossaries_by_names(self, names) -> str:
        seen = set()
        merged = []
        for name in names:
            for term in self.glossary_files.get(name, []):
                k = term.lower()
                if k not in seen:
                    seen.add(k)
                    merged.append(term)
        return ", ".join(merged)

    def _get_merged_glossary_string(self) -> str:
        return self._merge_glossaries_by_names(self._get_checked_glossary_names())

    def _get_merged_vod_glossary_string(self) -> str:
        return self._merge_glossaries_by_names(self._get_checked_vod_glossary_names())

    def _update_glossary_count(self):
        total = len([s for s in self._get_merged_glossary_string().split(",") if s.strip()])
        self.term_count_lbl.setText(f"已勾選 {total} 詞")

    def _update_vod_glossary_count(self):
        if hasattr(self, "vod_term_count_lbl"):
            total = len([s for s in self._get_merged_vod_glossary_string().split(",") if s.strip()])
            self.vod_term_count_lbl.setText(f"已勾選 {total} 詞")
        if hasattr(self, "_update_vod_summary"):
            self._update_vod_summary()

    def _on_glossary_check_changed(self):
        self._update_glossary_count()
        self._save_config()
        if self.is_running:
            self._restart_live_client()

    def _on_vod_glossary_check_changed(self):
        self._update_vod_glossary_count()
        self._save_config()

    def _open_glossary_folder(self):
        GLOSSARY_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(GLOSSARY_DIR))
        except Exception:
            subprocess.Popen(["explorer", str(GLOSSARY_DIR)])

    def _open_glossary_editor(self, for_vod: bool = False):
        target_list = self.vod_glossary_list if (for_vod and hasattr(self, "vod_glossary_list")) else self.glossary_list
        cur = target_list.currentItem()
        fname = cur.data(Qt.UserRole) if cur else ""
        dlg = GlossaryEditorDialog(self, glossary_files=self.glossary_files, preselect=fname)
        if dlg.exec() == QDialog.Accepted:
            name, terms = dlg.get_result()
            if not name or not terms:
                return
            out_path = GLOSSARY_DIR / f"{name}.json"
            payload = {"version": "自訂本機詞庫", "count": len(terms), "flat_terms": terms}
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self._scan_glossaries()
            # Auto-check newly saved glossary on the active tab where editor was opened
            active_list = self.vod_glossary_list if (for_vod and hasattr(self, "vod_glossary_list")) else self.glossary_list
            active_list.blockSignals(True)
            for i in range(active_list.count()):
                it = active_list.item(i)
                if it.data(Qt.UserRole) == out_path.name:
                    it.setCheckState(Qt.Checked)
                    break
            active_list.blockSignals(False)
            self._update_glossary_count()
            self._update_vod_glossary_count()
            self._save_config()
            if not for_vod and self.is_running:
                self._restart_live_client()

    def _start_hsr_glossary_sync(self):
        if self._hsr_sync_running:
            return
        self._hsr_sync_running = True
        if hasattr(self, "vod_sync_hsr_btn"):
            self.vod_sync_hsr_btn.setEnabled(False)
            self.vod_sync_hsr_btn.setText("⏳ 同步官方詞庫中...")
        self._on_vod_log("開始同步官方崩鐵多語詞庫（Mar-7th/StarRailRes）...")

        def worker():
            try:
                res = sync_hsr_official_glossaries(
                    GLOSSARY_DIR,
                    log_cb=lambda m: self.vod_signals.log.emit(m),
                )
                self.hsr_sync_signals.done.emit(res)
            except Exception as e:
                self.hsr_sync_signals.error.emit(str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_hsr_sync_done(self, res: dict):
        self._hsr_sync_running = False
        if hasattr(self, "vod_sync_hsr_btn"):
            self.vod_sync_hsr_btn.setEnabled(True)
            self.vod_sync_hsr_btn.setText("同步崩鐵官方詞庫")
        self._scan_glossaries()
        if hasattr(self, "vod_glossary_list"):
            targets = {res.get("core_file"), res.get("extended_file")}
            self.vod_glossary_list.blockSignals(True)
            for i in range(self.vod_glossary_list.count()):
                it = self.vod_glossary_list.item(i)
                if it.data(Qt.UserRole) in targets:
                    it.setCheckState(Qt.Checked)
            self.vod_glossary_list.blockSignals(False)
            self._update_vod_glossary_count()
            self._save_config()

        msg = (
            f"✅ 崩鐵官方詞庫同步完成！\n"
            f"• 精煉整合包（{res.get('core_file')}）：新增 {res.get('core_added', 0)} 詞，共 {res.get('core_total', 0)} 詞\n\n"
            f"已整併為唯一一包乾淨詞庫並自動勾選，不再產生雜訊分包。"
        )
        self._on_vod_log(
            f"✅ 官方詞庫同步完成：精煉整合包共 {res.get('core_total', 0)} 詞（+{res.get('core_added', 0)}）！"
        )
        QMessageBox.information(self, "官方詞庫同步完成", msg)

    def _on_hsr_sync_error(self, err: str):
        self._hsr_sync_running = False
        if hasattr(self, "vod_sync_hsr_btn"):
            self.vod_sync_hsr_btn.setEnabled(True)
            self.vod_sync_hsr_btn.setText("同步崩鐵官方詞庫")
        self._on_vod_log(f"❌ 官方詞庫同步失敗：{err}")
        QMessageBox.warning(self, "詞庫同步失敗", f"無法從 GitHub 取得官方詞庫：\n{err}")

    def _start_hsr_textmap_sync(self):
        if getattr(self, "_hsr_tm_sync_running", False):
            return
        self._hsr_tm_sync_running = True
        self.vod_sync_tm_btn.setEnabled(False)
        self.vod_sync_tm_btn.setText("同步台詞庫中...")
        self._on_vod_log("🌐 開始下載崩鐵官方 TextMapJP ↔ TextMapCHT（建立 0 延遲官方繁中秒查庫）...")
        if not hasattr(self, "hsr_tm_signals"):
            self.hsr_tm_signals = type(self.hsr_sync_signals)()
            self.hsr_tm_signals.done.connect(self._on_hsr_textmap_done)
            self.hsr_tm_signals.error.connect(self._on_hsr_textmap_error)

        def worker():
            try:
                res = sync_hsr_official_textmap(log_cb=lambda m: self.vod_signals.log.emit(m))
                self.hsr_tm_signals.done.emit(res)
            except Exception as e:
                self.hsr_tm_signals.error.emit(str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_hsr_textmap_done(self, res: dict):
        self._hsr_tm_sync_running = False
        self.vod_sync_tm_btn.setEnabled(True)
        self.vod_sync_tm_btn.setText("同步官方台詞庫")
        cnt = res.get("count", 0)
        QMessageBox.information(
            self,
            "崩鐵官方台詞庫同步完成",
            f"✅ 崩鐵官方繁中秒查庫已就緒！\n共收錄 {cnt:,} 筆官方主線／支線／角色台詞與專有名詞。\n\n開啟「🎮 遊戲劇情畫面翻譯」即可 0 延遲秒出 100% 官方繁體中文原句！",
        )

    def _on_hsr_textmap_error(self, err: str):
        self._hsr_tm_sync_running = False
        self.vod_sync_tm_btn.setEnabled(True)
        self.vod_sync_tm_btn.setText("同步官方台詞庫")
        self._on_vod_log(f"❌ 官方台詞庫同步失敗：{err}")
        QMessageBox.warning(self, "官方台詞庫同步失敗", f"無法下載崩鐵官方 TextMap：\n{err}")

    def _restore_ui_from_config(self):
        self.api_key_input.setText(self.config.get("api_key", ""))
        self.src_type_combo.setCurrentIndex(0 if self.config.get("source_type") != "mic" else 1)
        self.vocal_chk.setChecked(bool(self.config.get("vocal_enhance", False)))

        idx = self.lang_combo.findData(self.config.get("source_lang", "ja"))
        if idx >= 0:
            self.lang_combo.setCurrentIndex(idx)

        idx = self.disp_combo.findData(self.config.get("display_mode", "zh-only"))
        if idx >= 0:
            self.disp_combo.setCurrentIndex(idx)

        idx = self.model_combo.findData(self.config.get("model_id", "gemini-4-live-translate"))
        if idx >= 0:
            self.model_combo.setCurrentIndex(idx)

        idx = self.overlay_mode_combo.findData(self.config.get("overlay_mode", "chat"))
        if idx >= 0:
            self.overlay_mode_combo.setCurrentIndex(idx)

        self.snap_chk.setChecked(bool(self.config.get("snap_window", False)))
        self.font_slider.setValue(int(self.config.get("font_size", 19)))
        self.width_slider.setValue(int(self.config.get("box_width", 400)))
        self.opacity_slider.setValue(int(self.config.get("bg_opacity", 50)))

        idx = self.ttl_combo.findData(int(self.config.get("chat_ttl_sec", 30)))
        if idx >= 0:
            self.ttl_combo.setCurrentIndex(idx)

        self.handoff_chk.setChecked(bool(self.config.get("seamless_handoff", True)))
        self.fallback_chk.setChecked(bool(self.config.get("auto_fallback", True)))
        self.listen_tts_chk.setChecked(bool(self.config.get("listen_tts_enabled", False)))
        self.listen_vol_slider.setValue(int(self.config.get("listen_tts_volume", 90)))
        idx_st = self.speak_target_combo.findData(self.config.get("speak_target_lang", "en-US"))
        if idx_st >= 0:
            self.speak_target_combo.setCurrentIndex(idx_st)
        self.speak_vol_slider.setValue(int(self.config.get("speak_tts_volume", 100)))
        idx_lv = self.listen_voice_combo.findData(self.config.get("listen_voice", ""))
        if idx_lv >= 0:
            self.listen_voice_combo.setCurrentIndex(idx_lv)
        idx_sv = self.speak_voice_combo.findData(self.config.get("speak_voice", ""))
        if idx_sv >= 0:
            self.speak_voice_combo.setCurrentIndex(idx_sv)
        if hasattr(self, "vod_lang_combo"):
            for combo, cfg_key in (
                (self.vod_lang_combo, "vod_source_lang"),
                (self.vod_mode_combo, "vod_mode"),
                (self.vod_whisper_combo, "vod_whisper_model"),
                (self.vod_disp_combo, "vod_display_mode"),
                (self.vod_trans_engine_combo, "vod_translator_engine"),
            ):
                combo.blockSignals(True)
                v_idx = combo.findData(self.config.get(cfg_key))
                if v_idx >= 0:
                    combo.setCurrentIndex(v_idx)
                combo.blockSignals(False)
            self.vod_bilingual_chk.blockSignals(True)
            self.vod_bilingual_chk.setChecked(bool(self.config.get("vod_bilingual", False)))
            self.vod_bilingual_chk.blockSignals(False)
            self.vod_remove_bgm_chk.blockSignals(True)
            self.vod_remove_bgm_chk.setChecked(bool(self.config.get("vod_remove_bgm", True)))
            self.vod_remove_bgm_chk.blockSignals(False)
            self.vod_game_ocr_chk.blockSignals(True)
            self.vod_game_ocr_chk.setChecked(bool(self.config.get("vod_game_ocr_enabled", False)))
            self.vod_game_ocr_chk.blockSignals(False)
            if hasattr(self, "vod_ollama_cool_chk"):
                self.vod_ollama_cool_chk.blockSignals(True)
                self.vod_ollama_cool_chk.setChecked(bool(self.config.get("vod_ollama_cooldown", True)))
                self.vod_ollama_cool_chk.blockSignals(False)
            if hasattr(self, "sync_state"):
                with self.sync_state.lock:
                    self.sync_state.game_ocr_enabled = self.vod_game_ocr_chk.isChecked()
            self._update_vod_summary()
        self._sync_overlay_from_ui()

    def _sync_overlay_from_ui(self):
        self.font_val_lbl.setText(f"{self.font_slider.value()}px")
        self.width_val_lbl.setText(f"{self.width_slider.value()}px")
        self.opacity_val_lbl.setText(f"{self.opacity_slider.value()}%")

        self.overlay.bilingual = self.disp_combo.currentData() == "bilingual"
        self.overlay.font_size = self.font_slider.value()
        self.overlay.movie_font_size = max(22, self.font_slider.value() + 8)
        self.overlay.box_width = self.width_slider.value()
        self.overlay.bg_opacity = self.opacity_slider.value()
        self.overlay.chat_ttl_sec = int(self.ttl_combo.currentData() or 30)
        self.overlay.apply_settings()

    def _on_overlay_setting_changed(self):
        self._sync_overlay_from_ui()
        self._save_config()

    def _on_overlay_mode_changed(self):
        self._sync_overlay_from_ui()
        self.overlay.set_mode(self.overlay_mode_combo.currentData(), snap_window=self.snap_chk.isChecked())
        self._save_config()

    def _on_live_setting_changed(self):
        self._save_config()
        if self.is_running:
            self._restart_live_client()

    def _restart_live_client(self):
        self.live_client.start(
            api_key=self.api_key_input.text().strip(),
            model_id=self.model_combo.currentData(),
            src_lang=self.lang_combo.currentData(),
            glossary=self._get_merged_glossary_string(),
            seamless_handoff=self.handoff_chk.isChecked(),
            auto_fallback=self.fallback_chk.isChecked(),
            voice_name=self.listen_voice_combo.currentData() or '',
        )

    def toggle_translation(self):
        if self.is_running:
            self.stop_translation()
        else:
            self.start_translation()

    def start_translation(self):
        api_key = self.api_key_input.text().strip()
        if not api_key:
            QMessageBox.warning(self, "缺少 API Key", "請先貼上你的 Google AI Studio API Key！")
            self.api_key_input.setFocus()
            return

        self._save_config()
        self._sync_overlay_from_ui()
        self.overlay.set_mode(self.overlay_mode_combo.currentData(), snap_window=self.snap_chk.isChecked())
        self.overlay.show()

        self.is_running = True
        self.run_btn.setText("■ 停止翻譯")
        self.run_btn.setObjectName("StopBtn")
        self.run_btn.style().unpolish(self.run_btn)
        self.run_btn.style().polish(self.run_btn)

        use_loopback = self.src_type_combo.currentIndex() == 0
        dev_idx = self.device_combo.currentData()

        if self.listen_tts_chk.isChecked():
            self.listen_player.start(device_index=self.listen_out_combo.currentData(), volume=self.listen_vol_slider.value() / 100.0)
        self._restart_live_client()
        self.audio_engine.start(
            device_index=dev_idx,
            use_loopback=use_loopback,
            vocal_enhance=self.vocal_chk.isChecked(),
        )

    def stop_translation(self):
        self.is_running = False
        self.audio_engine.stop()
        self.live_client.stop()
        self.listen_player.stop()
        self.overlay.hide()
        self.vu_bar.setValue(0)
        self.vu_lbl.setText("--")
        self.run_btn.setText("開始即時翻譯")
        self.run_btn.setObjectName("StartBtn")
        self.run_btn.style().unpolish(self.run_btn)
        self.run_btn.style().polish(self.run_btn)

    def _on_pcm_chunk(self, pcm_bytes: bytes):
        self.live_client.push_audio(pcm_bytes)

    def _on_caption(self, translated: str, source: str):
        self.overlay.push_caption(translated, source)

    def _on_interim(self, text: str):
        self.overlay.update_interim(text)

    def _on_status(self, status_type: str, text: str, model_id: str):
        colors = {
            "idle": ("#1e293b", "#cbd5e1"),
            "connecting": ("#451a03", "#fde68a"),
            "live": ("#064e3b", "#a7f3d0"),
            "error": ("#4c0519", "#fecdd3"),
        }
        bg, fg = colors.get(status_type, colors["idle"])
        self.status_badge.setText(f"● {text}")
        self.status_badge.setStyleSheet(
            f"padding: 3px 10px; border-radius: 10px; background: {bg}; color: {fg}; font-size: 12px; font-weight: 600;"
        )

    def _on_vu(self, pct: int, db_text: str):
        self.vu_bar.setValue(pct)
        self.vu_lbl.setText(db_text)


    def _open_diagnostics(self):
        self._refresh_diag_summary()
        self.diag_win.show()
        self.diag_win.raise_()
        self.diag_win.activateWindow()

    def _refresh_diag_summary(self):
        if not hasattr(self, "diag_win"):
            return
        cur_m = self.model_combo.currentData() or "gemini-4-live-translate"
        st_txt = self.status_badge.text().replace("● ", "")
        term_cnt = len([s for s in self._get_merged_glossary_string().split(",") if s.strip()])
        self.diag_win.update_summary(
            cur_m, st_txt, self.live_client._dynamic_fallback_order, term_cnt, self._discovered_count
        )

    def _on_log(self, level: str, message: str):
        _write_file_log(level, message)
        if hasattr(self, "diag_win"):
            self.diag_win.append_log(level, message)
            self._refresh_diag_summary()

    def start_model_discovery(self, manual: bool = True):
        api_key = self.api_key_input.text().strip()
        if not api_key:
            if manual:
                QMessageBox.information(self, "需要 API Key", "請先貼上 Google AI Studio API Key 再探索官方模型清單。")
            return
        if manual:
            self._on_log("INFO", "正在向 Google 官方查詢最新 Live API 模型清單...")
        self.discover_btn.setEnabled(False)

        def _worker():
            try:
                found = discover_live_models(api_key)
                self.signals.models_discovered.emit(found, "")
            except Exception as e:
                self.signals.models_discovered.emit([], str(e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_models_discovered(self, found: list, err_msg: str):
        self.discover_btn.setEnabled(True)
        if err_msg:
            self._on_log("WARN", f"探索官方模型清單失敗：{err_msg}")
            return
        if not found:
            self._on_log("WARN", "未從官方清單找到支援 Live API 的模型，維持內建清單")
            return

        self._discovered_count = len(found)
        prev_selected = self.model_combo.currentData()
        existing_ids = {mid for mid, _ in found}
        merged = list(found)
        for mid, lbl in UNLIMITED_LIVE_MODELS:
            if mid not in existing_ids:
                merged.append((mid, lbl))

        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for mid, lbl in merged:
            self.model_combo.addItem(lbl, mid)
        idx = self.model_combo.findData(prev_selected)
        if idx >= 0:
            self.model_combo.setCurrentIndex(idx)
        self.model_combo.blockSignals(False)

        self.live_client.set_fallback_order([mid for mid, _ in merged])
        top_names = ", ".join(mid for mid, _ in found[:4])
        self._on_log("INFO", f"官方探索完成！共 {len(found)} 個 Live 模型（優先：{top_names}）")
        self._refresh_diag_summary()

    def _on_audio_error(self, msg: str):
        self.stop_translation()
        QMessageBox.critical(self, "收音錯誤", msg)

    # ---- Hotkey Handlers ----
    def hotkey_toggle_mode(self):
        new_idx = 1 if self.overlay_mode_combo.currentIndex() == 0 else 0
        self.overlay_mode_combo.setCurrentIndex(new_idx)
        if not self.overlay.isVisible() and self.is_running:
            self.overlay.show()

    def toggle_overlay_visibility(self):
        if self.overlay.isVisible():
            self.overlay.hide()
        else:
            self.overlay.show()

    def toggle_click_through(self):
        new_state = not self.overlay.click_through
        self.overlay.set_click_through(new_state)
        self.lock_btn.setText("已鎖定穿透 (Alt+L)" if new_state else "穿透鎖定 (Alt+L)")

    def closeEvent(self, event):
        self._quit_app()
        event.accept()

    # ---------- Tab 3: VOD Pre-Translation & Zero-Latency Sync ----------
    def _update_vod_dep_banner(self):
        ok, missing = check_vod_dependencies()
        if ok:
            self.vod_dep_banner.setText(
                "✅ 影片預翻引擎已就緒（yt-dlp + faster-whisper）：A+B 智慧雙軌＋本機詞庫智慧套用＋支援「邊翻邊看」（前 15 句翻完即可先開播）！"
            )
            self.vod_dep_banner.setStyleSheet(
                "background: #252d27; color: #b7e4c7; border: 1px solid #354739; "
                "border-radius: 5px; padding: 7px 10px; font-size: 11px;"
            )
        else:
            self.vod_dep_banner.setText(
                f"💡 首次使用請先點下方「📦 一鍵安裝預翻與 RTX 加速套件」（缺少：{', '.join(missing)}），裝完重開即可用 RTX 3070 Ti 高速預翻！"
            )

    def _on_vod_log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.vod_log_view.append(f"[{ts}] {msg}")
        self._on_log("INFO", f"[VOD] {msg}")

    def _on_vod_progress(self, pct: int, msg: str):
        self.vod_progress.setValue(max(0, min(100, pct)))
        self.vod_status_lbl.setText(msg)
        with self.sync_state.lock:
            self.sync_state.job_progress = pct
            self.sync_state.job_message = msg
        if not self.is_running and 0 < pct < 100:
            self.status_badge.setText(f"● 預翻中 {pct}%")
            self.status_badge.setStyleSheet(
                "background: #172554; color: #38bdf8; border: 1px solid #0284c7; "
                "border-radius: 12px; padding: 3px 10px; font-weight: 700;"
            )

    def _toggle_vod_advanced(self):
        if not hasattr(self, "vod_adv_container"):
            return
        show = not self.vod_adv_container.isVisible()
        self.vod_adv_container.setVisible(show)
        self.vod_adv_toggle_btn.setText(
            "▼ 收起進階設定與詞庫（平常點一鍵場景即可，免調整）"
            if show
            else "▶ 展開進階設定與詞庫（語系 / Whisper / 引擎 / 詞庫 / 工具）"
        )

    def _update_vod_summary(self):
        if not hasattr(self, "vod_summary_lbl") or not hasattr(self, "vod_lang_combo"):
            return
        lang_map = {"auto": "自動語系", "ja": "日文", "en": "英文", "ko": "韓文"}
        lang_txt = lang_map.get(self.vod_lang_combo.currentData(), "日文")
        w_raw = str(self.vod_whisper_combo.currentData() or "large-v3")
        w_txt = "kotoba-v2" if "kotoba" in w_raw else w_raw
        eng_raw = str(self.vod_trans_engine_combo.currentData() or "live_api")
        if eng_raw.startswith("ollama:"):
            cool_tag = " · 🌿護卡" if (hasattr(self, "vod_ollama_cool_chk") and self.vod_ollama_cool_chk.isChecked()) else ""
            eng_txt = f"本機 Ollama ({eng_raw.split(':', 1)[1]}{cool_tag})"
        else:
            eng_txt = "雲端 Gemini Live"
        bgm_txt = "去BGM" if self.vod_remove_bgm_chk.isChecked() else "原音"
        ocr_txt = "雙軌遊戲台詞" if self.vod_game_ocr_chk.isChecked() else "單軌字幕"
        term_cnt = len([s for s in self._get_merged_vod_glossary_string().split(",") if s.strip()])
        self.vod_summary_lbl.setText(
            f"📌 目前設定：{lang_txt} · {w_txt} · {eng_txt} · {bgm_txt} · {ocr_txt} · 詞庫 {term_cnt} 詞"
        )

    def _apply_vod_preset(self, preset_name: str):
        """One-click scene preset so user never has to manually toggle checkboxes."""
        def _set_combo(combo: QComboBox, val: str):
            idx = combo.findData(val)
            if idx >= 0:
                combo.setCurrentIndex(idx)

        def _set_glossaries(target_names: set):
            self.vod_glossary_list.blockSignals(True)
            for i in range(self.vod_glossary_list.count()):
                it = self.vod_glossary_list.item(i)
                fname = it.data(Qt.UserRole)
                it.setCheckState(Qt.Checked if fname in target_names else Qt.Unchecked)
            self.vod_glossary_list.blockSignals(False)
            self._update_vod_glossary_count()

        self._restoring_ui = True
        try:
            if preset_name == "hsr_ja":
                _set_combo(self.vod_lang_combo, "ja")
                _set_combo(self.vod_mode_combo, "hybrid")
                _set_combo(self.vod_whisper_combo, "large-v3")
                _set_combo(self.vod_disp_combo, "browser_bar")
                chosen_eng = "live_api"
                eng_note = "雲端 Gemini Live"
                for cand in ("gemma2:9b", "qwen3:8b", "qwen2.5:7b"):
                    ok_ol, _, _ = check_ollama_model_ready(cand, timeout=0.6)
                    if ok_ol:
                        chosen_eng = f"ollama:{cand}"
                        eng_note = f"本機 RTX Ollama ({cand})"
                        break
                _set_combo(self.vod_trans_engine_combo, chosen_eng)
                self.vod_bilingual_chk.setChecked(False)
                self.vod_remove_bgm_chk.setChecked(True)
                self.vod_game_ocr_chk.setChecked(True)
                self.vod_ollama_cool_chk.setChecked(True)
                self.vod_force_chk.setChecked(False)
                _set_glossaries({"崩壞星穹鐵道.json", "直播常用黑話.json"})
                msg = f"🌟 已套用「崩鐵日文 Vtuber（最高精準）」最佳預設（翻譯引擎：{eng_note}）！"
            else:
                _set_combo(self.vod_lang_combo, "auto")
                _set_combo(self.vod_mode_combo, "hybrid")
                _set_combo(self.vod_whisper_combo, "large-v3")
                _set_combo(self.vod_disp_combo, "browser_bar")
                _set_combo(self.vod_trans_engine_combo, "live_api")
                self.vod_bilingual_chk.setChecked(False)
                self.vod_remove_bgm_chk.setChecked(False)
                self.vod_game_ocr_chk.setChecked(False)
                self.vod_force_chk.setChecked(False)
                _set_glossaries({"英文演講與科技.json"})
                msg = "🎙️ 已套用「英文／一般影片（極速）」預設！"
        finally:
            self._restoring_ui = False

        self._on_vod_display_changed()
        self._on_vod_game_ocr_toggled()
        self._update_vod_summary()
        self._save_config()
        self._on_vod_log(msg)

    def _get_vod_ocr_context(self):
        return (self.api_key_input.text().strip(), self._get_merged_vod_glossary_string())

    def _on_vod_game_ocr_toggled(self):
        enabled = self.vod_game_ocr_chk.isChecked()
        if hasattr(self, "sync_state"):
            with self.sync_state.lock:
                self.sync_state.game_ocr_enabled = enabled
                if not enabled:
                    self.sync_state.game_dialogue_text = ""
                    self.sync_state._ocr_last_thumb = None
        if hasattr(self, "_update_vod_summary"):
            self._update_vod_summary()
        if not getattr(self, "_restoring_ui", False):
            self._on_vod_log(
                "🎮 已開啟「遊戲劇情畫面翻譯（雙軌）」：看影片時自動直譯下方遊戲對話框（暖金色上排）"
                if enabled
                else "🎮 已關閉「遊戲劇情畫面翻譯（雙軌）」"
            )
            self._save_config()

    def _on_vod_display_changed(self):
        dm = self.vod_disp_combo.currentData()
        with self.sync_state.lock:
            self.sync_state.display_mode = dm
            self.sync_state.bilingual = self.vod_bilingual_chk.isChecked()
        if dm == "browser_bar" and not self.is_running:
            self.overlay.hide()
        self._save_config()

    def _grab_browser_url(self):
        with self.sync_state.lock:
            url = self.sync_state.browser_url
            title = self.sync_state.browser_title
        if url:
            self.vod_url_input.setText(url)
            self._on_vod_log(f"已帶入瀏覽器影片：{title or url}")
        else:
            QMessageBox.information(
                self, "尚未偵測到瀏覽器影片",
                "請先在 Chrome 載入本資料夾內的「chrome_sync_bridge」擴充功能，並打開任一部 YouTube 或 B站影片頁面。"
            )

    def _on_browser_trigger_pretranslate(self, url: str):
        self.tabs.setCurrentIndex(0)
        self.vod_url_input.setText(url)
        self.start_vod_pretranslate()

    def start_vod_pretranslate(self):
        if self._vod_worker_thread and self._vod_worker_thread.is_alive():
            QMessageBox.information(self, "預翻進行中", "目前已有影片正在預翻，請稍候或先按取消。")
            return
        url = self.vod_url_input.text().strip()
        if not url:
            QMessageBox.warning(self, "請貼入網址", "請先貼上 YouTube 或 B站影片網址，或點「🔗 帶入瀏覽器影片」。")
            return
        raw_eng = str(self.vod_trans_engine_combo.currentData() or "live_api")
        if raw_eng.startswith("ollama:"):
            translator_engine = "ollama"
            ollama_model = raw_eng.split(":", 1)[1].strip() or "qwen2.5:7b"
        else:
            translator_engine = "live_api"
            ollama_model = "qwen2.5:7b"

        api_key = self.api_key_input.text().strip()
        if translator_engine != "ollama" and not api_key:
            QMessageBox.warning(self, "缺少 API Key", "請先在「📺 字幕與收音」分頁填入 Google AI Studio 免費 API Key！")
            return

        self._save_config()
        self._vod_cancel_event.clear()
        self.vod_start_btn.setEnabled(False)
        self.vod_cancel_btn.setEnabled(True)
        self.vod_export_btn.setEnabled(False)
        self.vod_progress.setValue(2)
        self.vod_status_lbl.setText("啟動預翻流程...")

        src_lang = self.vod_lang_combo.currentData()
        mode = self.vod_mode_combo.currentData()
        whisper_model = self.vod_whisper_combo.currentData()
        force_refresh = self.vod_force_chk.isChecked()
        retranslate_only = self.vod_retranslate_only_chk.isChecked()
        remove_bgm = self.vod_remove_bgm_chk.isChecked()
        ollama_cooldown_sec = 0.35 if (hasattr(self, "vod_ollama_cool_chk") and self.vod_ollama_cool_chk.isChecked()) else 0.0
        filter_game_dialogue = self.vod_game_ocr_chk.isChecked()
        glossary_prompt = self._get_merged_vod_glossary_string()
        self._vod_last_overlay_idx = -1
        self._vod_last_overlay_text = ""
        with self.sync_state.lock:
            self.sync_state.job_video_id = extract_video_id(url) or ""
            self.sync_state.job_status = "running"
            self.sync_state.job_progress = 2
            self.sync_state.job_message = "啟動預翻中..."
            self.sync_state.translated_count = 0
            self.sync_state.total_cues = 0
            self.sync_state.display_mode = self.vod_disp_combo.currentData()
            self.sync_state.bilingual = self.vod_bilingual_chk.isChecked()

        def worker():
            try:
                res = run_vod_pretranslation(
                    url=url,
                    api_key=api_key,
                    source_lang=src_lang,
                    mode=mode,
                    whisper_model=whisper_model,
                    glossary_prompt=glossary_prompt,
                    force_refresh=force_refresh,
                    log_cb=lambda m: self.vod_signals.log.emit(m),
                    progress_cb=lambda p, m: self.vod_signals.progress.emit(p, m),
                    cancel_event=self._vod_cancel_event,
                    partial_update_cb=lambda d: self.vod_signals.partial_update.emit(d),
                    remove_bgm=remove_bgm,
                    retranslate_only=retranslate_only,
                    translator_engine=translator_engine,
                    ollama_model=ollama_model,
                    ollama_cooldown_sec=ollama_cooldown_sec,
                    filter_game_dialogue=filter_game_dialogue,
                )
                self.vod_signals.finished.emit(res)
            except Exception as e:
                _write_file_log(
                    "ERROR",
                    f"[VOD Worker Error] url={url} model={whisper_model} mode={mode} remove_bgm={remove_bgm}\n{traceback.format_exc()}",
                )
                self.vod_signals.error.emit(str(e))

        self._vod_worker_thread = threading.Thread(target=worker, daemon=True)
        self._vod_worker_thread.start()

    def cancel_vod_pretranslate(self):
        self._vod_cancel_event.set()
        self._on_vod_log("正在取消預翻任務...")
        self.vod_cancel_btn.setEnabled(False)

    def _on_vod_partial_update(self, payload: dict):
        cues = payload.get("cues") or []
        vid = payload.get("video_id") or ""
        if not vid or not cues:
            return
        done_cnt = int(payload.get("translated_count") or 0)
        total_cnt = int(payload.get("total_cues") or len(cues))
        with self.sync_state.lock:
            self.sync_state.active_video_id = vid
            self.sync_state.active_cues = cues
            self.sync_state.cues_version += 1
            self.sync_state.translated_count = done_cnt
            self.sync_state.total_cues = total_cnt

    def _on_vod_finished(self, result: dict):
        self._vod_last_result = result
        self._vod_last_overlay_idx = -1
        self._vod_last_overlay_text = ""
        self.vod_start_btn.setEnabled(True)
        self.vod_cancel_btn.setEnabled(False)
        self.vod_export_btn.setEnabled(True)
        cues = result.get("cues", [])
        with self.sync_state.lock:
            self.sync_state.active_video_id = result.get("video_id", "")
            self.sync_state.active_cues = cues
            self.sync_state.cues_version += 1
            self.sync_state.translated_count = len(cues)
            self.sync_state.total_cues = len(cues)
            self.sync_state.job_video_id = ""
            self.sync_state.job_status = "ready"
            self.sync_state.job_progress = 100
            self.sync_state.job_message = f"已就緒（{len(cues)} 句）"
        self.vod_status_lbl.setText(
            f"✅ 完成！《{result.get('title', '')[:32]}》共 {len(result.get('cues', []))} 句，切回瀏覽器播放即享 0 延遲字幕！"
        )

    def _on_vod_error(self, err: str):
        self.vod_start_btn.setEnabled(True)
        self.vod_cancel_btn.setEnabled(False)
        with self.sync_state.lock:
            self.sync_state.job_video_id = ""
            self.sync_state.job_status = "error"
            self.sync_state.job_message = f"失敗：{err[:40]}"
        self.vod_status_lbl.setText(f"⚠️ {err}")
        self._on_vod_log(f"❌ 預翻中止：{err}")

    def _on_browser_sync_tick(self, payload: dict):
        vid = str(payload.get("video_id") or "")
        t = float(payload.get("currentTime") or 0.0)
        paused = bool(payload.get("paused", True))
        title = str(payload.get("title") or "")[:34]
        state_txt = "⏸ 暫停" if paused else "▶ 播放中"
        self.vod_sync_lbl.setText(f"🟢 Chrome 已同步：{title or vid}（{t:.1f}s · {state_txt}）")
        self.vod_sync_lbl.setStyleSheet("color: #34d399; font-size: 11px;")
        if not self.is_running and self.sync_state.job_status != "running":
            self.status_badge.setText("● 影片同步中")
            self.status_badge.setStyleSheet(
                "background: #064e3b; color: #34d399; border: 1px solid #059669; "
                "border-radius: 12px; padding: 3px 10px; font-weight: 700;"
            )

        # Auto-load cached cues if browser switched to a cached video
        with self.sync_state.lock:
            active_vid = self.sync_state.active_video_id
            cues = self.sync_state.active_cues
            dm = self.sync_state.display_mode
        if vid and vid != active_vid:
            cached = load_cached_subtitles(vid)
            if cached and cached.get("cues"):
                with self.sync_state.lock:
                    self.sync_state.active_video_id = vid
                    self.sync_state.active_cues = cached["cues"]
                    self.sync_state.cues_version += 1
                    self.sync_state.translated_count = len(cached["cues"])
                    self.sync_state.total_cues = len(cached["cues"])
                    cues = cached["cues"]
                self._vod_last_result = cached
                self._vod_last_overlay_idx = -1
                self._vod_last_overlay_text = ""
                self.vod_export_btn.setEnabled(True)

        # Drive desktop transparent overlay when enabled & live translation is not running
        if dm in ("desktop_overlay", "both") and cues and not self.is_running:
            idx = -1
            for i, c in enumerate(cues):
                if c["start"] <= t <= c["end"]:
                    idx = i
                    break
            if idx >= 0:
                cue = cues[idx]
                trans_txt = (cue.get("trans") or "").strip()
                orig_txt = (cue.get("orig") or "").strip()
                disp_txt = trans_txt if trans_txt else ("⏳ 翻譯中…" if self.sync_state.job_status == "running" else "")
                if idx != self._vod_last_overlay_idx or disp_txt != self._vod_last_overlay_text:
                    self._vod_last_overlay_idx = idx
                    self._vod_last_overlay_text = disp_txt
                    if disp_txt:
                        if not self.overlay.isVisible():
                            self.overlay.show()
                        self.overlay.push_caption(disp_txt, orig_txt)
            elif self._vod_last_overlay_idx != -1:
                self._vod_last_overlay_idx = -1
                self._vod_last_overlay_text = ""

    def _export_vod_srt(self):
        if not self._vod_last_result or not self._vod_last_result.get("cues"):
            return
        default_name = f"{self._vod_last_result.get('video_id', 'subtitles')}.srt"
        path_str, _ = QFileDialog.getSaveFileName(self, "匯出 SRT 字幕檔", str(BASE_DIR / default_name), "SRT Subtitles (*.srt)")
        if path_str:
            export_to_srt(self._vod_last_result["cues"], Path(path_str), bilingual=self.vod_bilingual_chk.isChecked())
            self._on_vod_log(f"已匯出字幕檔：{path_str}")

    def _run_install_vod_deps(self):
        bat = BASE_DIR / "install_vod_deps.bat"
        if bat.exists() and os.name == "nt":
            os.startfile(str(bat))
        else:
            QMessageBox.information(self, "安裝說明", "請在電腦版資料夾內雙擊 install_vod_deps.bat 安裝 yt-dlp、faster-whisper 與 NVIDIA CUDA 加速套件。")

    def _open_chrome_bridge_folder(self):
        folder = BASE_DIR / "chrome_sync_bridge"
        folder.mkdir(exist_ok=True)
        if os.name == "nt":
            os.startfile(str(folder))

    def _open_vod_cache_folder(self):
        VOD_CACHE_DIR.mkdir(exist_ok=True)
        if os.name == "nt":
            os.startfile(str(VOD_CACHE_DIR))

    # ---------- Tab 4: Screen Region Game Chat Translator ----------
    def _start_scr_region_select(self):
        self.hide()
        QTimer.singleShot(180, self._open_scr_selector)

    def _open_scr_selector(self):
        self._scr_selector = RegionSelectorOverlay()
        self._scr_selector.region_selected.connect(self._on_scr_region_selected)
        self._scr_selector.cancelled.connect(self.show)
        self._scr_selector.show()
        self._scr_selector.activateWindow()

    def _on_scr_region_selected(self, x: int, y: int, w: int, h: int):
        self._scr_region = [x, y, w, h]
        self._scr_prev_thumb = None
        self._scr_recent_lines = []
        self._save_config()
        self.scr_region_lbl.setText(f"已鎖定：({x}, {y}) · {w}×{h} px")
        self.scr_region_lbl.setStyleSheet("color: #34d399; font-size: 11px; font-weight: 600;")
        pix, _, _ = capture_region(x, y, w, h)
        if pix:
            self.scr_preview_lbl.setPixmap(pix.scaled(420, 82, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.show()
        self.activateWindow()
        self._on_scr_log(f"已框選螢幕區域：({x}, {y}) {w}×{h}")

    def _toggle_scr_monitoring(self):
        if self._scr_monitoring:
            self._scr_monitoring = False
            self._scr_timer.stop()
            self.scr_start_btn.setText("▶ 開始監控翻譯")
            self.scr_start_btn.setObjectName("StartBtn")
            self.scr_start_btn.style().unpolish(self.scr_start_btn)
            self.scr_start_btn.style().polish(self.scr_start_btn)
            if not self.is_running:
                self.status_badge.setText("● 未連線")
            self._on_scr_log("已停止螢幕監控。")
            return

        if not self.api_key_input.text().strip():
            QMessageBox.warning(self, "缺少 API Key", "請先在「📺 字幕與收音」分頁填入免費 Google AI Studio API Key！")
            return
        if not self._scr_region:
            QMessageBox.warning(self, "尚未框選區域", "請先點「📐 框選遊戲聊天室區域」！")
            return

        self._save_config()
        self._scr_monitoring = True
        self._scr_prev_thumb = None
        self.scr_start_btn.setText("⏹ 停止監控")
        self.scr_start_btn.setObjectName("StopBtn")
        self.scr_start_btn.style().unpolish(self.scr_start_btn)
        self.scr_start_btn.style().polish(self.scr_start_btn)
        if not self.is_running:
            self.status_badge.setText("● 螢幕翻譯中")
            self.status_badge.setStyleSheet(
                "background: #064e3b; color: #34d399; border: 1px solid #059669; "
                "border-radius: 12px; padding: 3px 10px; font-weight: 700;"
            )
        if not self.overlay.isVisible():
            self.overlay.show()
        self._scr_timer.start(int(self.scr_interval_combo.currentData()))
        self._on_scr_log("🟢 開始監控遊戲聊天室（有新訊息才送翻）")
        self._on_scr_poll_tick()

    def _on_scr_poll_tick(self):
        if not self._scr_monitoring or self._scr_busy or not self._scr_region:
            return
        x, y, w, h = self._scr_region
        pix, jpeg_bytes, thumb = capture_region(x, y, w, h)
        if not jpeg_bytes:
            return
        diff = compute_frame_diff(self._scr_prev_thumb, thumb)
        if self._scr_prev_thumb is not None and diff < float(self.scr_sens_slider.value()):
            return
        self._scr_prev_thumb = thumb
        if pix:
            self.scr_preview_lbl.setPixmap(pix.scaled(420, 82, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self._dispatch_scr_translate(jpeg_bytes, force_all=False)

    def _scr_translate_once(self):
        if not self.api_key_input.text().strip():
            QMessageBox.warning(self, "缺少 API Key", "請先在「📺 字幕與收音」分頁填入免費 Google AI Studio API Key！")
            return
        if not self._scr_region:
            QMessageBox.warning(self, "尚未框選區域", "請先框選螢幕區域！")
            return
        if self._scr_busy:
            return
        x, y, w, h = self._scr_region
        pix, jpeg_bytes, thumb = capture_region(x, y, w, h)
        if not jpeg_bytes:
            return
        self._scr_prev_thumb = thumb
        if pix:
            self.scr_preview_lbl.setPixmap(pix.scaled(420, 82, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        if not self.overlay.isVisible():
            self.overlay.show()
        self._dispatch_scr_translate(jpeg_bytes, force_all=True)

    def _dispatch_scr_translate(self, jpeg_bytes: bytes, force_all: bool):
        api_key = self.api_key_input.text().strip()
        lang_hint = self.scr_lang_combo.currentData() or ""
        glossary_prompt = self._get_merged_glossary_string()
        recent_copy = list(self._scr_recent_lines[-6:])

        def worker():
            self.scr_signals.busy_changed.emit(True)
            try:
                lines = translate_screen_image_sync(
                    api_key=api_key,
                    jpeg_bytes=jpeg_bytes,
                    recent_lines=recent_copy,
                    lang_hint=lang_hint,
                    glossary_prompt=glossary_prompt,
                    force_all=force_all,
                )
                if lines:
                    self.scr_signals.translated.emit(lines)
            except Exception as e:
                self.scr_signals.error.emit(str(e))
            finally:
                self.scr_signals.busy_changed.emit(False)

        threading.Thread(target=worker, daemon=True).start()

    def _on_scr_busy_changed(self, busy: bool):
        self._scr_busy = busy

    def _on_scr_translated(self, lines: list):
        for ln in lines:
            if ln in self._scr_recent_lines[-8:]:
                continue
            self._scr_recent_lines.append(ln)
            if len(self._scr_recent_lines) > 30:
                self._scr_recent_lines = self._scr_recent_lines[-30:]
            self.overlay.push_caption(ln, "🎮 遊戲聊天")
            self._on_scr_log(f"💬 {ln}")

    def _on_scr_error(self, err: str):
        self._on_scr_log(f"⚠️ 視覺翻譯異常：{err[:90]}")

    def _on_scr_log(self, msg: str):
        self.scr_log_view.append(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def _quit_app(self):
        if hasattr(self, "_scr_timer"):
            self._scr_timer.stop()
        self._vod_cancel_event.set()
        if hasattr(self, "sync_bridge"):
            self.sync_bridge.stop()
        self.stop_translation()
        self.stop_speak_interpreter()
        if hasattr(self, 'diag_win'):
            self.diag_win.close()
        self.overlay.close()
        self.tray.hide()
        terminate_shared_pyaudio()
        QApplication.quit()


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LiveCaption.Desktop.Translator.1")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setWindowIcon(create_app_icon())
    app.setQuitOnLastWindowClosed(False)
    win = MainWindow()

    hotkeys = GlobalHotkeyManager(
        on_toggle_mode=win.hotkey_toggle_mode,
        on_toggle_hide=win.toggle_overlay_visibility,
        on_toggle_lock=win.toggle_click_through,
        on_toggle_mic=win.toggle_speak_mic_mute,
    )
    app.installNativeEventFilter(hotkeys)
    hotkeys.register()
    app.aboutToQuit.connect(hotkeys.unregister)

    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    try:
        main()
    except Exception as _fatal_err:
        import traceback
        try:
            (BASE_DIR / "startup_error.log").write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        raise
