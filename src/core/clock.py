"""Media clock helpers.

Every session shares one monotonic origin so audio sample counts and video frame
indexes map onto a single millisecond timeline (see docs/ARCHITECTURE.md §8).

``time.perf_counter()`` is used instead of ``time.monotonic()`` because on
Windows the latter only ticks ~65 times per second, which is far too coarse to
pace a 60 FPS stream or to measure sub-100 ms reset latency.
"""

from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass, field

_timer_period_active = False


def now_s() -> float:
    """High-resolution monotonic timestamp in seconds."""
    return time.perf_counter()


def enable_high_resolution_timer(period_ms: int = 1) -> bool:
    """Request a 1 ms OS timer on Windows.

    Without it the Windows scheduler quantises sleeps to ~15.6 ms, which shows up
    as bursty 60 FPS delivery and sub-millisecond metrics reading as 0.0. Since
    Windows 10 2004 the request is scoped to this process.
    """
    global _timer_period_active
    if _timer_period_active:
        return True
    if not sys.platform.startswith("win"):
        return False
    try:
        winmm = ctypes.WinDLL("winmm")
        if winmm.timeBeginPeriod(period_ms) == 0:
            _timer_period_active = True
            return True
    except Exception:  # pragma: no cover - non-fatal
        pass
    return False


def disable_high_resolution_timer() -> None:
    """Release the timer resolution request (no-op outside Windows)."""
    global _timer_period_active
    if not _timer_period_active:
        return
    try:
        winmm = ctypes.WinDLL("winmm")
        winmm.timeEndPeriod(1)
    except Exception:  # pragma: no cover - non-fatal
        pass
    _timer_period_active = False


def frame_pts_ms(index: int, fps: int) -> float:
    """Exact timestamp of frame ``index`` on the media timeline."""
    if fps <= 0:
        raise ValueError("fps must be positive")
    return index * 1000.0 / fps


def frames_for_ms(duration_ms: float, fps: int) -> int:
    """Number of frames covering ``duration_ms`` at ``fps``."""
    if fps <= 0:
        raise ValueError("fps must be positive")
    return int(round(max(0.0, duration_ms) * fps / 1000.0))


@dataclass
class MediaClock:
    """High-resolution clock to media-time mapping."""

    _t0: float = field(default_factory=now_s)

    def reset(self) -> None:
        self._t0 = now_s()

    def elapsed_ms(self) -> float:
        return max(0.0, (now_s() - self._t0) * 1000.0)

    def elapsed_ms_at(self, now: float) -> float:
        return max(0.0, (now - self._t0) * 1000.0)

    @property
    def origin(self) -> float:
        return self._t0
