"""Off-event-loop execution contract.

CPU-heavy work (engine inference, resampling of large packets, image rendering)
must run in a dedicated thread pool or worker process. Coroutines only ever
``await`` the executor; they never call the blocking function inline.
"""

from __future__ import annotations

from typing import Callable, Protocol, TypeVar, runtime_checkable

T = TypeVar("T")


@runtime_checkable
class TaskExecutor(Protocol):
    @property
    def max_workers(self) -> int: ...

    async def run(self, func: Callable[..., T], *args: object) -> T: ...

    def shutdown(self, wait: bool = False) -> None: ...


class ExecutorSaturatedError(RuntimeError):
    """Raised when an optional task cannot be admitted without unbounded growth."""
