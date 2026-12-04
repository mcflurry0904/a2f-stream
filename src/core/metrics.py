"""In-process metrics: ``MetricsSink`` protocol plus a thread-safe registry.

A registry instance is created per FastAPI app (never globally) so tests and
embedded deployments stay isolated.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Iterable, Protocol, runtime_checkable

from src.core.clock import now_s


@runtime_checkable
class MetricsSink(Protocol):
    """Minimal instrumentation surface used by the streaming hot path."""

    def inc(self, name: str, value: float = 1.0) -> None: ...

    def set_gauge(self, name: str, value: float) -> None: ...

    def add_gauge(self, name: str, delta: float) -> float: ...

    def observe(self, name: str, value_ms: float) -> None: ...

    def snapshot(self) -> dict[str, Any]: ...


@dataclass
class LatencyStats:
    count: int = 0
    total_ms: float = 0.0
    max_ms: float = 0.0
    last_ms: float = 0.0

    def observe(self, value_ms: float) -> None:
        value = max(0.0, float(value_ms))
        self.count += 1
        self.total_ms += value
        self.max_ms = max(self.max_ms, value)
        self.last_ms = value

    def as_dict(self) -> dict[str, float | int]:
        average = self.total_ms / self.count if self.count else 0.0
        return {
            "count": self.count,
            "avg_ms": round(average, 3),
            "max_ms": round(self.max_ms, 3),
            "last_ms": round(self.last_ms, 3),
        }


class MetricsRegistry:
    """Thread-safe counters, gauges and latency summaries."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, float] = defaultdict(float)
        self._gauges: dict[str, float] = {}
        self._timings: dict[str, LatencyStats] = defaultdict(LatencyStats)
        self._started_at = now_s()

    def inc(self, name: str, value: float = 1.0) -> None:
        with self._lock:
            self._counters[name] += value

    def set_gauge(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = float(value)

    def add_gauge(self, name: str, delta: float) -> float:
        with self._lock:
            value = self._gauges.get(name, 0.0) + float(delta)
            self._gauges[name] = value
            return value

    def get_counter(self, name: str) -> float:
        with self._lock:
            return self._counters.get(name, 0.0)

    def get_gauge(self, name: str) -> float:
        with self._lock:
            return self._gauges.get(name, 0.0)

    def observe(self, name: str, value_ms: float) -> None:
        with self._lock:
            self._timings[name].observe(value_ms)

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._timings.clear()
            self._started_at = now_s()

    @property
    def uptime_s(self) -> float:
        return now_s() - self._started_at

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = {name: _round(value) for name, value in sorted(self._counters.items())}
            gauges = {name: _round(value) for name, value in sorted(self._gauges.items())}
            timings = {name: stats.as_dict() for name, stats in sorted(self._timings.items())}
            uptime = now_s() - self._started_at
        return {
            "timestamp": time.time(),
            "uptime_s": round(uptime, 3),
            "counters": counters,
            "gauges": gauges,
            "timings": timings,
        }

    def render_prometheus(self, extra_gauges: Iterable[tuple[str, float]] = ()) -> str:
        snapshot = self.snapshot()
        lines: list[str] = []
        for name, value in snapshot["counters"].items():
            lines.append(f"a2f_{name} {value}")
        for name, value in snapshot["gauges"].items():
            lines.append(f"a2f_{name} {value}")
        for name, value in extra_gauges:
            lines.append(f"a2f_{name} {_round(value)}")
        return "\n".join(lines) + "\n"


class SlidingFpsMeter:
    """Event rate over a sliding wall-clock window."""

    def __init__(self, window_s: float = 1.0, max_samples: int = 4096) -> None:
        if window_s <= 0:
            raise ValueError("window_s must be positive")
        self._window_s = window_s
        self._samples: deque[float] = deque(maxlen=max_samples)
        self._lock = threading.Lock()

    def tick(self, now: float | None = None) -> None:
        stamp = now_s() if now is None else now
        with self._lock:
            self._samples.append(stamp)
            while self._samples and stamp - self._samples[0] > self._window_s:
                self._samples.popleft()

    def rate(self, now: float | None = None) -> float:
        stamp = now_s() if now is None else now
        with self._lock:
            while self._samples and stamp - self._samples[0] > self._window_s:
                self._samples.popleft()
            if len(self._samples) < 2:
                return 0.0
            first, last = self._samples[0], self._samples[-1]
            if last <= first:
                return 0.0
            return (len(self._samples) - 1) / (last - first)

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()


def _round(value: float) -> float | int:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return round(float(value), 4)
