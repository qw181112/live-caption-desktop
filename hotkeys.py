# hotkeys.py - Zero-dependency Windows Global Hotkeys via user32.RegisterHotKey (no admin rights needed)

import ctypes
from ctypes import wintypes
from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000

VK_S = 0x53
VK_H = 0x48
VK_L = 0x4C
VK_M = 0x4D

ID_TOGGLE_MODE = 1001   # Alt + S
ID_TOGGLE_HIDE = 1002   # Alt + H
ID_TOGGLE_LOCK = 1003   # Alt + L
ID_TOGGLE_MIC  = 1004   # Alt + M


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


class GlobalHotkeyManager(QAbstractNativeEventFilter):
    def __init__(self, on_toggle_mode, on_toggle_hide, on_toggle_lock, on_toggle_mic=None):
        super().__init__()
        self.on_toggle_mode = on_toggle_mode
        self.on_toggle_hide = on_toggle_hide
        self.on_toggle_lock = on_toggle_lock
        self.on_toggle_mic = on_toggle_mic
        self._registered = False

    def register(self):
        try:
            u32 = ctypes.windll.user32
            u32.RegisterHotKey(None, ID_TOGGLE_MODE, MOD_ALT | MOD_NOREPEAT, VK_S)
            u32.RegisterHotKey(None, ID_TOGGLE_HIDE, MOD_ALT | MOD_NOREPEAT, VK_H)
            u32.RegisterHotKey(None, ID_TOGGLE_LOCK, MOD_ALT | MOD_NOREPEAT, VK_L)
            u32.RegisterHotKey(None, ID_TOGGLE_MIC, MOD_ALT | MOD_NOREPEAT, VK_M)
            self._registered = True
        except Exception:
            self._registered = False

    def unregister(self):
        if not self._registered:
            return
        try:
            u32 = ctypes.windll.user32
            u32.UnregisterHotKey(None, ID_TOGGLE_MODE)
            u32.UnregisterHotKey(None, ID_TOGGLE_HIDE)
            u32.UnregisterHotKey(None, ID_TOGGLE_LOCK)
            u32.UnregisterHotKey(None, ID_TOGGLE_MIC)
        except Exception:
            pass
        self._registered = False

    def nativeEventFilter(self, eventType, message):
        if eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = _MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    if hk_id == ID_TOGGLE_MODE and self.on_toggle_mode:
                        self.on_toggle_mode()
                        return True, 0
                    if hk_id == ID_TOGGLE_HIDE and self.on_toggle_hide:
                        self.on_toggle_hide()
                        return True, 0
                    if hk_id == ID_TOGGLE_LOCK and self.on_toggle_lock:
                        self.on_toggle_lock()
                        return True, 0
                    if hk_id == ID_TOGGLE_MIC and self.on_toggle_mic:
                        self.on_toggle_mic()
                        return True, 0
            except Exception:
                pass
        return False, 0
