"""Core contracts shared by every layer.

Runtime code may import this package; the package itself only imports
``configs`` and ``schemas`` and never the engine/pipeline/rtc implementations.
"""

from src.core.execution import ExecutorSaturatedError, TaskExecutor
from src.core.media import AudioPacket, MediaResetReport, VideoPacket
from src.core.metrics import MetricsSink
from src.core.queues import (
    STREAMING_DROP_POLICY,
    BoundedQueue,
    DropPolicy,
    QueueSnapshot,
)
from src.core.session import (
    EPOCH_START,
    MediaResetter,
    SessionContext,
    SessionResetResult,
    SessionStats,
)

__all__ = [
    "EPOCH_START",
    "STREAMING_DROP_POLICY",
    "AudioPacket",
    "BoundedQueue",
    "DropPolicy",
    "ExecutorSaturatedError",
    "MediaResetReport",
    "MediaResetter",
    "MetricsSink",
    "QueueSnapshot",
    "SessionContext",
    "SessionResetResult",
    "SessionStats",
    "TaskExecutor",
    "VideoPacket",
]
