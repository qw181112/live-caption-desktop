# wasapi_exclude_self.py - Windows 10/11 Native WASAPI Process-Exclusion Loopback
# Captures ALL desktop audio while excluding this process's own TTS playback (zero self-echo on single headphones!)

import ctypes
from ctypes import wintypes
import math
import os
import time
import numpy as np

COINIT_MULTITHREADED = 0x0
S_OK = 0
E_NOINTERFACE = -2147467262  # 0x80004002

VT_BLOB = 65
AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE = 1

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2

WAVE_FORMAT_PCM = 1
VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = "VAD\\Process_Loopback"


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, s: str):
        s = s.strip("{}").replace("-", "")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)

    def __eq__(self, other):
        return bytes(self) == bytes(other)


IID_IUnknown = GUID.from_string("00000000-0000-0000-C000-000000000046")
IID_IAgileObject = GUID.from_string("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
IID_IActivateAudioInterfaceCompletionHandler = GUID.from_string("41d949ab-9862-444a-80f6-c261334da5eb")
IID_IAudioClient = GUID.from_string("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = GUID.from_string("C8ADBD64-E71E-48a0-A4DE-185C395CD317")


class AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(ctypes.Structure):
    _fields_ = [
        ("TargetProcessId", wintypes.DWORD),
        ("ProcessLoopbackMode", wintypes.DWORD),
    ]


class AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [
        ("ActivationType", wintypes.DWORD),
        ("ProcessLoopbackParams", AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS),
    ]


class BLOB(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("pBlobData", ctypes.c_void_p),
    ]


class PROPVARIANT_BLOB(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.USHORT),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("blob", BLOB),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


def _com_call(ptr, vtable_index, restype, *argtypes):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    fn = fn_type(vtable[vtable_index])
    return lambda *args: fn(ptr, *args)


def _com_release(ptr):
    if ptr:
        try:
            _com_call(ptr, 2, wintypes.ULONG)()
        except Exception:
            pass


def run_exclude_self_loopback(is_running_fn, on_pcm_chunk, on_vu_update, on_log=None):
    """
    Runs a blocking WASAPI Process-Exclusion loopback capture loop (16kHz 16-bit mono PCM)
    that excludes os.getpid() so our own TTS speech is NEVER captured back!
    Raises RuntimeError if Windows version or COM activation fails (caller falls back to PyAudioWPatch).
    """
    ole32 = ctypes.windll.ole32
    mmdevapi = ctypes.windll.mmdevapi
    kernel32 = ctypes.windll.kernel32

    hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    co_inited = hr_init in (0, 1)  # S_OK or S_FALSE

    event_handle = kernel32.CreateEventW(None, True, False, None)
    if not event_handle:
        if co_inited:
            ole32.CoUninitialize()
        raise RuntimeError("CreateEventW failed")

    # Build COM CompletionHandler object with vtable
    QI_TYPE = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
    ADDREF_TYPE = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
    RELEASE_TYPE = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
    COMPLETED_TYPE = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)

    class HandlerVTable(ctypes.Structure):
        _fields_ = [
            ("QueryInterface", QI_TYPE),
            ("AddRef", ADDREF_TYPE),
            ("Release", RELEASE_TYPE),
            ("ActivateCompleted", COMPLETED_TYPE),
        ]

    class HandlerObj(ctypes.Structure):
        _fields_ = [("lpVtbl", ctypes.POINTER(HandlerVTable))]

    state = {"ref": 1, "hr": -1, "audio_client": None}

    def _qi(this_ptr, riid_ptr, ppv_ptr):
        iid = riid_ptr.contents
        if iid == IID_IUnknown or iid == IID_IActivateAudioInterfaceCompletionHandler or iid == IID_IAgileObject:
            ppv_ptr[0] = this_ptr
            state["ref"] += 1
            return S_OK
        ppv_ptr[0] = None
        return E_NOINTERFACE

    def _addref(this_ptr):
        state["ref"] += 1
        return state["ref"]

    def _release(this_ptr):
        state["ref"] = max(0, state["ref"] - 1)
        return state["ref"]

    def _completed(this_ptr, op_ptr):
        try:
            hr_res = ctypes.c_long(0)
            unk_ptr = ctypes.c_void_p(None)
            get_res = _com_call(
                op_ptr, 3, ctypes.c_long,
                ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_void_p)
            )
            hr = get_res(ctypes.byref(hr_res), ctypes.byref(unk_ptr))
            if hr == S_OK and hr_res.value == S_OK and unk_ptr.value:
                state["hr"] = S_OK
                state["audio_client"] = unk_ptr.value
            else:
                state["hr"] = hr_res.value if hr == S_OK else hr
        finally:
            kernel32.SetEvent(event_handle)
        return S_OK

    vtable = HandlerVTable(
        QI_TYPE(_qi),
        ADDREF_TYPE(_addref),
        RELEASE_TYPE(_release),
        COMPLETED_TYPE(_completed),
    )
    handler = HandlerObj(ctypes.pointer(vtable))

    act_params = AUDIOCLIENT_ACTIVATION_PARAMS()
    act_params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
    act_params.ProcessLoopbackParams.TargetProcessId = os.getpid()
    act_params.ProcessLoopbackParams.ProcessLoopbackMode = PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE

    prop = PROPVARIANT_BLOB()
    prop.vt = VT_BLOB
    prop.blob.cbSize = ctypes.sizeof(act_params)
    prop.blob.pBlobData = ctypes.addressof(act_params)

    op_out = ctypes.c_void_p(None)
    ActivateAudioInterfaceAsync = mmdevapi.ActivateAudioInterfaceAsync
    ActivateAudioInterfaceAsync.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(GUID),
        ctypes.POINTER(PROPVARIANT_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ActivateAudioInterfaceAsync.restype = ctypes.c_long

    audio_client = None
    capture_client = None
    try:
        hr = ActivateAudioInterfaceAsync(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            ctypes.byref(IID_IAudioClient),
            ctypes.byref(prop),
            ctypes.byref(handler),
            ctypes.byref(op_out),
        )
        if hr != S_OK:
            raise RuntimeError(f"ActivateAudioInterfaceAsync failed: 0x{hr & 0xFFFFFFFF:08X}")

        wait_res = kernel32.WaitForSingleObject(event_handle, 5000)
        if wait_res != 0 or state["hr"] != S_OK or not state["audio_client"]:
            raise RuntimeError(f"Process loopback activation failed: 0x{state['hr'] & 0xFFFFFFFF:08X}")

        audio_client = state["audio_client"]

        # Request 16kHz 16-bit mono PCM directly via WASAPI auto-converter
        wfx = WAVEFORMATEX()
        wfx.wFormatTag = WAVE_FORMAT_PCM
        wfx.nChannels = 1
        wfx.nSamplesPerSec = 16000
        wfx.wBitsPerSample = 16
        wfx.nBlockAlign = 2
        wfx.nAvgBytesPerSec = 32000
        wfx.cbSize = 0

        flags = (
            AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        )
        initialize_fn = _com_call(
            audio_client, 3, ctypes.c_long,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong,
            ctypes.POINTER(WAVEFORMATEX), ctypes.c_void_p
        )
        # 200ms buffer (2,000,000 * 100ns)
        hr = initialize_fn(AUDCLNT_SHAREMODE_SHARED, flags, 2_000_000, 0, ctypes.byref(wfx), None)
        if hr != S_OK:
            raise RuntimeError(f"IAudioClient.Initialize failed: 0x{hr & 0xFFFFFFFF:08X}")

        get_service = _com_call(
            audio_client, 14, ctypes.c_long,
            ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
        )
        cap_ptr = ctypes.c_void_p(None)
        hr = get_service(ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap_ptr))
        if hr != S_OK or not cap_ptr.value:
            raise RuntimeError(f"IAudioClient.GetService failed: 0x{hr & 0xFFFFFFFF:08X}")
        capture_client = cap_ptr.value

        start_fn = _com_call(audio_client, 10, ctypes.c_long)
        hr = start_fn()
        if hr != S_OK:
            raise RuntimeError(f"IAudioClient.Start failed: 0x{hr & 0xFFFFFFFF:08X}")

        if on_log:
            on_log("INFO", f"已啟用 Windows 11 原生「排除自身語音防回音」內錄 (PID={os.getpid()})")

        get_next_pkt = _com_call(capture_client, 5, ctypes.c_long, ctypes.POINTER(wintypes.UINT))
        get_buf = _com_call(
            capture_client, 3, ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        rel_buf = _com_call(capture_client, 4, ctypes.c_long, wintypes.UINT)

        chunk_target_bytes = 3200  # 100ms at 16kHz 16-bit mono = 1600 samples = 3200 bytes
        accum = bytearray()

        while is_running_fn():
            pkt_frames = wintypes.UINT(0)
            hr = get_next_pkt(ctypes.byref(pkt_frames))
            if hr != S_OK:
                break
            if pkt_frames.value == 0:
                time.sleep(0.015)
                continue

            while pkt_frames.value > 0 and is_running_fn():
                data_ptr = ctypes.c_void_p(None)
                num_frames = wintypes.UINT(0)
                buf_flags = wintypes.DWORD(0)
                hr = get_buf(ctypes.byref(data_ptr), ctypes.byref(num_frames), ctypes.byref(buf_flags), None, None)
                if hr != S_OK:
                    break
                n_bytes = num_frames.value * 2
                if n_bytes > 0:
                    if (buf_flags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                        accum.extend(b"\x00" * n_bytes)
                    else:
                        accum.extend(ctypes.string_at(data_ptr.value, n_bytes))
                rel_buf(num_frames.value)

                while len(accum) >= chunk_target_bytes:
                    pcm_bytes = bytes(accum[:chunk_target_bytes])
                    del accum[:chunk_target_bytes]

                    arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
                    peak = float(np.max(np.abs(arr))) if arr.size > 0 else 0.0
                    pct = min(100, int(round(peak * 180)))
                    db = max(-60, int(round(20.0 * math.log10(peak)))) if peak > 0.0001 else -60
                    db_text = "靜音" if db <= -60 else f"{db}dB"
                    if on_vu_update:
                        on_vu_update(pct, db_text)
                    if on_pcm_chunk:
                        on_pcm_chunk(pcm_bytes)

                get_next_pkt(ctypes.byref(pkt_frames))
    finally:
        if audio_client:
            try:
                _com_call(audio_client, 11, ctypes.c_long)()  # Stop
            except Exception:
                pass
        _com_release(capture_client)
        _com_release(audio_client)
        _com_release(op_out.value)
        kernel32.CloseHandle(event_handle)
        if co_inited:
            ole32.CoUninitialize()
