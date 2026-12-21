# audio_shared.py - Process-wide singleton PyAudio manager to prevent PortAudio multi-instance crashes on Windows

import threading

try:
    import pyaudiowpatch as pyaudio
except ImportError:
    import pyaudio

PA_LOCK = threading.RLock()
_SHARED_PA = None


def get_shared_pyaudio():
    global _SHARED_PA
    with PA_LOCK:
        if _SHARED_PA is None:
            _SHARED_PA = pyaudio.PyAudio()
        return _SHARED_PA


def terminate_shared_pyaudio():
    global _SHARED_PA
    with PA_LOCK:
        if _SHARED_PA is not None:
            try:
                _SHARED_PA.terminate()
            except Exception:
                pass
            _SHARED_PA = None
