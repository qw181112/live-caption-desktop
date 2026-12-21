# overlay_window.py - OS-level transparent, always-on-top, mouse click-through subtitle overlay
# Supports:
#   1. 'chat'  -> Scrolling livestream/speech translation feed (30s TTL auto-expire, optional Windows Snap window)
#   2. 'movie' -> Borderless 100% transparent bottom movie subtitle (4s silent auto-fadeout)

import ctypes
from PySide6.QtCore import Qt, QTimer, QPoint
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QGuiApplication
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QFrame,
    QScrollArea,
    QSizePolicy,
    QGraphicsDropShadowEffect,
)

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010


class OutlinedLabel(QLabel):
    """High-contrast outlined text for transparent movie subtitles."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignCenter)
        self.setWordWrap(True)
        self._text_color = QColor("#fde047")
        self._outline_color = QColor("#000000")

    def setColors(self, text_hex: str, outline_hex: str = "#000000"):
        self._text_color = QColor(text_hex)
        self._outline_color = QColor(outline_hex)
        self.update()

    def paintEvent(self, event):
        txt = self.text()
        if not txt:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setFont(self.font())

        rect = self.contentsRect()
        flags = Qt.AlignCenter | Qt.TextWordWrap

        # Draw 8-direction bold black outline for crystal readability on any bright movie frame
        painter.setPen(QPen(self._outline_color))
        for dx, dy in [(-2, 0), (2, 0), (0, -2), (0, 2), (-2, -2), (2, -2), (-2, 2), (2, 2)]:
            painter.drawText(rect.translated(dx, dy), flags, txt)

        painter.setPen(QPen(self._text_color))
        painter.drawText(rect, flags, txt)


class ChatCard(QFrame):
    def __init__(self, translated: str, source: str, bilingual: bool, font_size: int, is_latest: bool = True):
        super().__init__()
        self._font_size = font_size
        self.setObjectName("ChatCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(11, 7, 11, 7)
        layout.setSpacing(3)

        self.src_label = None
        if bilingual and source:
            self.src_label = QLabel(source)
            self.src_label.setWordWrap(True)
            self.src_label.setStyleSheet(
                f"color: #94a3b8; font-size: {max(11, int(font_size * 0.72))}px; background: transparent;"
            )
            layout.addWidget(self.src_label)

        self.trans_label = QLabel(translated)
        self.trans_label.setWordWrap(True)
        shadow = QGraphicsDropShadowEffect(self.trans_label)
        shadow.setBlurRadius(6)
        shadow.setOffset(1, 1)
        shadow.setColor(QColor(0, 0, 0, 230))
        self.trans_label.setGraphicsEffect(shadow)
        layout.addWidget(self.trans_label)

        self.set_latest(is_latest)

    def set_latest(self, is_latest: bool):
        if is_latest:
            self.setStyleSheet(
                "QFrame#ChatCard { background-color: rgba(253, 224, 71, 22); "
                "border-left: 3px solid #fde047; border-radius: 8px; }"
            )
            self.trans_label.setStyleSheet(
                f"color: #fde047; font-size: {self._font_size}px; font-weight: 700; background: transparent;"
            )
        else:
            self.setStyleSheet(
                "QFrame#ChatCard { background-color: rgba(255, 255, 255, 11); "
                "border-left: 3px solid transparent; border-radius: 8px; }"
            )
            self.trans_label.setStyleSheet(
                f"color: rgba(241, 245, 249, 185); font-size: {self._font_size}px; font-weight: 600; background: transparent;"
            )

    def update_font_size(self, font_size: int, is_latest: bool):
        self._font_size = font_size
        if self.src_label:
            self.src_label.setStyleSheet(
                f"color: #94a3b8; font-size: {max(11, int(font_size * 0.72))}px; background: transparent;"
            )
        self.set_latest(is_latest)


class SubtitleOverlayWindow(QWidget):
    MAX_CHAT_ITEMS = 14

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Live Caption 透明翻譯字幕")

        self.mode = "chat"            # 'chat' | 'movie'
        self.snap_window = False      # When True in chat mode, uses normal OS frame for Windows Snap
        self.click_through = False
        self.bilingual = False
        self.font_size = 19
        self.movie_font_size = 28
        self.box_width = 400
        self.bg_opacity = 50          # 0..85
        self.chat_ttl_sec = 30
        self._drag_pos = None
        self._chat_cards = []

        self._saved_positions = {"chat": None, "movie": None}

        # Outer layout
        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(0, 0, 0, 0)

        # ---- Container 1: Scrolling Chat Mode ----
        self.chat_container = QFrame()
        self.chat_container.setObjectName("ChatContainer")
        chat_v = QVBoxLayout(self.chat_container)
        chat_v.setContentsMargins(10, 8, 10, 10)
        chat_v.setSpacing(6)

        header_row = QHBoxLayout()
        self.chat_title = QLabel("💬 即時翻譯滾動紀錄 (拖曳可移動 · Alt+L 穿透)")
        self.chat_title.setStyleSheet("color: #67e8f9; font-size: 11px; font-weight: 700; background: transparent;")
        self.chat_ttl_lbl = QLabel("留 30s")
        self.chat_ttl_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; background: transparent;")
        header_row.addWidget(self.chat_title)
        header_row.addStretch(1)
        header_row.addWidget(self.chat_ttl_lbl)
        chat_v.addLayout(header_row)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setStyleSheet("background: transparent;")

        self.feed_widget = QWidget()
        self.feed_widget.setStyleSheet("background: transparent;")
        self.feed_layout = QVBoxLayout(self.feed_widget)
        self.feed_layout.setContentsMargins(0, 0, 0, 0)
        self.feed_layout.setSpacing(6)
        self.feed_layout.addStretch(1)

        self.scroll_area.setWidget(self.feed_widget)
        chat_v.addWidget(self.scroll_area, 1)

        self.chat_live_label = QLabel("")
        self.chat_live_label.setWordWrap(True)
        self.chat_live_label.hide()
        chat_v.addWidget(self.chat_live_label)

        self._root_layout.addWidget(self.chat_container)

        # ---- Container 2: Bottom Movie Subtitle Mode ----
        self.movie_container = QFrame()
        self.movie_container.setObjectName("MovieContainer")
        movie_v = QVBoxLayout(self.movie_container)
        movie_v.setContentsMargins(20, 10, 20, 10)
        movie_v.setSpacing(4)

        self.movie_src_label = OutlinedLabel("")
        self.movie_src_label.setColors("#e2e8f0", "#000000")
        self.movie_src_label.hide()

        self.movie_trans_label = OutlinedLabel("🎬 電影透明字幕就緒（Alt+S 切滾動模式）")
        self.movie_trans_label.setColors("#fde047", "#000000")

        movie_v.addWidget(self.movie_src_label)
        movie_v.addWidget(self.movie_trans_label)
        self._root_layout.addWidget(self.movie_container)

        # Auto-fade timer for Movie mode
        self._movie_fade_timer = QTimer(self)
        self._movie_fade_timer.setSingleShot(True)
        self._movie_fade_timer.timeout.connect(self._fade_movie_subtitle)

        # Topmost watchdog (keeps overlay above PotPlayer / fullscreen video without stealing focus)
        self._topmost_timer = QTimer(self)
        self._topmost_timer.timeout.connect(self._ensure_topmost)
        self._topmost_timer.start(800)

        self._apply_window_flags()
        self.apply_settings()
        self.reset_position()

    def _apply_window_flags(self):
        was_visible = self.isVisible()
        if self.mode == "chat" and self.snap_window:
            # Standard OS window frame so Windows Snap Layouts work natively!
            self.setAttribute(Qt.WA_TranslucentBackground, False)
            self.setWindowFlags(Qt.Window | Qt.WindowStaysOnTopHint)
            self.setStyleSheet("background-color: #070b14;")
        else:
            flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
            if self.click_through:
                flags |= Qt.WindowTransparentForInput
            self.setWindowFlags(flags)
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setStyleSheet("background: transparent;")

        if was_visible:
            self.show()
            self._apply_win32_click_through()

    def _ensure_topmost(self):
        if not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            )
        except Exception:
            pass

    def _apply_win32_click_through(self):
        if self.mode == "chat" and self.snap_window:
            return
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if self.click_through:
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT)
            else:
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, (ex_style | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT)
        except Exception:
            pass

    def set_mode(self, mode: str, snap_window: bool = None):
        self._saved_positions[self.mode] = self.pos()
        self.mode = mode
        if snap_window is not None:
            self.snap_window = snap_window
        self._apply_window_flags()
        self.apply_settings()
        saved = self._saved_positions.get(self.mode)
        if saved is not None:
            self.move(saved)
        else:
            self.reset_position()

    def set_click_through(self, enabled: bool):
        self.click_through = enabled
        self._apply_window_flags()
        self._apply_win32_click_through()
        self.apply_settings()

    def apply_settings(self):
        is_chat = self.mode == "chat"
        self.chat_container.setVisible(is_chat)
        self.movie_container.setVisible(not is_chat)

        alpha = int(round(255 * (self.bg_opacity / 100.0)))
        if is_chat:
            bg_alpha = max(230, alpha) if self.snap_window else alpha
            border_css = "1px solid rgba(255, 255, 255, 28)" if bg_alpha > 0 else "none"
            self.chat_container.setStyleSheet(
                f"QFrame#ChatContainer {{ background-color: rgba(8, 12, 22, {bg_alpha}); "
                f"border: {border_css}; border-radius: {0 if self.snap_window else 12}px; }}"
            )
            self.chat_ttl_lbl.setText(f"留 {self.chat_ttl_sec}s" + (" · 已鎖定穿透" if self.click_through else ""))
            if not self.snap_window:
                self.setFixedWidth(self.box_width)
                self.setMinimumHeight(380)
                self.setMaximumHeight(680)
            else:
                self.setMinimumSize(280, 320)
                self.setMaximumSize(16777215, 16777215)

            for i, card in enumerate(self._chat_cards):
                card.update_font_size(self.font_size, is_latest=(i == len(self._chat_cards) - 1))
            self.chat_live_label.setStyleSheet(
                f"color: #fde68a; font-size: {max(14, self.font_size - 1)}px; font-weight: 600; "
                "background: rgba(253, 230, 138, 16); border-left: 2px solid #fbbf24; "
                "border-radius: 6px; padding: 5px 9px;"
            )
        else:
            # Movie mode: 100% transparent by default (or subtle dim if user raises bg_opacity)
            movie_alpha = 0 if self.bg_opacity <= 45 else int(alpha * 0.65)
            self.movie_container.setStyleSheet(
                f"QFrame#MovieContainer {{ background-color: rgba(6, 9, 19, {movie_alpha}); border-radius: 12px; }}"
            )
            screen = QGuiApplication.primaryScreen().availableGeometry()
            target_w = min(960, int(screen.width() * 0.78))
            self.setFixedWidth(target_w)
            self.setMinimumHeight(90)
            self.setMaximumHeight(220)

            f_main = QFont("Noto Sans TC", self.movie_font_size, QFont.Bold)
            self.movie_trans_label.setFont(f_main)
            f_src = QFont("Noto Sans TC", max(13, int(self.movie_font_size * 0.56)), QFont.DemiBold)
            self.movie_src_label.setFont(f_src)

    def reset_position(self):
        screen = QGuiApplication.primaryScreen().availableGeometry()
        if self.mode == "chat":
            if not self.snap_window:
                self.resize(self.box_width, min(580, int(screen.height() * 0.65)))
            x = screen.right() - self.width() - 24
            y = screen.top() + 80
            self.move(x, y)
        else:
            self.adjustSize()
            x = screen.left() + (screen.width() - self.width()) // 2
            y = screen.bottom() - self.height() - 56
            self.move(x, y)
        self._saved_positions[self.mode] = self.pos()

    def push_caption(self, translated: str, source: str = ""):
        if not translated:
            return
        # Update Movie mode label
        if self.bilingual and source:
            self.movie_src_label.setText(source)
            self.movie_src_label.show()
        else:
            self.movie_src_label.hide()
        self.movie_trans_label.setText(translated)
        self.movie_container.setVisible(self.mode == "movie")
        if self.mode == "movie":
            self.setWindowOpacity(1.0)
            self._movie_fade_timer.start(4500)

        # Append to Scrolling Chat feed
        for card in self._chat_cards:
            card.set_latest(False)

        new_card = ChatCard(translated, source, self.bilingual, self.font_size, is_latest=True)
        self.feed_layout.addWidget(new_card)
        self._chat_cards.append(new_card)

        while len(self._chat_cards) > self.MAX_CHAT_ITEMS:
            oldest = self._chat_cards.pop(0)
            self.feed_layout.removeWidget(oldest)
            oldest.deleteLater()

        QTimer.singleShot(20, self._scroll_to_bottom)

        # Schedule TTL expiration (e.g. 30s)
        ttl_ms = max(5, int(self.chat_ttl_sec)) * 1000
        QTimer.singleShot(ttl_ms, lambda c=new_card: self._expire_card(c))

    def _scroll_to_bottom(self):
        sb = self.scroll_area.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _expire_card(self, card: ChatCard):
        if card in self._chat_cards:
            self._chat_cards.remove(card)
            self.feed_layout.removeWidget(card)
            card.deleteLater()

    def _fade_movie_subtitle(self):
        if self.mode == "movie":
            self.movie_trans_label.setText("")
            self.movie_src_label.hide()

    def update_interim(self, text: str):
        clean = (text or "").strip()
        if clean:
            self.chat_live_label.setText(f"▸ {clean}")
            self.chat_live_label.show()
            if self.mode == "movie":
                self.movie_trans_label.setText(clean)
                self._movie_fade_timer.start(4500)
        else:
            self.chat_live_label.setText("")
            self.chat_live_label.hide()

    def clear_captions(self):
        for card in self._chat_cards:
            self.feed_layout.removeWidget(card)
            card.deleteLater()
        self._chat_cards.clear()
        self.chat_live_label.setText("")
        self.chat_live_label.hide()
        self.movie_trans_label.setText("")
        self.movie_src_label.hide()

    # Dragging when frameless & unlocked
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and not (self.mode == "chat" and self.snap_window):
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and event.buttons() == Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag_pos is not None:
            self._drag_pos = None
            self._saved_positions[self.mode] = self.pos()
            event.accept()
