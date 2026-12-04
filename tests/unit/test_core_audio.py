"""Unit tests for PCM chunking, bounded buffering and resampling."""

from __future__ import annotations

import numpy as np
import pytest

from src.core.audio import (
    AudioChunker,
    AudioRingBuffer,
    mono_float32_to_pcm16le,
    pcm16le_to_mono_float32,
    resample_linear,
    rms,
)


def _tone(duration_s: float, rate: int = 16000, amplitude: float = 0.5) -> np.ndarray:
    t = np.arange(int(duration_s * rate)) / rate
    return (np.sin(2 * np.pi * 220 * t) * amplitude).astype(np.float32)


def test_chunker_reassembles_irregular_packets_exactly() -> None:
    chunker = AudioChunker(sample_rate=16000, channels=1, chunk_ms=20)
    assert chunker.chunk_samples == 320
    assert chunker.chunk_bytes == 640

    payload = (bytes(range(256)) * 13)[:3200]  # 5 chunks of 640 bytes
    sizes = [1, 3, 7, 63, 200, 1, 400, 139, 1234, 1152]
    assert sum(sizes) == len(payload)
    chunks: list[bytes] = []
    offset = 0
    for size in sizes:
        chunks.extend(chunker.push(payload[offset : offset + size]))
        offset += size
    chunks.extend(chunker.push(payload[offset:]))

    assert len(chunks) == 5
    assert all(len(chunk) == chunker.chunk_bytes for chunk in chunks)
    assert b"".join(chunks) == payload
    assert chunker.pending_bytes == 0


def test_chunker_flush_pads_partial_chunk_with_silence() -> None:
    chunker = AudioChunker(sample_rate=16000, channels=1, chunk_ms=20)
    assert chunker.push(b"\x01\x00" * 100) == []
    tail = chunker.flush()
    assert tail is not None
    assert len(tail) == chunker.chunk_bytes
    assert tail[:200] == b"\x01\x00" * 100
    assert tail[200:] == b"\x00" * (chunker.chunk_bytes - 200)
    assert chunker.flush() is None
    assert chunker.chunks_emitted == 1


def test_chunker_flush_aligns_odd_byte_tail() -> None:
    chunker = AudioChunker(sample_rate=8000, channels=2, chunk_ms=10)
    chunker.push(b"\x01\x02\x03\x04\x05")  # one stereo frame + one stray byte
    tail = chunker.flush()
    assert tail is not None
    assert len(tail) == chunker.chunk_bytes
    assert tail.startswith(b"\x01\x02\x03\x04")
    assert tail[4:] == b"\x00" * (chunker.chunk_bytes - 4)


def test_ring_buffer_drops_oldest_when_full() -> None:
    ring = AudioRingBuffer(max_samples=100)
    assert ring.push(np.arange(60, dtype=np.float32)) == 0
    dropped = ring.push(np.arange(100, 160, dtype=np.float32))
    assert dropped == 20
    assert ring.available == 100
    assert ring.dropped_samples == 20

    out = ring.pull(100)
    assert out[0] == 20.0
    assert out[-1] == 159.0
    assert ring.available == 0


def test_ring_buffer_zero_pads_underrun() -> None:
    ring = AudioRingBuffer(max_samples=100)
    ring.push(np.ones(10, dtype=np.float32))
    out = ring.pull(25)
    assert out.size == 25
    assert np.all(out[:10] == 1.0)
    assert np.all(out[10:] == 0.0)
    assert ring.underrun_samples == 15


def test_ring_buffer_clear_returns_pending() -> None:
    ring = AudioRingBuffer(max_samples=100)
    ring.push(np.ones(42, dtype=np.float32))
    assert ring.clear() == 42
    assert ring.available == 0
    assert ring.pull(4).tolist() == [0.0, 0.0, 0.0, 0.0]


def test_ring_buffer_rejects_invalid_capacity() -> None:
    with pytest.raises(ValueError):
        AudioRingBuffer(max_samples=0)


def test_pcm_roundtrip_preserves_signal() -> None:
    samples = _tone(0.05)
    pcm = mono_float32_to_pcm16le(samples)
    assert len(pcm) == samples.size * 2
    decoded = pcm16le_to_mono_float32(pcm)
    assert decoded.size == samples.size
    assert np.max(np.abs(decoded - samples)) < 1e-3


def test_pcm_clipping_and_stereo_downmix() -> None:
    assert mono_float32_to_pcm16le(np.array([2.0, -2.0], dtype=np.float32)) == (
        np.array([32767, -32767], dtype="<i2").tobytes()
    )
    interleaved = np.array([1000, 3000, -1000, 1000], dtype="<i2").tobytes()
    mono = pcm16le_to_mono_float32(interleaved, channels=2)
    assert mono.size == 2
    assert mono[0] == pytest.approx(2000 / 32768.0)
    with pytest.raises(ValueError):
        pcm16le_to_mono_float32(b"\x00", channels=1)


def test_resample_changes_length_and_keeps_energy() -> None:
    samples = _tone(0.1, rate=16000)
    upsampled = resample_linear(samples, 16000, 48000)
    assert abs(upsampled.size - samples.size * 3) <= 3
    downsampled = resample_linear(upsampled, 48000, 16000)
    assert abs(downsampled.size - samples.size) <= 3
    assert rms(downsampled) == pytest.approx(rms(samples), rel=0.25)
    assert np.array_equal(resample_linear(samples, 16000, 16000), samples)


def test_rms_levels() -> None:
    assert rms(np.zeros(320, dtype=np.float32)) == 0.0
    assert rms(np.array([], dtype=np.float32)) == 0.0
    assert rms(np.array([1.0, -1.0], dtype=np.float32)) == pytest.approx(1.0)
    assert rms(np.array([0.5, -0.5], dtype=np.float32)) == pytest.approx(0.5)
