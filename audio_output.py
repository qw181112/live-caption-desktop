# audio_output.py - Thread-safe 24kHz PCM player with automatic native device sample-rate & channel conversion

import queue
import threading
import numpy as np

from audio_shared import pyaudio, PA_LOCK, get_shared_pyaudio


class AudioOutputPlayer:
    """Plays 24kHz 16-bit mono PCM audio chunks to any Windows output device at its native sample rate."""

    def __init__(self, sample_rate: int = 24000):
        self.src_sample_rate = sample_rate
        self.volume = 0.9
        self._running = False
        self._queue = queue.Queue(maxsize=120)
        self._thread = None
        self._device_index = None

    @staticmethod
    def list_output_devices():
        outputs = []
        with PA_LOCK:
            pa = get_shared_pyaudio()
            default_idx = -1
            try:
                wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                default_idx = int(wasapi_info.get("defaultOutputDevice", -1))
            except Exception:
                try:
                    default_idx = int(pa.get_default_output_device_info().get("index", -1))
                except Exception:
                    pass

            for i in range(pa.get_device_count()):
                dev = pa.get_device_info_by_index(i)
                if dev.get("maxOutputChannels", 0) > 0 and not dev.get("isLoopbackDevice", False):
                    name = dev.get("name", f"Output {i}")
                    low = name.lower()
                    is_vb = ("cable input" in low) or ("vb-audio" in low) or ("virtual" in low)
                    outputs.append({
                        "index": i,
                        "name": name,
                        "is_default": (i == default_idx),
                        "is_vbcable": is_vb,
                    })
        return outputs

    def start(self, device_index=None, volume: float = 0.9):
        self.stop()
        self._device_index = device_index
        self.volume = max(0.0, min(1.5, float(volume)))
        self._running = True
        self._clear_queue()
        self._thread = threading.Thread(target=self._play_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        self._clear_queue()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def set_volume(self, volume: float):
        self.volume = max(0.0, min(1.5, float(volume)))

    def enqueue_pcm(self, pcm24k_bytes: bytes):
        if not self._running or not pcm24k_bytes:
            return
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self._queue.put_nowait(pcm24k_bytes)
        except queue.Full:
            pass

    def _clear_queue(self):
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _convert_pcm(self, pcm24k_bytes: bytes, dst_rate: int, dst_channels: int) -> bytes:
        arr = np.frombuffer(pcm24k_bytes, dtype=np.int16).astype(np.float32)
        if arr.size == 0:
            return b""
        if abs(self.volume - 1.0) > 0.02:
            arr = arr * self.volume
        if dst_rate != self.src_sample_rate:
            dst_len = max(1, int(round(arr.size * float(dst_rate) / float(self.src_sample_rate))))
            x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
            arr = np.interp(x_new, x_old, arr)
        pcm16 = np.clip(arr, -32768.0, 32767.0).astype(np.int16)
        if dst_channels >= 2:
            pcm16 = np.repeat(pcm16[:, None], dst_channels, axis=1).reshape(-1)
        return pcm16.tobytes()

    def _play_loop(self):
        stream = None
        dst_rate = 48000
        dst_channels = 2
        try:
            with PA_LOCK:
                pa = get_shared_pyaudio()
                if self._device_index is not None:
                    dev_info = pa.get_device_info_by_index(int(self._device_index))
                else:
                    try:
                        wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                        dev_info = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
                    except Exception:
                        dev_info = pa.get_default_output_device_info()

                dst_rate = int(dev_info.get("defaultSampleRate", 48000))
                dst_channels = 2 if int(dev_info.get("maxOutputChannels", 2)) >= 2 else 1
                stream = pa.open(
                    format=pyaudio.paInt16,
                    channels=dst_channels,
                    rate=dst_rate,
                    output=True,
                    output_device_index=int(dev_info["index"]),
                    frames_per_buffer=2048,
                )

            while self._running:
                try:
                    chunk = self._queue.get(timeout=0.15)
                except queue.Empty:
                    continue
                if chunk is None or not self._running:
                    break
                out_bytes = self._convert_pcm(chunk, dst_rate, dst_channels)
                if out_bytes:
                    stream.write(out_bytes)
        except Exception:
            pass
        finally:
            if stream is not None:
                with PA_LOCK:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
