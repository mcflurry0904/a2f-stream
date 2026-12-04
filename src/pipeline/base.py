"""Pipeline contracts: renderer, headless pipeline and stream publishers.

Pipeline 2 (headless) is composed of:

* an :class:`EngineFrame` producer (``BaseA2FEngine``),
* a :class:`BaseRenderer` that turns weights into RGB frames,
* a :class:`BaseStreamPublisher` that pushes video + audio packets to a
  destination (WebRTC channel today, RTMP/WHIP later).

The three parts share one media clock origin so A/V stay in sync (see
``docs/ARCHITECTURE.md`` section "PTS sync").
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from configs.settings import Settings
from src.core.media import AudioPacket, VideoPacket


@dataclass(frozen=True, slots=True)
class RenderFrame:
    width: int
    height: int
    rgb: bytes
    pts_ms: float
    epoch: int = 0

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("frame dimensions must be positive")
        if len(self.rgb) != self.width * self.height * 3:
            raise ValueError("rgb payload does not match the frame dimensions")
        if self.pts_ms < 0:
            raise ValueError("pts_ms must be non-negative")
        if self.epoch < 0:
            raise ValueError("epoch must be non-negative")


class BaseRenderer(ABC):
    """Turns ARKit weights into RGB video frames at a fixed frame rate."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    @abstractmethod
    def width(self) -> int: ...

    @property
    @abstractmethod
    def height(self) -> int: ...

    @property
    @abstractmethod
    def fps(self) -> int: ...

    @abstractmethod
    async def render(self, weights: Mapping[str, float], pts_ms: float, epoch: int) -> RenderFrame:
        """Render one frame; CPU work MUST run off the event loop.

        ``epoch`` must be copied into :class:`RenderFrame` so that the publisher
        can drop frames produced before a barge-in.
        """

    @abstractmethod
    async def aclose(self) -> None:
        """Release render surfaces / worker processes (idempotent)."""

    @abstractmethod
    def stats(self) -> dict[str, Any]:
        """Render counters for ``/metrics``."""


class HeadlessMediaPipeline(Protocol):
    """The part of pipeline 2 that :class:`src.core.session.SessionContext` uses.

    ``epoch`` is always supplied by the session (single source of truth); the
    pipeline never keeps its own counter. ``update_weights`` tags the current
    frames and ``reset(epoch)`` invalidates anything rendered before the bump.
    """

    async def start(self) -> None: ...

    def update_weights(
        self, weights: Mapping[str, float], pts_ms: float, epoch: int
    ) -> None: ...

    async def push_audio(self, pcm: bytes, sample_rate: int, channels: int) -> None: ...

    async def reset(self, epoch: int) -> None: ...

    async def aclose(self) -> None: ...

    def stats(self) -> dict[str, Any]: ...


class BaseStreamPublisher(ABC):
    """Transport-specific media sink (WebRTC now, RTMP/WHIP later).

    Implementations own no renderer state; they only publish packets into the
    destination. ``has_subscribers`` lets the headless pipeline skip rendering
    work while nobody is watching.
    """

    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id

    @property
    @abstractmethod
    def has_subscribers(self) -> bool: ...

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def push_video(self, packet: VideoPacket) -> None: ...

    @abstractmethod
    async def push_audio(self, packet: AudioPacket) -> None: ...

    @abstractmethod
    async def aclose(self) -> None: ...

    @abstractmethod
    def stats(self) -> dict[str, Any]: ...
