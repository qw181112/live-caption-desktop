# audio_capture.py - Windows WASAPI Loopback & Microphone 16kHz PCM Capture with Vocal Enhancement & Soft AGC

import math
import threading
import os
import time
import numpy as np

from audio_shared import pyaudio, PA_LOCK, get_shared_pyaudio


class AudioCaptureEngine:
    def __init__(self, on_pcm_chunk, on_vu_update, on_error=None, on_log=None):
        """
        on_pcm_chunk(pcm_bytes: bytes): called every ~100ms with 16kHz 16-bit mono PCM bytes
        on_vu_update(pct: int, db_text: str): called ~10Hz
        on_error(msg: str): called on device error
        """
        self.on_pcm_chunk = on_pcm_chunk
        self.on_vu_update = on_vu_update
        self.on_error = on_error
        self.on_log = on_log

        self._pa = None
        self._stream = None
        self._running = False
        self._thread = None

        self.vocal_enhance = True
        self._hp_prev_x = 0.0
        self._hp_prev_y = 0.0
        self._agc_gain = 1.0

    @staticmethod
    def list_devices():
        """Return (loopback_devices, mic_devices), each item: {'index': int, 'name': str, 'is_default': bool}"""
        loopbacks = []
        mics = []
        with PA_LOCK:
            pa = get_shared_pyaudio()
            default_speaker_name = ""
            try:
                wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                default_out = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
                default_speaker_name = default_out.get("name", "")
            except Exception:
                pass

            default_in_idx = -1
            try:
                default_in_idx = pa.get_default_input_device_info().get("index", -1)
            except Exception:
                pass

            for i in range(pa.get_device_count()):
                dev = pa.get_device_info_by_index(i)
                name = dev.get("name", f"Device {i}")
                if dev.get("isLoopbackDevice", False):
                    is_def = bool(default_speaker_name and default_speaker_name in name)
                    loopbacks.append({"index": i, "name": name, "is_default": is_def})
                elif dev.get("maxInputChannels", 0) > 0:
                    mics.append({"index": i, "name": name, "is_default": (i == default_in_idx)})
        return loopbacks, mics

    def start(self, device_index=None, use_loopback=True, vocal_enhance=True):
        self.stop()
        self.vocal_enhance = vocal_enhance
        self._hp_prev_x = 0.0
        self._hp_prev_y = 0.0
        self._agc_gain = 1.0
        self._running = True
        self._thread = threading.Thread(
            target=self._capture_loop,
            args=(device_index, use_loopback),
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        self._running = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _apply_vocal_enhance(self, mono: np.ndarray, sample_rate: int) -> np.ndarray:
        """Lightweight 120Hz high-pass filter (removes game explosions/rumble) + gentle RMS AGC."""
        if mono.size == 0:
            return mono
        # 1st-order high-pass filter (~120Hz cutoff)
        rc = 1.0 / (2.0 * math.pi * 120.0)
        dt = 1.0 / float(sample_rate)
        alpha = rc / (rc + dt)

        # Vectorized approximation for fast chunk processing
        out = np.empty_like(mono)
        px = self._hp_prev_x
        py = self._hp_prev_y
        # Simple pre-emphasis / HPF loop is fast for ~1600-4800 samples, or use diff filter
        # Using exact vectorized difference: y[n] = alpha*(y[n-1] + x[n] - x[n-1])
        # Compute at 16kHz (only 1600 samples per 100ms!) so loop takes <0.3ms
        diff = np.empty_like(mono)
        diff[0] = mono[0] - px
        diff[1:] = mono[1:] - mono[:-1]
        for i in range(len(mono)):
            py = alpha * (py + diff[i])
            out[i] = py
        self._hp_prev_x = float(mono[-1])
        self._hp_prev_y = float(py)

        # Soft AGC: bring quiet speech closer to target RMS 0.12 without amplifying pure noise
        rms = float(np.sqrt(np.mean(out * out)) + 1e-8)
        if rms > 0.008:
            target_gain = min(3.0, max(0.5, 0.12 / rms))
            self._agc_gain = 0.85 * self._agc_gain + 0.15 * target_gain
        else:
            self._agc_gain = 0.95 * self._agc_gain + 0.05 * 1.0

        enhanced = np.clip(out * self._agc_gain, -0.98, 0.98)
        return enhanced

    def _resample_to_16k(self, mono: np.ndarray, src_rate: int) -> np.ndarray:
        if src_rate == 16000 or mono.size == 0:
            return mono
        # Fast exact anti-aliased box-averaging for common 48kHz / 96kHz -> 16kHz
        if src_rate > 16000 and src_rate % 16000 == 0:
            factor = src_rate // 16000
            usable = (len(mono) // factor) * factor
            if usable > 0:
                return mono[:usable].reshape(-1, factor).mean(axis=1).astype(np.float32)
        # For 44.1kHz or other rates: apply 3-tap low-pass anti-alias filter before interpolating
        if src_rate > 16000 and len(mono) >= 3:
            kernel = np.array([0.25, 0.5, 0.25], dtype=np.float32)
            mono = np.convolve(mono, kernel, mode="same")
        dst_len = max(1, int(round(len(mono) * 16000.0 / float(src_rate))))
        x_old = np.linspace(0.0, 1.0, num=len(mono), endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
        return np.interp(x_new, x_old, mono).astype(np.float32)

    def _capture_loop(self, device_index, use_loopback):
        # On Windows 10/11 when capturing default system audio, try native Process-Exclusion Loopback first
        # so our own TTS Chinese voice playback is NEVER captured back (zero echo loop on single headphones!)
        if use_loopback and device_index is None and os.name == "nt":
            try:
                from wasapi_exclude_self import run_exclude_self_loopback
                run_exclude_self_loopback(
                    is_running_fn=lambda: self._running,
                    on_pcm_chunk=self.on_pcm_chunk,
                    on_vu_update=self.on_vu_update,
                    on_log=self.on_log,
                )
                return
            except Exception as ex_err:
                if self.on_log:
                    self.on_log("WARN", f"原生排除自身回音內錄無法啟用，自動退回標準系統內錄：{ex_err}")

        stream = None
        try:
            with PA_LOCK:
                pa = get_shared_pyaudio()
                if device_index is None:
                    if use_loopback:
                        wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                        default_speakers = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
                        if not default_speakers.get("isLoopbackDevice", False):
                            for loopback in pa.get_loopback_device_info_generator():
                                if default_speakers["name"] in loopback["name"]:
                                    dev_info = loopback
                                    break
                            else:
                                raise RuntimeError("找不到預設喇叭的 WASAPI 系統內錄裝置。")
                        else:
                            dev_info = default_speakers
                    else:
                        dev_info = pa.get_default_input_device_info()
                else:
                    dev_info = pa.get_device_info_by_index(int(device_index))

                src_rate = int(dev_info.get("defaultSampleRate", 48000))
                channels = max(1, min(2, int(dev_info.get("maxInputChannels", 2))))
                frames_per_100ms = max(256, int(round(src_rate * 0.1)))

                def _callback(in_data, frame_count, time_info, status):
                    if not self._running:
                        return (None, pyaudio.paComplete)
                    try:
                        samples = np.frombuffer(in_data, dtype=np.float32)
                        if channels > 1:
                            samples = samples.reshape(-1, channels).mean(axis=1)

                        peak = float(np.max(np.abs(samples))) if samples.size > 0 else 0.0
                        pct = min(100, int(round(peak * 180)))
                        db = max(-60, int(round(20.0 * math.log10(peak)))) if peak > 0.0001 else -60
                        db_text = "靜音" if db <= -60 else f"{db}dB"
                        if self.on_vu_update:
                            self.on_vu_update(pct, db_text)

                        mono_16k = self._resample_to_16k(samples, src_rate)
                        if self.vocal_enhance:
                            mono_16k = self._apply_vocal_enhance(mono_16k, 16000)

                        pcm16 = (np.clip(mono_16k, -1.0, 1.0) * 32767.0).astype(np.int16)
                        if self.on_pcm_chunk and pcm16.size > 0:
                            self.on_pcm_chunk(pcm16.tobytes())
                    except Exception:
                        pass
                    return (None, pyaudio.paContinue)

                stream = pa.open(
                    format=pyaudio.paFloat32,
                    channels=channels,
                    rate=src_rate,
                    input=True,
                    input_device_index=int(dev_info["index"]),
                    frames_per_buffer=frames_per_100ms,
                    stream_callback=_callback,
                )
                self._stream = stream
                stream.start_stream()

            while self._running and stream.is_active():
                time.sleep(0.05)

        except Exception as e:
            if self._running and self.on_error:
                self.on_error(f"音訊擷取失敗：{e}")
        finally:
            self._running = False
            if stream is not None:
                with PA_LOCK:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                self._stream = None
