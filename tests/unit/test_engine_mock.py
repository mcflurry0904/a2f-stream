"""Unit tests for MockA2FEngine: pacing, weights, tail flush, reset semantics."""

from __future__ import annotations

import asyncio
import time

import pytest

from configs.arkit import ARKIT_BLENDSHAPE_NAMES, ARKIT_BLENDSHAPE_SET
from src.core.executor import MediaExecutor
from src.engine.base import EngineFrame, EngineStartRequest, EngineStateError
from src.engine.mock import MockA2FEngine
from tests.unit.helpers import make_settings, tone_pcm


def _request(fps: int = 60, emotion: dict[str, float] | None = None) -> EngineStartRequest:
    return EngineStartRequest(
        session_id="unit-engine",
        sample_rate=16000,
        channels=1,
        fps=fps,
        emotion_params=emotion or {},
    )


def test_read_frame_requires_start(tmp_path) -> None:
    settings = make_settings(tmp_path)

    async def scenario() -> None:
        executor = MediaExecutor(1)
        engine = MockA2FEngine(settings, executor)
        with pytest.raises(EngineStateError):
            await engine.read_frame()
        assert await engine.feed_audio(b"\x00\x00" * 16) == 0
        await engine.aclose()
        executor.shutdown(wait=True)

    asyncio.run(scenario())


def test_frames_are_paced_at_engine_fps(tmp_path) -> None:
    settings = make_settings(tmp_path, mock_infer_latency_ms=0.0, mock_tail_padding_ms=0)

    async def scenario() -> tuple[list[EngineFrame], float]:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request())
        await engine.feed_audio(tone_pcm(0.5))
        await engine.end_stream()
        frames: list[EngineFrame] = []
        started = time.monotonic()
        while True:
            frame = await engine.read_frame()
            if frame is None:
                break
            frames.append(frame)
        elapsed = time.monotonic() - started
        await engine.aclose()
        executor.shutdown(wait=True)
        return frames, elapsed

    frames, elapsed = asyncio.run(scenario())
    assert 28 <= len(frames) <= 32  # 0.5 s at 60 fps
    measured = len(frames) / elapsed
    assert 55.0 <= measured <= 65.0, f"pacing off: {measured:.2f} fps"
    for index, frame in enumerate(frames):
        assert frame.seq == index
        assert frame.pts_ms == pytest.approx(index * 1000.0 / 60.0)
        assert frame.epoch == 0
        assert set(frame.weights) == ARKIT_BLENDSHAPE_SET
        assert len(frame.weights) == len(ARKIT_BLENDSHAPE_NAMES)
        assert all(0.0 <= value <= 1.0 for value in frame.weights.values())
    assert frames[-1].is_final is True
    assert all(not frame.is_final for frame in frames[:-1])


def test_jaw_follows_audio_energy(tmp_path) -> None:
    settings = make_settings(tmp_path, mock_infer_latency_ms=0.0, mock_tail_padding_ms=0)

    async def scenario() -> tuple[float, float]:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request())
        await engine.feed_audio(tone_pcm(0.3, amplitude=0.8))
        loud: list[EngineFrame] = []
        while len(loud) < 12:
            frame = await engine.read_frame()
            assert frame is not None
            loud.append(frame)
        jaw_loud = loud[-1].weights["jawOpen"]

        await engine.reset(1)
        await engine.feed_audio(b"\x00\x00" * 16000)
        quiet: list[EngineFrame] = []
        while len(quiet) < 60:
            frame = await engine.read_frame()
            assert frame is not None
            quiet.append(frame)
        jaw_quiet = quiet[-1].weights["jawOpen"]
        await engine.aclose()
        executor.shutdown(wait=True)
        return jaw_loud, jaw_quiet

    jaw_loud, jaw_quiet = asyncio.run(scenario())
    assert jaw_loud > 0.6
    assert jaw_quiet < 0.05


def test_tail_flush_emits_final_frame_then_none(tmp_path) -> None:
    settings = make_settings(
        tmp_path, mock_infer_latency_ms=0.0, mock_tail_padding_ms=100
    )

    async def scenario() -> tuple[int, bool, bool]:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request())
        await engine.feed_audio(tone_pcm(0.1))
        await engine.end_stream()
        count = 0
        final_seen = False
        while True:
            frame = await engine.read_frame()
            if frame is None:
                break
            count += 1
            final_seen = final_seen or frame.is_final
            assert not (final_seen and not frame.is_final)
        trailing_none = (await engine.read_frame()) is None
        await engine.aclose()
        executor.shutdown(wait=True)
        return count, final_seen, trailing_none

    count, final_seen, trailing_none = asyncio.run(scenario())
    assert final_seen is True
    assert trailing_none is True
    # 0.1 s audio + 0.1 s tail at 60 fps, allow one frame of slack
    assert 10 <= count <= 14


def test_reset_restarts_sequence_and_epoch(tmp_path) -> None:
    settings = make_settings(tmp_path, mock_infer_latency_ms=0.0, mock_tail_padding_ms=0)

    async def scenario() -> tuple[EngineFrame, dict[str, object]]:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request())
        await engine.feed_audio(tone_pcm(0.2))
        for _ in range(5):
            assert await engine.read_frame() is not None
        await engine.feed_audio(tone_pcm(0.2))
        await engine.reset(7)
        stats = engine.stats()
        frame = await engine.read_frame()
        assert frame is not None
        await engine.aclose()
        executor.shutdown(wait=True)
        return frame, stats

    frame, stats = asyncio.run(scenario())
    assert frame.seq == 0
    assert frame.pts_ms == 0.0
    assert frame.epoch == 7
    assert stats["audio"]["available"] == 0
    assert stats["epoch"] == 7


def test_reset_does_not_wait_for_slow_inference(tmp_path) -> None:
    settings = make_settings(
        tmp_path, mock_infer_latency_ms=250.0, mock_tail_padding_ms=0
    )

    async def scenario() -> tuple[float, EngineFrame]:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request())
        await engine.feed_audio(tone_pcm(0.2))
        in_flight = asyncio.create_task(engine.read_frame())
        await asyncio.sleep(0.05)  # let inference enter the thread pool
        started = time.monotonic()
        await engine.reset(3)
        reset_ms = (time.monotonic() - started) * 1000.0
        frame = await asyncio.wait_for(in_flight, timeout=3.0)
        assert frame is not None
        await engine.aclose()
        executor.shutdown(wait=True)
        return reset_ms, frame

    reset_ms, frame = asyncio.run(scenario())
    assert reset_ms < 100.0, f"reset took {reset_ms:.1f} ms"
    assert frame.epoch == 3
    assert frame.seq == 0


def test_blink_is_periodic_and_deterministic(tmp_path) -> None:
    settings = make_settings(
        tmp_path,
        mock_infer_latency_ms=0.0,
        mock_tail_padding_ms=0,
        mock_blink_interval_s=0.5,
    )

    async def scenario() -> list[float]:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request())
        await engine.feed_audio(tone_pcm(1.2, amplitude=0.0))
        values: list[float] = []
        while len(values) < 70:
            frame = await engine.read_frame()
            if frame is None:
                break
            values.append(frame.weights["eyeBlinkLeft"])
        await engine.aclose()
        executor.shutdown(wait=True)
        return values

    blinks = asyncio.run(scenario())
    assert max(blinks) > 0.9
    closed = sum(1 for value in blinks if value > 0.1)
    assert 2 <= closed < len(blinks) / 2


def test_emotion_params_are_applied(tmp_path) -> None:
    settings = make_settings(tmp_path, mock_infer_latency_ms=0.0, mock_tail_padding_ms=0)

    async def scenario() -> EngineFrame:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request(emotion={"smile": 1.0, "brow_raise": 1.0}))
        await engine.feed_audio(b"\x00\x00" * 3200)
        frame = await engine.read_frame()
        assert frame is not None
        await engine.aclose()
        executor.shutdown(wait=True)
        return frame

    frame = asyncio.run(scenario())
    assert frame.weights["mouthSmileLeft"] > 0.4
    assert frame.weights["browInnerUp"] > 0.2


def test_aclose_is_idempotent_and_stops_frames(tmp_path) -> None:
    settings = make_settings(tmp_path, mock_infer_latency_ms=0.0)

    async def scenario() -> None:
        executor = MediaExecutor(2)
        engine = MockA2FEngine(settings, executor)
        await engine.start(_request())
        await engine.aclose()
        await engine.aclose()
        assert await engine.read_frame() is None
        assert await engine.feed_audio(b"\x00\x00" * 8) == 0
        with pytest.raises(EngineStateError):
            await engine.start(_request())
        executor.shutdown(wait=True)

    asyncio.run(scenario())


def test_declared_fps_and_analysis_rate(tmp_path) -> None:
    settings = make_settings(tmp_path)
    executor = MediaExecutor(1)
    engine = MockA2FEngine(settings, executor)
    assert engine.fps == 60
    assert engine.analysis_sample_rate == 16000
    executor.shutdown(wait=True)
