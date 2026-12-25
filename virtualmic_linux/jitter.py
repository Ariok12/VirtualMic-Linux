"""Thread-safe adaptive jitter buffer and real-time network telemetry."""

from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass

import numpy as np


def _apply_fade_s16(pcm: bytes, channels: int, *, fade_in: bool = False, fade_out: bool = False, fade_ms: float = 3.0, sample_rate: int = 48000) -> bytes:
    """Apply a short linear micro-fade to eliminate clicks/pops across gaps."""
    if not pcm or (not fade_in and not fade_out):
        return pcm
    arr = np.frombuffer(pcm, dtype="<i2")
    frames = arr.size // channels
    if frames < 4:
        return pcm
    n = min(frames, max(4, int((sample_rate * fade_ms) / 1000.0)))
    mat = arr[: frames * channels].reshape(frames, channels).astype(np.float32)
    if fade_in:
        mat[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)[:, None]
    if fade_out:
        mat[-n:] *= np.linspace(1.0, 0.0, n, dtype=np.float32)[:, None]
    return np.clip(mat, -32768.0, 32767.0).astype("<i2").tobytes()


@dataclass(slots=True)
class JitterStats:
    buffer_ms: float = 0.0
    target_ms: int = 30
    jitter_ms: float = 0.0
    packets_received: int = 0
    packets_dropped_overflow: int = 0
    packets_malformed: int = 0
    underruns: int = 0
    bytes_received: int = 0
    packet_rate_hz: float = 0.0
    bitrate_kbps: float = 0.0


class JitterBuffer:
    """Bounded byte-accurate PCM jitter buffer for low-latency UDP streaming.

    Operates at fixed output format (default 48 kHz, 2ch, s16le = 192 bytes/ms).
    Prevents latency drift by dropping oldest audio when queued bytes exceed max_ms,
    and performs smooth comfort-silence fade-out on underruns.
    """

    def __init__(
        self,
        sample_rate: int = 48000,
        channels: int = 2,
        sample_width: int = 2,
        target_ms: int = 30,
        max_ms: int = 120,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.sample_width = sample_width
        self.frame_bytes = channels * sample_width
        self.bytes_per_ms = (sample_rate * self.frame_bytes) / 1000.0

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._chunks: collections.deque[bytes] = collections.deque()
        self._queued_bytes = 0
        self._primed = False
        self._need_fade_in = False
        self._empty_pops = 0
        self._high_since: float | None = None
        self._last_trim_at: float = 0.0
        self._target_ms = target_ms
        self._max_ms = max(target_ms + 20, max_ms)

        # RFC 3550-style inter-arrival jitter estimator (ms)
        self._last_arrival: float | None = None
        self._expected_interval_ms: float = 20.0
        self._jitter_ms: float = 0.0

        # Counters & sliding rate window
        self.packets_received = 0
        self.packets_dropped_overflow = 0
        self.packets_malformed = 0
        self.underruns = 0
        self.bytes_received = 0
        self._rate_samples: collections.deque[tuple[float, int]] = collections.deque()

    @property
    def target_ms(self) -> int:
        return self._target_ms

    def configure(self, target_ms: int, max_ms: int | None = None) -> None:
        with self._lock:
            self._target_ms = max(10, min(200, int(target_ms)))
            default_max = self._target_ms + 60
            self._max_ms = max(self._target_ms + 25, int(max_ms if max_ms is not None else default_max))

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._queued_bytes = 0
            self._primed = False
            self._need_fade_in = False
            self._empty_pops = 0
            self._high_since = None
            self._last_trim_at = 0.0
            self._last_arrival = None
            self._rate_samples.clear()
            self._cond.notify_all()

    def record_malformed(self) -> None:
        with self._lock:
            self.packets_malformed += 1

    def push(self, pcm_bytes: bytes, wire_bytes: int = 0, now: float | None = None) -> None:
        if not pcm_bytes:
            return
        t = time.monotonic() if now is None else now
        chunk_ms = len(pcm_bytes) / self.bytes_per_ms

        with self._lock:
            if self._last_arrival is not None:
                delta_ms = (t - self._last_arrival) * 1000.0
                if 1.0 <= delta_ms <= 500.0:
                    # Track typical packet interval (smoothly follows 10ms/20ms/40ms senders).
                    self._expected_interval_ms += 0.1 * (chunk_ms - self._expected_interval_ms)
                    d = abs(delta_ms - self._expected_interval_ms)
                    self._jitter_ms += (d - self._jitter_ms) / 16.0
            self._last_arrival = t

            self.packets_received += 1
            self.bytes_received += wire_bytes or len(pcm_bytes)
            self._rate_samples.append((t, wire_bytes or len(pcm_bytes)))
            cutoff = t - 2.0
            while self._rate_samples and self._rate_samples[0][0] < cutoff:
                self._rate_samples.popleft()

            self._chunks.append(pcm_bytes)
            self._queued_bytes += len(pcm_bytes)

            # Cap latency by discarding oldest audio when buffer overflows.
            max_bytes = int(self._max_ms * self.bytes_per_ms)
            target_bytes = int(self._target_ms * self.bytes_per_ms)
            if self._queued_bytes > max_bytes:
                while self._queued_bytes > target_bytes and self._chunks:
                    dropped = self._chunks.popleft()
                    self._queued_bytes -= len(dropped)
                    self.packets_dropped_overflow += 1

            if not self._primed and self._queued_bytes >= target_bytes:
                self._primed = True

            self._cond.notify()

    def pop(self, num_bytes: int, timeout: float = 0.02) -> tuple[bytes, bool]:
        """Pop up to num_bytes of PCM. Returns (data, was_underrun)."""
        # Align request to frame boundary.
        num_bytes = (num_bytes // self.frame_bytes) * self.frame_bytes
        if num_bytes <= 0:
            return b"", False

        with self._cond:
            if not self._primed:
                self._cond.wait(timeout=timeout)
                if not self._primed:
                    return b"", False

            if self._queued_bytes == 0:
                self.underruns += 1
                self._empty_pops += 1
                self._need_fade_in = True
                # Only force full re-priming after a sustained gap (>80 ms),
                # avoiding repeated 40ms stuttering pauses on brief Wi-Fi jitter.
                if self._empty_pops >= 8:
                    self._primed = False
                    self._empty_pops = 0
                return b"", True

            out = bytearray()
            remaining = num_bytes
            while remaining > 0 and self._chunks:
                head = self._chunks[0]
                if len(head) <= remaining:
                    out.extend(head)
                    self._chunks.popleft()
                    self._queued_bytes -= len(head)
                    remaining -= len(head)
                else:
                    out.extend(head[:remaining])
                    self._chunks[0] = head[remaining:]
                    self._queued_bytes -= remaining
                    remaining = 0

            self._empty_pops = 0
            underrun = False
            if remaining > 0:
                self.underruns += 1
                underrun = True
                faded = _apply_fade_s16(
                    bytes(out), self.channels, fade_in=self._need_fade_in, fade_out=True, sample_rate=self.sample_rate
                )
                self._need_fade_in = True
                return faded + bytes(remaining), True

            result = bytes(out)
            if self._need_fade_in:
                result = _apply_fade_s16(result, self.channels, fade_in=True, sample_rate=self.sample_rate)
                self._need_fade_in = False

            # Gentle clock-drift / high-water convergence: if queued audio stays
            # > target_ms + 20 ms continuously (e.g. 100/60 ms when jitter is low),
            # crossfade-trim a tiny 2 ms slice periodically so latency settles cleanly
            # back onto target_ms without audible pops or big packet drops.
            queued_ms = self._queued_bytes / self.bytes_per_ms
            if queued_ms > self._target_ms + 20.0:
                now = time.monotonic()
                if self._high_since is None:
                    self._high_since = now
                elif (now - self._high_since) >= 0.4 and (now - self._last_trim_at) >= 0.2:
                    skip_bytes = int(2.0 * self.bytes_per_ms)
                    skip_bytes = (skip_bytes // self.frame_bytes) * self.frame_bytes
                    xfade_bytes = int(1.5 * self.bytes_per_ms)
                    xfade_bytes = (xfade_bytes // self.frame_bytes) * self.frame_bytes
                    if skip_bytes > 0 and xfade_bytes > 0 and self._queued_bytes > skip_bytes + xfade_bytes:
                        # Crossfade the tail of `result` seamlessly into the audio
                        # `skip_bytes` ahead — no dip to silence, no bass click.
                        ahead = self._peek_bytes_locked(skip_bytes + xfade_bytes)
                        old_tail = result[-xfade_bytes:]
                        new_tail = ahead[skip_bytes : skip_bytes + xfade_bytes]
                        if len(old_tail) == xfade_bytes and len(new_tail) == xfade_bytes:
                            a = np.frombuffer(old_tail, dtype="<i2").reshape(-1, self.channels).astype(np.float32)
                            b = np.frombuffer(new_tail, dtype="<i2").reshape(-1, self.channels).astype(np.float32)
                            w = np.linspace(0.0, 1.0, a.shape[0], dtype=np.float32)[:, None]
                            blended = np.clip(a * (1.0 - w) + b * w, -32768.0, 32767.0).astype("<i2").tobytes()
                            result = result[:-xfade_bytes] + blended
                            self._discard_bytes_locked(skip_bytes + xfade_bytes)
                            self._last_trim_at = now
            else:
                self._high_since = None

            return result, False

    def _peek_bytes_locked(self, count: int) -> bytes:
        out = bytearray()
        rem = count
        for chunk in self._chunks:
            if len(chunk) <= rem:
                out.extend(chunk)
                rem -= len(chunk)
            else:
                out.extend(chunk[:rem])
                rem = 0
            if rem <= 0:
                break
        return bytes(out)

    def _discard_bytes_locked(self, count: int) -> None:
        rem = count
        while rem > 0 and self._chunks:
            head = self._chunks[0]
            if len(head) <= rem:
                self._chunks.popleft()
                self._queued_bytes -= len(head)
                rem -= len(head)
            else:
                self._chunks[0] = head[rem:]
                self._queued_bytes -= rem
                rem = 0

    def stats(self, now: float | None = None) -> JitterStats:
        t = time.monotonic() if now is None else now
        with self._lock:
            cutoff = t - 2.0
            while self._rate_samples and self._rate_samples[0][0] < cutoff:
                self._rate_samples.popleft()

            pkt_rate = 0.0
            bitrate_kbps = 0.0
            if len(self._rate_samples) >= 2:
                span = max(0.25, t - self._rate_samples[0][0])
                total_bytes = sum(b for _, b in self._rate_samples)
                pkt_rate = len(self._rate_samples) / span
                bitrate_kbps = (total_bytes * 8.0) / (span * 1000.0)

            return JitterStats(
                buffer_ms=self._queued_bytes / self.bytes_per_ms,
                target_ms=self._target_ms,
                jitter_ms=self._jitter_ms,
                packets_received=self.packets_received,
                packets_dropped_overflow=self.packets_dropped_overflow,
                packets_malformed=self.packets_malformed,
                underruns=self.underruns,
                bytes_received=self.bytes_received,
                packet_rate_hz=pkt_rate,
                bitrate_kbps=bitrate_kbps,
            )
