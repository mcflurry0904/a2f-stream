"""Metrics sink contract.

Concrete implementations live in phase 2; every service only depends on this
protocol so instrumentation never introduces import cycles.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class MetricsSink(Protocol):
    def inc(self, name: str, value: float = 1.0) -> None: ...

    def set_gauge(self, name: str, value: float) -> None: ...

    def add_gauge(self, name: str, delta: float) -> float: ...

    def observe(self, name: str, value_ms: float) -> None: ...

    def snapshot(self) -> dict[str, Any]: ...
