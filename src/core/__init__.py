"""Core runtime: audio helpers, clock, executor, metrics, models, sessions.

Layering rule (enforced by ``scripts/check_phase1.py``): this package may import
``configs`` and ``src.schemas`` only -- never ``src.engine`` / ``src.pipeline`` /
``src.rtc`` at runtime.
"""

from src.core.audio import (
    AudioChunker,
    AudioRingBuffer,
    mono_float32_to_pcm16le,
    pcm16le_to_mono_float32,
    resample_linear,
    rms,
)
from src.core.clock import (
    MediaClock,
    disable_high_resolution_timer,
    enable_high_resolution_timer,
    frame_pts_ms,
    frames_for_ms,
    now_s,
)
from src.core.execution import ExecutorSaturatedError, TaskExecutor
from src.core.executor import MediaExecutor
from src.core.media import AudioPacket, MediaResetReport, VideoPacket
from src.core.metrics import MetricsRegistry, MetricsSink, SlidingFpsMeter
from src.core.models import (
    GlbInfo,
    ModelError,
    ModelFormatError,
    ModelNotFoundError,
    ModelPathError,
    inspect_glb,
    list_models,
    resolve_model_path,
)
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
from src.core.session_manager import (
    DuplicateSessionError,
    SessionLimitError,
    SessionManager,
)

__all__ = [
    "EPOCH_START",
    "STREAMING_DROP_POLICY",
    "AudioChunker",
    "AudioPacket",
    "AudioRingBuffer",
    "BoundedQueue",
    "DropPolicy",
    "DuplicateSessionError",
    "ExecutorSaturatedError",
    "GlbInfo",
    "MediaClock",
    "MediaExecutor",
    "MediaResetReport",
    "MediaResetter",
    "MetricsRegistry",
    "MetricsSink",
    "ModelError",
    "ModelFormatError",
    "ModelNotFoundError",
    "ModelPathError",
    "QueueSnapshot",
    "SessionContext",
    "SessionLimitError",
    "SessionManager",
    "SessionResetResult",
    "SessionStats",
    "SlidingFpsMeter",
    "TaskExecutor",
    "VideoPacket",
    "disable_high_resolution_timer",
    "enable_high_resolution_timer",
    "frame_pts_ms",
    "frames_for_ms",
    "inspect_glb",
    "list_models",
    "mono_float32_to_pcm16le",
    "now_s",
    "pcm16le_to_mono_float32",
    "resample_linear",
    "resolve_model_path",
    "rms",
]
