"""Media bus and WebRTC signaling contracts.

The channel abstraction is how both pipelines share the same ``/tv`` player:

* pipeline 1 (workbench) attaches a browser-published canvas + audio track,
* pipeline 2 (headless) publishes rendered frames + muxed audio,
* a subscriber only ever sees ``(channel_id, WebRTC tracks)`` and never knows
  which pipeline produced the media.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, TypeVar

from src.core.media import AudioPacket, MediaResetReport, VideoPacket
from src.schemas.protocol import ChannelKind, SignalingRole

T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)


class MediaSubscription(Protocol[T_co]):
    """One consumer's bounded view of a broadcaster."""

    @property
    def subscription_id(self) -> str: ...

    @property
    def pending(self) -> int: ...

    @property
    def dropped(self) -> int: ...

    async def recv(self) -> T_co | None:
        """Next packet, or ``None`` once the channel is closed."""

    def recv_nowait(self) -> T_co | None: ...

    def close(self) -> None: ...


class MediaBroadcaster(Protocol[T]):
    """Fan-out with a bounded, drop-oldest queue per subscriber."""

    @property
    def name(self) -> str: ...

    @property
    def maxsize(self) -> int: ...

    @property
    def dropped(self) -> int: ...

    @property
    def subscriber_count(self) -> int: ...

    @property
    def closed(self) -> bool: ...

    def subscribe(self, subscription_id: str) -> MediaSubscription[T]: ...

    def unsubscribe(self, subscription_id: str) -> None: ...

    def publish(self, packet: T) -> int:
        """Publish a packet; returns the number of dropped (oldest) packets."""

    def clear(self) -> int:
        """Drop all pending packets for every subscriber."""

    def close(self) -> None: ...

    def stats(self) -> dict[str, int]: ...


@dataclass(slots=True)
class ChannelSubscription:
    subscription_id: str
    video: MediaSubscription[VideoPacket] | None = None
    audio: MediaSubscription[AudioPacket] | None = None

    def close(self) -> None:
        if self.video is not None:
            self.video.close()
        if self.audio is not None:
            self.audio.close()


class MediaChannel(ABC):
    """One addressable A/V stream, published by one peer and read by many.

    ``MediaChannel`` satisfies :class:`src.core.session.MediaResetter`
    structurally, so ``SessionContext`` can invalidate media after a barge-in
    without ``src.core`` importing this module at runtime.
    """

    @property
    @abstractmethod
    def channel_id(self) -> str: ...

    @property
    @abstractmethod
    def publish_kind(self) -> ChannelKind: ...

    @property
    @abstractmethod
    def publisher_id(self) -> str | None: ...

    @property
    @abstractmethod
    def publisher_online(self) -> bool: ...

    @property
    @abstractmethod
    def subscriber_count(self) -> int: ...

    @property
    @abstractmethod
    def video_ready(self) -> bool: ...

    @property
    @abstractmethod
    def audio_ready(self) -> bool: ...

    @property
    @abstractmethod
    def video(self) -> MediaBroadcaster[VideoPacket]: ...

    @property
    @abstractmethod
    def audio(self) -> MediaBroadcaster[AudioPacket]: ...

    @abstractmethod
    def elapsed_ms(self) -> float:
        """Milliseconds since the channel's media origin (shared by A and V)."""

    @abstractmethod
    def subscribe(self) -> ChannelSubscription: ...

    @abstractmethod
    def unsubscribe(self, subscription: ChannelSubscription) -> None: ...

    @abstractmethod
    def set_publisher(self, peer_id: str, kind: ChannelKind) -> None: ...

    @abstractmethod
    def clear_publisher(self, peer_id: str | None = None) -> None: ...

    @abstractmethod
    def reset_media(self, epoch: int) -> MediaResetReport:
        """Invalidate queued media for ``epoch`` (barge-in).

        Called by :meth:`src.core.session.SessionContext.reset` for **both**
        pipelines: pipeline 1 attaches the browser relay's channel, pipeline 2
        attaches the headless publisher's channel. Implementations clear every
        subscriber queue (``MediaBroadcaster.clear``) and return how much was
        dropped; packets already in flight are additionally rejected by the
        epoch check on the consumer side.
        """

    @abstractmethod
    def touch(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def stats(self) -> dict[str, Any]: ...


class ChannelRegistry(Protocol):
    def get(self, channel_id: str) -> MediaChannel | None: ...

    def get_or_create(
        self, channel_id: str, publish_kind: ChannelKind = "pending"
    ) -> MediaChannel: ...

    def remove(self, channel_id: str) -> None: ...

    def sweep(self, idle_seconds: float = 30.0) -> list[str]: ...

    def snapshot(self) -> list[dict[str, Any]]: ...

    def close_all(self) -> None: ...


class SignalingSender(Protocol):
    async def __call__(self, payload: Mapping[str, Any]) -> None: ...


class SignalingPeer(Protocol):
    @property
    def peer_id(self) -> str: ...

    @property
    def role(self) -> SignalingRole: ...

    @property
    def channel_id(self) -> str: ...

    async def handle_offer(self, sdp: str) -> str:
        """Apply the remote offer and return the local answer SDP."""

    async def add_remote_ice(self, candidate: Mapping[str, Any]) -> None: ...

    async def close(self, reason: str = "closed") -> None: ...

    def stats(self) -> dict[str, Any]: ...


class SignalingHub(Protocol):
    def create_peer(
        self, role: SignalingRole, channel_id: str, sender: SignalingSender
    ) -> SignalingPeer: ...

    def notify_channel_state(self, channel: MediaChannel) -> None: ...

    async def aclose(self) -> None: ...

    def snapshot(self) -> list[dict[str, Any]]: ...
