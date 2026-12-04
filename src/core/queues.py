"""Bounded-queue contract and the reset / back-pressure rules.

AGENT.md forbids unbounded streaming buffers. Every audio, weight, video or RTP
queue therefore implements this protocol with a fixed ``maxsize`` and the
``DROP_OLDEST`` policy, incrementing ``dropped`` on every eviction.

Reset (barge-in) rules
----------------------
1. A ``reset`` increments the session epoch *before* touching any buffer, so
   frames produced for the old epoch are identifiable and can be discarded.
2. All buffers owned by the session (engine input ring, headless audio ring,
   channel subscriber queues, pending outbound frames) are cleared in O(size)
   by dropping references; nothing is drained frame by frame.
3. Reset never waits for an in-flight inference. The engine may finish the
   current inference, but the resulting frame carries the old epoch and is
   dropped by the sender.
4. The reset acknowledgement is sent only after every buffer has been cleared,
   which keeps the observable reset latency well inside the 100 ms budget
   required by SPEC.md phase 2.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, TypeVar, TypedDict, runtime_checkable

T = TypeVar("T")


class DropPolicy(StrEnum):
    """Back-pressure strategy for a bounded streaming buffer."""

    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"
    BLOCK = "block"


#: Only this policy is allowed on real-time audio/video paths.
STREAMING_DROP_POLICY: DropPolicy = DropPolicy.DROP_OLDEST


class QueueSnapshot(TypedDict):
    name: str
    maxsize: int
    size: int
    dropped: int
    closed: bool


@runtime_checkable
class BoundedQueue(Protocol[T]):
    """Fixed-capacity FIFO with observable evictions.

    ``put_nowait`` MUST never raise ``QueueFull``; it evicts according to the
    policy and returns the number of items that were dropped.
    """

    @property
    def name(self) -> str: ...

    @property
    def maxsize(self) -> int: ...

    @property
    def dropped(self) -> int: ...

    @property
    def closed(self) -> bool: ...

    def __len__(self) -> int: ...

    def put_nowait(self, item: T) -> int: ...

    def get_nowait(self) -> T | None: ...

    async def get(self) -> T | None:
        """Await the next item, or ``None`` once the queue is closed."""

    def clear(self) -> int:
        """Drop every pending item and return how many were removed."""

    def close(self) -> None: ...

    def snapshot(self) -> QueueSnapshot: ...
