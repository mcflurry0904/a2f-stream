"""Dedicated thread pool for CPU work that must never block the event loop.

Implements :class:`src.core.execution.TaskExecutor`.
"""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable, TypeVar

T = TypeVar("T")


class MediaExecutor:
    """Bounded ``ThreadPoolExecutor`` wrapper with asyncio helpers."""

    def __init__(self, max_workers: int | None = None, prefix: str = "a2f") -> None:
        if max_workers is None:
            max_workers = max(2, min(8, os.cpu_count() or 2))
        if max_workers <= 0:
            raise ValueError("max_workers must be positive")
        self._max_workers = max_workers
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=prefix)

    @property
    def max_workers(self) -> int:
        return self._max_workers

    async def run(self, func: Callable[..., T], *args: object) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, func, *args)

    def submit(self, func: Callable[..., T], *args: object) -> "Future[T]":
        return self._pool.submit(func, *args)

    def shutdown(self, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=True)

    def __enter__(self) -> "MediaExecutor":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.shutdown(wait=True)
