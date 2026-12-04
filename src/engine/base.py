"""Audio2Face engine contract (see AGENT.md: isolate third-party SDKs).

An engine turns a stream of 16 kHz / 16-bit / mono PCM packets into 60 FPS
ARKit weights. Both the local mock engine and the cloud NVIDIA Audio2Face-3D
engine implement this interface; nothing above this layer knows which one runs.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from configs.settings import Settings


class EngineError(RuntimeError):
    """Base class for engine failures."""


class EngineUnavailableError(EngineError):
    """The backend / model / GPU runtime could not be loaded."""


class EngineStateError(EngineError):
    """The engine was used before ``start`` or after ``aclose``."""


@dataclass(frozen=True, slots=True)
class EngineStartRequest:
    session_id: str
    sample_rate: int
    channels: int
    fps: int
    model_id: str | None = None
    model_path: Path | None = None
    emotion_params: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EngineFrame:
    """One blendshape sample.

    Invariants enforced by the engine and re-checked by
    :class:`src.schemas.protocol.BlendshapeFrame` before it reaches a client:

    * ``weights`` contains exactly the 52 canonical ARKit names, clamped to
      ``[0, 1]``,
    * ``pts_ms == seq * 1000 / fps`` on the current epoch's timeline,
    * ``seq`` restarts at ``0`` after every ``reset`` and never decreases,
    * exactly one frame per session is emitted with ``is_final=True``, after
      which :meth:`BaseA2FEngine.read_frame` returns ``None``.
    """

    seq: int
    pts_ms: float
    epoch: int
    weights: Mapping[str, float]
    is_final: bool = False

    def __post_init__(self) -> None:
        if self.seq < 0:
            raise ValueError("seq must be non-negative")
        if self.pts_ms < 0:
            raise ValueError("pts_ms must be non-negative")
        if self.epoch < 0:
            raise ValueError("epoch must be non-negative")


class BaseA2FEngine(ABC):
    """Streaming audio -> 60 FPS ARKit weights.

    Lifecycle::

        engine = create_engine(settings)          # no heavy imports yet
        await engine.start(request)               # load model / backend
        await engine.feed_audio(chunk)            # 0..N times, any packet size
        frame = await engine.read_frame()         # call at ~fps until None
        await engine.reset(epoch)                 # barge-in, idempotent
        await engine.aclose()                     # idempotent

    Rules:

    * ``feed_audio`` and ``read_frame`` are called from different tasks; an
      implementation must be safe for that and must never block the event loop.
      Blocking inference runs in a :class:`src.core.execution.TaskExecutor`.
    * Buffered audio is bounded (``settings.engine_max_queue_seconds``) and
      drops the oldest samples under back-pressure.
    * ``epoch`` belongs to :class:`src.core.session.SessionContext`, not to the
      engine: ``reset(epoch)`` stores the supplied value and every subsequent
      :class:`EngineFrame` carries it. The engine must never increment an epoch
      on its own, otherwise the session, engine and media channel would drift.
    * ``reset`` must not wait for an in-flight inference: it adopts the new
      epoch, clears the input ring and restarts ``seq``/``pts_ms`` at zero.
      Frames produced for an older epoch are discarded by the pipeline.
    * ``end_stream`` flushes the remaining audio plus a zero-padded tail
      (``settings.mock_tail_padding_ms``) and marks the final frame.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    @abstractmethod
    def fps(self) -> int:
        """Frame rate of the generated blendshape stream (target: 60)."""

    @property
    @abstractmethod
    def analysis_sample_rate(self) -> int:
        """Sample rate the engine consumes internally (16 kHz for A2F-3D)."""

    @abstractmethod
    async def start(self, request: EngineStartRequest) -> None:
        """Prepare the backend and load ``request.model_path`` if required."""

    @abstractmethod
    async def feed_audio(self, pcm: bytes) -> int:
        """Queue one PCM packet; returns the number of mono samples accepted."""

    @abstractmethod
    async def end_stream(self) -> None:
        """Signal end of input so the engine can flush its padded tail."""

    @abstractmethod
    async def read_frame(self) -> EngineFrame | None:
        """Return the next frame, or ``None`` after the final frame."""

    @abstractmethod
    async def reset(self, epoch: int) -> None:
        """Adopt ``epoch`` and drop buffered audio; restart sequence numbers.

        ``epoch`` is supplied by the session (single source of truth). The engine
        MUST use exactly this value for every frame emitted afterwards and MUST
        NOT maintain a second counter.
        """

    @abstractmethod
    async def aclose(self) -> None:
        """Release every owned resource (threads, CUDA context, TRT engines)."""

    @abstractmethod
    def stats(self) -> dict[str, Any]:
        """Engine counters for ``/metrics`` (queues, drops, inference time)."""
