"""Shared streaming engine scaffolding: buffering, pacing, tail flush, reset.

Concrete engines only implement the actual inference (:meth:`_infer`). The base
class owns everything that must behave identically across backends:

* bounded 16 kHz input ring with drop-oldest back-pressure,
* 60 FPS wall-clock pacing derived from the session media origin,
* zero-padded tail flush after ``end_stream``,
* ``epoch`` adoption: the session is the single source of truth and this class
  never increments a counter of its own (invariant I1a).
"""

from __future__ import annotations

import asyncio
import time
from abc import abstractmethod
from typing import Any, Mapping

import numpy as np

from configs.arkit import clamp_weights
from configs.settings import Settings
from src.core.audio import AudioRingBuffer, pcm16le_to_mono_float32, resample_linear
from src.core.clock import frames_for_ms, now_s
from src.core.executor import MediaExecutor
from src.engine.base import (
    BaseA2FEngine,
    EngineFrame,
    EngineStartRequest,
    EngineStateError,
)

ANALYSIS_SAMPLE_RATE = 16000


class StreamingA2FEngine(BaseA2FEngine):
    """Base class for engines driven by a 16 kHz mono PCM stream."""

    def __init__(self, settings: Settings, executor: MediaExecutor) -> None:
        super().__init__(settings)
        self._executor = executor
        self._fps = settings.engine_fps
        self._max_samples = int(ANALYSIS_SAMPLE_RATE * settings.engine_max_queue_seconds)
        self._ring = AudioRingBuffer(self._max_samples, name=self.__class__.__name__)
        self._lock = asyncio.Lock()
        self._request: EngineStartRequest | None = None
        self._started = False
        self._closed = False
        self._epoch = 0
        self._next_index = 0
        self._t0: float | None = None
        self._ended = False
        self._tail_remaining = 0
        self._consumed_samples = 0
        self._frames_emitted = 0
        self._late_frames = 0
        self._max_lateness_ms = 0.0
        self._infer_busy_ms = 0.0
        self._latency_s = settings.mock_infer_latency_ms / 1000.0
        self._tail_padding_ms = settings.mock_tail_padding_ms
        self._spin_wait_s = settings.engine_spin_wait_ms / 1000.0

    # -- BaseA2FEngine ------------------------------------------------------
    @property
    def fps(self) -> int:
        return self._fps

    @property
    def analysis_sample_rate(self) -> int:
        return ANALYSIS_SAMPLE_RATE

    @property
    def executor(self) -> MediaExecutor:
        return self._executor

    async def start(self, request: EngineStartRequest) -> None:
        async with self._lock:
            if self._closed:
                raise EngineStateError("engine is closed")
            if self._started:
                raise EngineStateError("engine.start() was called twice")
            self._request = request
            self._reset_state_locked()
            self._started = True
        await self._on_start(request)

    async def feed_audio(self, pcm: bytes) -> int:
        request = self._request
        if not pcm or request is None or self._closed or self._ended:
            return 0
        decode_threshold = self.settings.audio_chunk_offload_samples * 2
        if len(pcm) >= decode_threshold:
            samples = await self._executor.run(
                pcm16le_to_mono_float32, pcm, request.channels
            )
        else:
            samples = pcm16le_to_mono_float32(pcm, request.channels)
        if request.sample_rate != ANALYSIS_SAMPLE_RATE:
            resample_threshold = self.settings.audio_resample_offload_samples
            if samples.size >= resample_threshold:
                samples = await self._executor.run(
                    resample_linear, samples, request.sample_rate, ANALYSIS_SAMPLE_RATE
                )
            else:
                samples = resample_linear(
                    samples, request.sample_rate, ANALYSIS_SAMPLE_RATE
                )
        self._ring.push(samples)
        return int(samples.size)

    async def end_stream(self) -> None:
        async with self._lock:
            if self._ended or self._closed:
                return
            self._ended = True
            self._tail_remaining = max(1, frames_for_ms(self._tail_padding_ms, self._fps))

    async def read_frame(self) -> EngineFrame | None:
        while True:
            async with self._lock:
                if self._closed:
                    return None
                if not self._started:
                    raise EngineStateError("engine.start() was not called")
                if self._t0 is None:
                    self._t0 = now_s()
                if self._ended and self._tail_remaining <= 0:
                    return None
                seq = self._next_index
                epoch = self._epoch
                deadline = self._t0 + seq / self._fps
                target_samples = int(round((seq + 1) * ANALYSIS_SAMPLE_RATE / self._fps))
                take = max(0, target_samples - self._consumed_samples)
                buffered = self._ring.available
                samples = (
                    self._ring.pull(take) if take else np.zeros(0, dtype=np.float32)
                )
                self._consumed_samples = target_samples
                # The tail only starts once every real sample has been played out.
                is_final = False
                if self._ended and buffered == 0:
                    self._tail_remaining = max(0, self._tail_remaining - 1)
                    is_final = self._tail_remaining <= 0
                pts_ms = seq * 1000.0 / self._fps
            await self._wait_until(deadline)

            started = now_s()
            weights = await self._compute(samples, pts_ms)
            busy_ms = (now_s() - started) * 1000.0

            async with self._lock:
                if self._closed:
                    return None
                if self._epoch != epoch:
                    # A reset happened while inference was in flight: drop the
                    # stale result and recompute on the new timeline.
                    continue
                frame = EngineFrame(
                    seq=seq,
                    pts_ms=pts_ms,
                    epoch=epoch,
                    weights=clamp_weights(dict(weights)),
                    is_final=is_final,
                )
                self._next_index = seq + 1
                self._frames_emitted += 1
                self._infer_busy_ms += busy_ms
                overshoot = (now_s() - deadline) * 1000.0
                if overshoot > 1000.0 / self._fps:
                    self._late_frames += 1
                self._max_lateness_ms = max(self._max_lateness_ms, overshoot)
                return frame

    async def reset(self, epoch: int) -> None:
        if epoch < 0:
            raise ValueError("epoch must be non-negative")
        async with self._lock:
            if self._closed:
                return
            self._epoch = epoch
            self._reset_state_locked()
        await self._on_reset()

    async def aclose(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            self._started = False
        self._ring.clear()
        await self._on_close()

    def stats(self) -> dict[str, Any]:
        ring = self._ring.stats()
        average_busy = (
            self._infer_busy_ms / self._frames_emitted if self._frames_emitted else 0.0
        )
        return {
            "type": self.__class__.__name__,
            "fps": self._fps,
            "epoch": self._epoch,
            "frames_emitted": self._frames_emitted,
            "late_frames": self._late_frames,
            "max_lateness_ms": round(self._max_lateness_ms, 3),
            "avg_infer_ms": round(average_busy, 3),
            "audio": ring,
        }

    # -- helpers ------------------------------------------------------------
    _MAX_WAIT_ITERATIONS = 64

    async def _wait_until(self, deadline: float) -> None:
        """Wait until ``deadline`` without ever blocking the event loop.

        ``asyncio.sleep`` may return early (spurious timer wakeups, coarse OS
        timers), so a single sleep is not enough: returning early emits a frame
        ahead of the grid and pushes the next deadline further out, which shows
        up as bursty delivery. Re-checking the deadline in a loop keeps the
        emission grid stable while still yielding on every iteration.

        ``ENGINE_SPIN_WAIT_MS`` defaults to ``0.0``: any in-coroutine busy-wait
        would stall every other session on the loop. A non-zero value is only
        useful for single-session profiling.
        """
        spin = self._spin_wait_s
        if spin <= 0.0:
            for _ in range(self._MAX_WAIT_ITERATIONS):
                remaining = deadline - now_s()
                if remaining <= 0:
                    return
                await asyncio.sleep(remaining)
            return
        for _ in range(self._MAX_WAIT_ITERATIONS):
            remaining = deadline - now_s()
            if remaining <= 0:
                return
            if remaining > spin:
                await asyncio.sleep(remaining - spin)
                continue
            while now_s() < deadline:
                pass
            return

    def _reset_state_locked(self) -> None:
        self._next_index = 0
        self._t0 = None
        self._ended = False
        self._tail_remaining = 0
        self._consumed_samples = 0
        self._ring.clear()

    async def _compute(self, samples: np.ndarray, pts_ms: float) -> Mapping[str, float]:
        if self._latency_s > 0:
            return await self._executor.run(
                self._compute_with_latency, samples, pts_ms
            )
        return await self._executor.run(self._infer, samples, pts_ms)

    def _compute_with_latency(
        self, samples: np.ndarray, pts_ms: float
    ) -> Mapping[str, float]:
        """Simulate inference latency accurately inside a worker thread.

        Windows coarse timers make ``time.sleep`` overshoot by up to ~16 ms, so
        long waits sleep with a 15 ms margin and the remainder is spun.
        """
        target = now_s() + self._latency_s
        remaining = target - now_s()
        if remaining > 0.020:
            time.sleep(remaining - 0.015)
        while now_s() < target:
            pass
        return self._infer(samples, pts_ms)

    # -- subclass hooks -----------------------------------------------------
    @abstractmethod
    def _infer(self, samples: np.ndarray, pts_ms: float) -> Mapping[str, float]:
        """CPU inference over one frame worth of 16 kHz mono float32 audio."""

    async def _on_start(self, request: EngineStartRequest) -> None:
        """Optional async initialisation (model loading)."""

    async def _on_reset(self) -> None:
        """Optional extra reset work (backend state)."""

    async def _on_close(self) -> None:
        """Optional cleanup work (backend shutdown)."""
