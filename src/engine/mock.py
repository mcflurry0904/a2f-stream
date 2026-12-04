"""Pure-CPU mock engine: RMS driven jaw + deterministic periodic blinking.

The mock is intentionally simple but behaves like a real streaming model: it
consumes 16 kHz PCM, emits 60 FPS ARKit weights, supports barge-in resets and
flushes a zero-padded tail when upstream signals ``end``. Blink phase is derived
from the frame timestamp (not wall clock) so results are reproducible and reset
restarts the pattern.
"""

from __future__ import annotations

import math
import random
import time

import numpy as np

from configs.arkit import empty_weights
from configs.settings import Settings
from src.core.audio import rms
from src.core.executor import MediaExecutor
from src.engine.base import EngineStartRequest
from src.engine.streaming import StreamingA2FEngine

_ATTACK = 0.42
_RELEASE = 0.12


class MockA2FEngine(StreamingA2FEngine):
    def __init__(self, settings: Settings, executor: MediaExecutor) -> None:
        super().__init__(settings, executor)
        self._gain = settings.mock_jaw_gain
        self._base_blink_interval_s = settings.mock_blink_interval_s
        self._blink_interval_s = self._base_blink_interval_s
        self._blink_offset_s = 0.0
        self._smoothed = 0.0
        self._emotion: dict[str, float] = {}
        self._rng = random.Random(0)
        self._blink_count = 0
        self._in_blink = False
        self._peak_jaw = 0.0

    # -- lifecycle hooks ----------------------------------------------------
    async def _on_start(self, request: EngineStartRequest) -> None:
        self._emotion = dict(request.emotion_params)
        rate = max(0.2, min(2.0, 1.0 + self._emotion.get("blink_rate", 0.0)))
        self._blink_interval_s = max(0.25, self._base_blink_interval_s / rate)
        self._rng = random.Random(f"{request.session_id}:{time.time_ns()}")
        self._blink_offset_s = self._rng.uniform(0.0, self._blink_interval_s)
        self._smoothed = 0.0
        self._blink_count = 0
        self._in_blink = False
        self._peak_jaw = 0.0

    async def _on_reset(self) -> None:
        self._smoothed = 0.0
        self._in_blink = False
        self._blink_offset_s = self._rng.uniform(0.0, self._blink_interval_s)

    async def _on_close(self) -> None:
        self._smoothed = 0.0

    # -- inference ----------------------------------------------------------
    def _infer(self, samples: np.ndarray, pts_ms: float) -> dict[str, float]:
        level = rms(samples)
        coefficient = _ATTACK if level > self._smoothed else _RELEASE
        self._smoothed += (level - self._smoothed) * coefficient
        jaw = min(1.0, math.tanh(self._smoothed * self._gain))
        self._peak_jaw = max(self._peak_jaw, jaw)

        blink_left, blink_right = self._blink_pair(pts_ms / 1000.0)
        smile = _unit(self._emotion.get("smile", 0.0))
        brow = _unit(self._emotion.get("brow_raise", 0.0))
        funnel = _unit(self._emotion.get("mouth_funnel", 0.0))

        weights = empty_weights()
        weights["jawOpen"] = jaw
        weights["jawForward"] = 0.05 * jaw
        weights["mouthLowerDownLeft"] = 0.30 * jaw
        weights["mouthLowerDownRight"] = 0.30 * jaw
        weights["mouthUpperUpLeft"] = 0.12 * jaw
        weights["mouthUpperUpRight"] = 0.12 * jaw
        weights["mouthFunnel"] = min(1.0, 0.18 * jaw + 0.35 * funnel)
        weights["mouthPucker"] = 0.10 * funnel
        weights["mouthSmileLeft"] = min(1.0, 0.10 + 0.35 * smile)
        weights["mouthSmileRight"] = min(1.0, 0.10 + 0.35 * smile)
        weights["mouthDimpleLeft"] = 0.18 * smile
        weights["mouthDimpleRight"] = 0.18 * smile
        weights["cheekSquintLeft"] = min(1.0, 0.08 + 0.25 * smile)
        weights["cheekSquintRight"] = min(1.0, 0.08 + 0.25 * smile)
        weights["browInnerUp"] = min(1.0, 0.06 + 0.22 * brow + 0.10 * jaw)
        weights["browOuterUpLeft"] = 0.12 * brow
        weights["browOuterUpRight"] = 0.12 * brow
        weights["eyeBlinkLeft"] = blink_left
        weights["eyeBlinkRight"] = blink_right
        weights["eyeSquintLeft"] = 0.25 * blink_left
        weights["eyeSquintRight"] = 0.25 * blink_right
        weights["eyeWideLeft"] = 0.08 * (1.0 - blink_left)
        weights["eyeWideRight"] = 0.08 * (1.0 - blink_right)
        return weights

    def _blink_pair(self, media_time_s: float) -> tuple[float, float]:
        left = self._blink_value(media_time_s)
        right = self._blink_value(media_time_s - 0.012)
        if left > 0.05 and not self._in_blink:
            self._in_blink = True
            self._blink_count += 1
        elif left <= 0.05:
            self._in_blink = False
        return left, right

    def _blink_value(self, media_time_s: float) -> float:
        interval = self._blink_interval_s
        phase = (media_time_s + self._blink_offset_s) % interval
        blink_duration = min(0.16, interval * 0.35)
        if phase >= blink_duration:
            return 0.0
        return math.sin(math.pi * phase / blink_duration) ** 2

    # -- introspection ------------------------------------------------------
    def stats(self) -> dict[str, object]:
        payload = super().stats()
        payload["mock"] = {
            "smoothed_level": round(self._smoothed, 4),
            "peak_jaw": round(self._peak_jaw, 4),
            "blink_interval_s": round(self._blink_interval_s, 3),
            "blinks": self._blink_count,
            "latency_ms": round(self._latency_s * 1000.0, 2),
        }
        return payload


def _unit(value: float) -> float:
    """Project an emotion parameter in [-1, 1] onto [0, 1]."""
    return min(1.0, max(0.0, float(value)))
