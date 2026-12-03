"""Direct audio playback and real-time FFT spectrum engine using miniaudio + numpy."""

from __future__ import annotations

import array
import collections
import os
import tempfile
import threading
import time
from typing import Callable, Optional

import miniaudio
import numpy as np
import requests


SAMPLE_RATE = 44100
CHANNELS = 2
FFT_SIZE = 2048


class _HttpStreamSource(miniaudio.StreamableSource):
    """StreamableSource backed by a chunked HTTP response for live radio."""

    def __init__(self, url: str) -> None:
        self._url = url
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._closed = False
        self._error: Optional[Exception] = None
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        try:
            headers = {"User-Agent": "ym-cli/0.2.0"}
            with requests.get(self._url, stream=True, timeout=15, headers=headers) as resp:
                resp.raise_for_status()
                for chunk in resp.iter_content(chunk_size=8192):
                    if self._closed:
                        break
                    if chunk:
                        with self._cond:
                            # Cap buffer at ~512 KB to avoid unbounded memory growth
                            if len(self._buf) > 512 * 1024:
                                del self._buf[: len(self._buf) - 256 * 1024]
                            self._buf.extend(chunk)
                            self._cond.notify_all()
        except Exception as exc:
            with self._cond:
                self._error = exc
                self._closed = True
                self._cond.notify_all()

    def read(self, num_bytes: int) -> bytes:
        with self._cond:
            deadline = time.monotonic() + 8.0
            while len(self._buf) == 0 and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b""
                self._cond.wait(timeout=remaining)
            if len(self._buf) == 0:
                return b""
            n = min(num_bytes, len(self._buf))
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class AudioEngine:
    """Thread-safe audio player with seeking, crossfade, volume, and live FFT spectrum."""

    def __init__(
        self,
        on_track_end: Optional[Callable[[], None]] = None,
        crossfade_sec: float = 3.0,
    ) -> None:
        self._on_track_end = on_track_end
        self._crossfade_sec = max(0.0, float(crossfade_sec))
        self._lock = threading.RLock()
        self._stream_lock = threading.Lock()
        self._device: Optional[miniaudio.PlaybackDevice] = None
        self._stream_gen = None
        self._fade_out_gen = None
        self._fade_out_total = 0
        self._fade_out_pos = 0
        self._fade_in_total = 0
        self._fade_in_pos = 0
        self._http_source: Optional[_HttpStreamSource] = None
        self._current_file: Optional[str] = None
        self._temp_files: list[str] = []

        self._is_playing = False
        self._is_paused = False
        self._is_live = False
        self._volume = 0.80
        self._duration = 0.0
        self._total_frames = 0
        self._played_frames = 0
        self._end_notified = False
        self._auto_crossfade_active = False

        # FFT state
        self._fft_ring = np.zeros(FFT_SIZE, dtype=np.float32)
        self._fft_window = np.hanning(FFT_SIZE).astype(np.float32)
        self._prev_bars: Optional[np.ndarray] = None
        self._band_slices: dict[int, list[tuple[int, int]]] = {}

    @property
    def is_playing(self) -> bool:
        return self._is_playing

    @property
    def is_paused(self) -> bool:
        return self._is_paused

    @property
    def is_live(self) -> bool:
        return self._is_live

    @property
    def volume(self) -> float:
        return self._volume

    @property
    def position(self) -> float:
        if self._is_live:
            return self._played_frames / SAMPLE_RATE
        return min(self._played_frames / SAMPLE_RATE, self._duration) if self._duration > 0 else 0.0

    @property
    def duration(self) -> float:
        return self._duration

    def set_volume(self, vol: float) -> None:
        self._volume = max(0.0, min(1.0, vol))

    def change_volume(self, delta: float) -> float:
        self.set_volume(self._volume + delta)
        return self._volume

    def _close_gen(self, gen) -> None:
        if gen is not None:
            try:
                gen.close()
            except Exception:
                pass

    def _stop_device_locked(self) -> None:
        if self._device is not None:
            try:
                self._device.close()
            except Exception:
                pass
            self._device = None
        with self._stream_lock:
            self._close_gen(self._stream_gen)
            self._stream_gen = None
            self._close_gen(self._fade_out_gen)
            self._fade_out_gen = None
            self._fade_out_total = 0
            self._fade_out_pos = 0
            self._fade_in_total = 0
            self._fade_in_pos = 0
        if self._http_source is not None:
            try:
                self._http_source.close()
            except Exception:
                pass
            self._http_source = None
        self._is_playing = False
        self._is_paused = False

    def stop(self) -> None:
        with self._lock:
            self._stop_device_locked()
            self._played_frames = 0
            self._duration = 0.0
            self._total_frames = 0
            self._fft_ring.fill(0.0)

    def play_file(
        self,
        filepath: str,
        seek_seconds: float = 0.0,
        crossfade: Optional[float] = None,
    ) -> None:
        """Play a local FLAC, WAV, or MP3 file starting at seek_seconds with optional crossfade."""
        info = miniaudio.get_file_info(filepath)
        duration = float(info.duration) if info.duration else 0.0
        seek_frame = max(0, int(seek_seconds * SAMPLE_RATE))
        if duration > 0 and seek_seconds >= duration:
            seek_frame = max(0, int((duration - 1.0) * SAMPLE_RATE))

        new_gen = miniaudio.stream_file(
            filepath,
            output_format=miniaudio.SampleFormat.FLOAT32,
            nchannels=CHANNELS,
            sample_rate=SAMPLE_RATE,
            frames_to_read=1024,
            seek_frame=seek_frame,
        )
        next(new_gen)  # prime generator

        with self._lock:
            fade_sec = self._crossfade_sec if crossfade is None else max(0.0, float(crossfade))
            can_crossfade = (
                fade_sec > 0.01
                and self._device is not None
                and self._is_playing
                and not self._is_paused
                and not self._is_live
                and self._stream_gen is not None
                and (duration <= 0 or duration > fade_sec * 1.5)
            )

            if self._http_source is not None:
                try:
                    self._http_source.close()
                except Exception:
                    pass
                self._http_source = None

            if can_crossfade and self._device is not None:
                fade_frames = int(fade_sec * SAMPLE_RATE)
                with self._stream_lock:
                    self._close_gen(self._fade_out_gen)
                    self._fade_out_gen = self._stream_gen
                    self._fade_out_total = fade_frames
                    self._fade_out_pos = 0
                    self._stream_gen = new_gen
                    self._fade_in_total = fade_frames
                    self._fade_in_pos = 0
                self._current_file = filepath
                self._is_live = False
                self._duration = duration
                self._total_frames = int(duration * SAMPLE_RATE)
                self._played_frames = seek_frame
                self._end_notified = False
                self._auto_crossfade_active = duration > (self._crossfade_sec * 2.0 + 2.0)
                self._is_playing = True
                self._is_paused = False
            else:
                if self._device is not None and not self._is_live:
                    # Reuse open PlaybackDevice to avoid device-reopen click/gap
                    with self._stream_lock:
                        self._close_gen(self._fade_out_gen)
                        self._fade_out_gen = None
                        self._close_gen(self._stream_gen)
                        self._stream_gen = new_gen
                        self._fade_out_total = 0
                        self._fade_out_pos = 0
                        self._fade_in_total = 0
                        self._fade_in_pos = 0
                    self._current_file = filepath
                    self._is_live = False
                    self._duration = duration
                    self._total_frames = int(duration * SAMPLE_RATE)
                    self._played_frames = seek_frame
                    self._end_notified = False
                    self._auto_crossfade_active = duration > (self._crossfade_sec * 2.0 + 2.0)
                    self._is_playing = True
                    self._is_paused = False
                else:
                    self._stop_device_locked()
                    self._current_file = filepath
                    self._is_live = False
                    self._duration = duration
                    self._total_frames = int(duration * SAMPLE_RATE)
                    self._played_frames = seek_frame
                    self._end_notified = False
                    self._auto_crossfade_active = duration > (self._crossfade_sec * 2.0 + 2.0)
                    self._stream_gen = new_gen
                    self._start_device_locked()

    def play_bytes(
        self,
        audio_bytes: bytes,
        suffix: str = ".mp3",
        crossfade: Optional[float] = None,
    ) -> None:
        """Cache downloaded audio bytes to a temp file and play (enables instant seeking)."""
        fd, tmp_path = tempfile.mkstemp(prefix="ym_cli_", suffix=suffix)
        os.close(fd)
        with open(tmp_path, "wb") as f:
            f.write(audio_bytes)
        self._cleanup_old_temps(keep_latest=3)
        self._temp_files.append(tmp_path)
        self.play_file(tmp_path, seek_seconds=0.0, crossfade=crossfade)

    def play_stream_url(self, url: str) -> None:
        """Play a live HTTP audio stream (internet radio)."""
        with self._lock:
            self._stop_device_locked()
            self._current_file = None
            self._is_live = True
            self._duration = 0.0
            self._total_frames = 0
            self._played_frames = 0
            self._end_notified = False
            self._auto_crossfade_active = False
            self._http_source = _HttpStreamSource(url)
            self._stream_gen = miniaudio.stream_with_callbacks(
                self._http_source,
                output_format=miniaudio.SampleFormat.FLOAT32,
                nchannels=CHANNELS,
                sample_rate=SAMPLE_RATE,
                frames_to_read=1024,
            )
            next(self._stream_gen)  # prime generator
            self._start_device_locked()

    def _start_device_locked(self) -> None:
        self._device = miniaudio.PlaybackDevice(
            output_format=miniaudio.SampleFormat.FLOAT32,
            nchannels=CHANNELS,
            sample_rate=SAMPLE_RATE,
            buffersize_msec=120,
            app_name="ym-cli",
        )
        self._is_playing = True
        self._is_paused = False
        pb_gen = self._playback_callback()
        next(pb_gen)
        self._device.start(pb_gen)

    def _trigger_track_end_once(self) -> None:
        if not self._end_notified and self._on_track_end is not None:
            self._end_notified = True
            threading.Thread(target=self._on_track_end, daemon=True).start()

    def _playback_callback(self):
        required_frames = yield b""
        while True:
            if not self._is_playing:
                required_frames = yield b""
                continue
            if self._is_paused:
                silence = bytes(required_frames * CHANNELS * 4)
                self._fft_ring *= 0.85
                required_frames = yield silence
                continue

            samples = None
            fade_samples = None
            stream_ended = False

            with self._stream_lock:
                if self._stream_gen is None:
                    silence = bytes(required_frames * CHANNELS * 4)
                    self._fft_ring *= 0.85
                    required_frames = yield silence
                    continue

                try:
                    chunk = self._stream_gen.send(required_frames)
                    samples = np.frombuffer(chunk, dtype=np.float32).copy()
                    n_frames = len(samples) // CHANNELS
                    if n_frames > 0 and self._fade_in_total > 0 and self._fade_in_pos < self._fade_in_total:
                        end_pos = min(self._fade_in_total, self._fade_in_pos + n_frames)
                        seg_len = end_pos - self._fade_in_pos
                        t = np.linspace(
                            self._fade_in_pos / self._fade_in_total,
                            end_pos / self._fade_in_total,
                            seg_len,
                            endpoint=False,
                            dtype=np.float32,
                        )
                        gain = np.sin(0.5 * np.pi * t)
                        stereo = samples[: seg_len * CHANNELS].reshape(-1, CHANNELS)
                        stereo *= gain[:, None]
                        self._fade_in_pos = end_pos
                except StopIteration:
                    self._close_gen(self._stream_gen)
                    self._stream_gen = None
                    stream_ended = True
                except Exception:
                    self._close_gen(self._stream_gen)
                    self._stream_gen = None
                    self._is_playing = False

                if self._fade_out_gen is not None:
                    try:
                        f_chunk = self._fade_out_gen.send(required_frames)
                        f_arr = np.frombuffer(f_chunk, dtype=np.float32).copy()
                        f_frames = len(f_arr) // CHANNELS
                        if f_frames > 0 and self._fade_out_total > 0:
                            end_pos = min(self._fade_out_total, self._fade_out_pos + f_frames)
                            seg_len = end_pos - self._fade_out_pos
                            t = np.linspace(
                                self._fade_out_pos / self._fade_out_total,
                                end_pos / self._fade_out_total,
                                seg_len,
                                endpoint=False,
                                dtype=np.float32,
                            )
                            gain = np.cos(0.5 * np.pi * t)
                            f_stereo = f_arr[: seg_len * CHANNELS].reshape(-1, CHANNELS)
                            f_stereo *= gain[:, None]
                            fade_samples = f_arr[: seg_len * CHANNELS]
                            self._fade_out_pos = end_pos
                            if self._fade_out_pos >= self._fade_out_total:
                                self._close_gen(self._fade_out_gen)
                                self._fade_out_gen = None
                        else:
                            self._close_gen(self._fade_out_gen)
                            self._fade_out_gen = None
                    except StopIteration:
                        self._close_gen(self._fade_out_gen)
                        self._fade_out_gen = None
                    except Exception:
                        self._close_gen(self._fade_out_gen)
                        self._fade_out_gen = None

            if stream_ended:
                if not self._end_notified:
                    self._is_playing = False
                    self._trigger_track_end_once()
                if fade_samples is not None and len(fade_samples) > 0:
                    out = fade_samples
                    if len(out) < required_frames * CHANNELS:
                        out = np.pad(out, (0, required_frames * CHANNELS - len(out)))
                    if self._volume != 1.0:
                        out = (out * self._volume).astype(np.float32, copy=False)
                    required_frames = yield out.tobytes()
                else:
                    required_frames = yield bytes(required_frames * CHANNELS * 4)
                continue

            if samples is None or len(samples) == 0:
                required_frames = yield bytes(required_frames * CHANNELS * 4)
                continue

            if fade_samples is not None and len(fade_samples) > 0:
                mix_len = min(len(samples), len(fade_samples))
                samples[:mix_len] = np.clip(samples[:mix_len] + fade_samples[:mix_len], -1.0, 1.0)

            # Update FFT ring buffer with mono mix before volume scaling
            mono = samples.reshape(-1, CHANNELS).mean(axis=1)
            n = len(mono)
            if n >= FFT_SIZE:
                self._fft_ring[:] = mono[-FFT_SIZE:]
            else:
                self._fft_ring[:-n] = self._fft_ring[n:]
                self._fft_ring[-n:] = mono

            self._played_frames += len(mono)

            # Trigger early crossfade transition before track finishes
            if (
                self._auto_crossfade_active
                and not self._end_notified
                and not self._is_live
                and self._crossfade_sec > 0.1
                and self._duration > 0
            ):
                remaining = self._duration - (self._played_frames / SAMPLE_RATE)
                if remaining <= self._crossfade_sec:
                    self._trigger_track_end_once()

            if self._volume != 1.0:
                scaled = (samples * self._volume).astype(np.float32, copy=False)
                out_bytes = scaled.tobytes()
            else:
                out_bytes = samples.tobytes()

            required_frames = yield out_bytes

    def toggle_pause(self) -> bool:
        with self._lock:
            if not self._is_playing:
                return False
            self._is_paused = not self._is_paused
            return self._is_paused

    def seek(self, delta_seconds: float) -> None:
        with self._lock:
            if self._is_live or not self._current_file or not os.path.exists(self._current_file):
                return
            target = max(0.0, min(self._duration - 0.5, self.position + delta_seconds))
            was_paused = self._is_paused
            self.play_file(self._current_file, seek_seconds=target, crossfade=0.0)
            if was_paused:
                self._is_paused = True

    def get_fft_bars(self, num_bars: int = 24) -> list[float]:
        """Compute normalized logarithmic FFT spectrum bars in [0.0, 1.0]."""
        if not self._is_playing or self._is_paused:
            if self._prev_bars is not None and len(self._prev_bars) == num_bars:
                self._prev_bars *= 0.78
                return self._prev_bars.tolist()
            return [0.0] * num_bars

        if num_bars not in self._band_slices:
            freqs = np.fft.rfftfreq(FFT_SIZE, d=1.0 / SAMPLE_RATE)
            edges = np.geomspace(45.0, 14000.0, num_bars + 1)
            slices = []
            for i in range(num_bars):
                idx = np.where((freqs >= edges[i]) & (freqs < edges[i + 1]))[0]
                if len(idx) == 0:
                    nearest = int(np.argmin(np.abs(freqs - edges[i])))
                    slices.append((nearest, nearest + 1))
                else:
                    slices.append((int(idx[0]), int(idx[-1]) + 1))
            self._band_slices[num_bars] = slices

        windowed = self._fft_ring * self._fft_window
        mag = np.abs(np.fft.rfft(windowed)) / (FFT_SIZE * 0.25)

        bars = np.zeros(num_bars, dtype=np.float32)
        for i, (lo, hi) in enumerate(self._band_slices[num_bars]):
            val = float(np.mean(mag[lo:hi]))
            # Log compression for natural visual response
            db = 20.0 * np.log10(val + 1e-5)
            norm = (db + 52.0) / 48.0
            bars[i] = max(0.0, min(1.0, norm))

        if self._prev_bars is not None and len(self._prev_bars) == num_bars:
            # Fast attack, smooth decay
            bars = np.where(bars > self._prev_bars, 0.72 * bars + 0.28 * self._prev_bars, 0.35 * bars + 0.65 * self._prev_bars)
        self._prev_bars = bars.copy()
        return bars.tolist()

    def _cleanup_old_temps(self, keep_latest: int = 0) -> None:
        while len(self._temp_files) > keep_latest:
            old = self._temp_files.pop(0)
            try:
                if os.path.exists(old):
                    os.remove(old)
            except Exception:
                pass

    def close(self) -> None:
        self.stop()
        self._cleanup_old_temps(keep_latest=0)
