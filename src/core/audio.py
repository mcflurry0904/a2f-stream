"""PCM helpers: chunking, bounded buffering, resampling and level metering.

All audio crossing a component boundary is little-endian signed 16-bit PCM.
Inside the process we use ``float32`` mono samples in ``[-1, 1]`` so mixing and
resampling cannot clip. CPU-heavy calls are executed by the caller through a
``TaskExecutor``; this module stays synchronous and side-effect free.
"""

from __future__ import annotations

import threading
from collections import deque

import numpy as np

_BYTES_PER_SAMPLE = 2


def pcm16le_to_mono_float32(data: bytes, channels: int = 1) -> np.ndarray:
    """Decode interleaved s16le PCM into mono float32 samples."""
    if channels not in (1, 2):
        raise ValueError("channels must be 1 or 2")
    if len(data) % (_BYTES_PER_SAMPLE * channels) != 0:
        raise ValueError("PCM byte length is not sample aligned")
    raw = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
    if channels == 2:
        raw = raw.reshape(-1, 2).mean(axis=1)
    return raw


def mono_float32_to_pcm16le(samples: np.ndarray) -> bytes:
    """Encode mono float32 samples into s16le PCM, saturating at full scale."""
    clipped = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    return np.round(clipped * 32767.0).astype("<i2").tobytes()


def rms(samples: np.ndarray) -> float:
    """Root-mean-square level of a sample block (0.0 for empty input)."""
    array = np.asarray(samples, dtype=np.float32)
    if array.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(array, dtype=np.float64))))


def resample_linear(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Linear resampler with a box pre-filter when downsampling.

    Adequate for the CPU mock path. The production A2F-3D engine performs its own
    high-quality resampling; this helper exists to feed the 60 FPS analysis
    timeline and the future 48 kHz WebRTC audio track.
    """
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("sample rates must be positive")
    array = np.asarray(samples, dtype=np.float32).reshape(-1)
    if src_rate == dst_rate or array.size == 0:
        return array.copy()
    if dst_rate < src_rate:
        width = max(1, int(round(src_rate / dst_rate)))
        if width > 1 and array.size >= width:
            kernel = np.ones(width, dtype=np.float32) / float(width)
            array = np.convolve(array, kernel, mode="same").astype(np.float32)
    out_length = max(1, int(round(array.size * dst_rate / src_rate)))
    src_positions = np.linspace(0.0, 1.0, array.size, endpoint=False)
    dst_positions = np.linspace(0.0, 1.0, out_length, endpoint=False)
    return np.interp(dst_positions, src_positions, array).astype(np.float32)


class AudioChunker:
    """Re-chunks arbitrarily sized WebSocket packets into fixed audio frames."""

    def __init__(self, sample_rate: int, channels: int, chunk_ms: int) -> None:
        if sample_rate <= 0 or channels not in (1, 2) or chunk_ms <= 0:
            raise ValueError("invalid chunker configuration")
        self.sample_rate = sample_rate
        self.channels = channels
        self.chunk_ms = chunk_ms
        self.chunk_samples = max(1, int(sample_rate * chunk_ms / 1000))
        self.bytes_per_sample = _BYTES_PER_SAMPLE * channels
        self.chunk_bytes = self.chunk_samples * self.bytes_per_sample
        self._carry = bytearray()
        self.chunks_emitted = 0

    @property
    def pending_bytes(self) -> int:
        return len(self._carry)

    def push(self, data: bytes) -> list[bytes]:
        """Append a packet and return every complete chunk it completed."""
        if not data:
            return []
        self._carry.extend(data)
        chunks: list[bytes] = []
        while len(self._carry) >= self.chunk_bytes:
            chunks.append(bytes(self._carry[: self.chunk_bytes]))
            del self._carry[: self.chunk_bytes]
            self.chunks_emitted += 1
        return chunks

    def flush(self) -> bytes | None:
        """Return the trailing partial chunk padded with silence, if any."""
        if not self._carry:
            return None
        remainder = bytes(self._carry)
        self._carry.clear()
        frame_aligned = len(remainder) - (len(remainder) % self.bytes_per_sample)
        chunk = remainder[:frame_aligned]
        if len(chunk) < self.chunk_bytes:
            chunk += b"\x00" * (self.chunk_bytes - len(chunk))
        self.chunks_emitted += 1
        return chunk

    def reset(self) -> None:
        self._carry.clear()


class AudioRingBuffer:
    """Thread-safe bounded float32 sample buffer (drop-oldest on overflow)."""

    def __init__(self, max_samples: int, name: str = "audio-ring") -> None:
        if max_samples <= 0:
            raise ValueError("max_samples must be positive")
        self._max_samples = max_samples
        self._name = name
        self._chunks: deque[np.ndarray] = deque()
        self._available = 0
        self._lock = threading.Lock()
        self._dropped = 0
        self._underrun = 0
        self._pushed = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_samples(self) -> int:
        return self._max_samples

    def push(self, samples: np.ndarray) -> int:
        """Push mono samples; returns how many oldest samples were dropped."""
        chunk = np.asarray(samples, dtype=np.float32).reshape(-1).copy()
        if chunk.size == 0:
            return 0
        with self._lock:
            self._chunks.append(chunk)
            self._available += chunk.size
            self._pushed += chunk.size
            dropped = 0
            while self._available > self._max_samples and self._chunks:
                overflow = self._available - self._max_samples
                head = self._chunks[0]
                if head.size <= overflow:
                    self._chunks.popleft()
                    self._available -= head.size
                    dropped += head.size
                else:
                    self._chunks[0] = head[overflow:]
                    self._available -= overflow
                    dropped += overflow
            self._dropped += dropped
            return dropped

    def pull(self, count: int) -> np.ndarray:
        """Read exactly ``count`` samples, zero-padding on underrun."""
        if count <= 0:
            return np.zeros(0, dtype=np.float32)
        out = np.zeros(count, dtype=np.float32)
        filled = 0
        with self._lock:
            while filled < count and self._chunks:
                head = self._chunks[0]
                take = min(count - filled, head.size)
                out[filled : filled + take] = head[:take]
                if take == head.size:
                    self._chunks.popleft()
                else:
                    self._chunks[0] = head[take:]
                self._available -= take
                filled += take
            self._underrun += count - filled
        return out

    def clear(self) -> int:
        with self._lock:
            cleared = self._available
            self._chunks.clear()
            self._available = 0
            return cleared

    @property
    def available(self) -> int:
        with self._lock:
            return self._available

    @property
    def dropped_samples(self) -> int:
        with self._lock:
            return self._dropped

    @property
    def underrun_samples(self) -> int:
        with self._lock:
            return self._underrun

    @property
    def pushed_samples(self) -> int:
        with self._lock:
            return self._pushed

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "available": self._available,
                "max_samples": self._max_samples,
                "pushed": self._pushed,
                "dropped": self._dropped,
                "underrun": self._underrun,
            }
