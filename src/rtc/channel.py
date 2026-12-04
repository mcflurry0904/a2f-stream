"""Media bus implementation: bounded broadcasters, channels and the registry.

Both pipelines converge here (docs/ARCHITECTURE.md §7):

* pipeline 1 relays browser-captured media into a channel,
* pipeline 2 (phase 4) will publish rendered frames into a channel,
* ``/tv`` subscribers only see ``channel_id`` + WebRTC tracks.

Every broadcaster is bounded and drops the oldest packet under back-pressure, so
a slow subscriber can never grow memory without limit (AGENT.md red line).
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from configs.settings import Settings
from src.core.clock import now_s
from src.core.media import AudioPacket, MediaResetReport, VideoPacket
from src.rtc.base import (
    ChannelSubscription,
    MediaBroadcaster,
    MediaChannel,
    MediaSubscription,
)
from src.schemas.protocol import ChannelKind

T = TypeVar("T")


@dataclass(frozen=True)
class _Queued(Generic[T]):
    epoch: int
    packet: T


class _Subscription(Generic[T]):
    """One consumer attached to a :class:`BoundedBroadcaster`.

    The broadcaster is single-loop by contract: ``publish`` may be called from a
    worker thread, but consumers await in the app event loop. ``wake()`` therefore
    dispatches through ``loop.call_soon_threadsafe`` whenever it is not already
    running on the bound loop.
    """

    def __init__(
        self,
        broadcaster: "BoundedBroadcaster[T]",
        subscription_id: str,
        lock: threading.Lock,
    ) -> None:
        self._broadcaster = broadcaster
        self._subscription_id = subscription_id
        self._lock = lock
        self._queue: deque[_Queued[T]] = deque()
        self._closed = False
        self._event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._consumed_dropped = 0

    @property
    def subscription_id(self) -> str:
        return self._subscription_id

    @property
    def pending(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._consumed_dropped

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_event(self) -> asyncio.Event:
        if self._event is None:
            self._loop = asyncio.get_running_loop()
            self._event = asyncio.Event()
        return self._event

    def wake(self) -> None:
        """Wake a waiting consumer, crossing threads if necessary."""
        event = self._event
        loop = self._loop
        if event is None or loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            event.set()
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # pragma: no cover - loop already closed
            pass

    def pop(self) -> tuple[int, T] | None:
        with self._lock:
            if self._closed or not self._queue:
                return None
            item = self._queue.popleft()
            return item.epoch, item.packet

    def recv_nowait(self) -> T | None:
        popped = self.pop()
        return None if popped is None else popped[1]

    def recv_nowait_epoch(self) -> tuple[int, T] | None:
        return self.pop()

    async def recv(self) -> T | None:
        """Await the next packet, or ``None`` once unsubscribed/closed."""
        event = self._ensure_event()
        while True:
            popped = self.pop()
            if popped is not None:
                return popped[1]
            if self._closed or self._broadcaster.closed:
                return None
            event.clear()
            if self.pending:  # published between pop() and clear()
                continue
            await event.wait()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._queue.clear()
        self.wake()


class BoundedBroadcaster(MediaBroadcaster[T]):
    """Fan-out with one bounded drop-oldest queue per subscriber."""

    def __init__(self, maxsize: int, name: str = "broadcaster") -> None:
        if maxsize <= 0:
            raise ValueError("maxsize must be positive")
        self._maxsize = maxsize
        self._name = name
        self._lock = threading.Lock()
        self._subs: dict[str, _Subscription[T]] = {}
        self._dropped = 0
        self._published = 0
        self._closed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def maxsize(self) -> int:
        return self._maxsize

    @property
    def dropped(self) -> int:
        return self._dropped

    @property
    def published(self) -> int:
        return self._published

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    @property
    def closed(self) -> bool:
        return self._closed

    def subscribe(self, subscription_id: str) -> MediaSubscription[T]:
        with self._lock:
            if self._closed:
                raise RuntimeError(f"{self._name} is closed")
            if subscription_id in self._subs:
                raise ValueError(f"duplicate subscription {subscription_id}")
            subscription: _Subscription[T] = _Subscription(self, subscription_id, self._lock)
            self._subs[subscription_id] = subscription
        return subscription

    def unsubscribe(self, subscription_id: str) -> None:
        with self._lock:
            subscription = self._subs.pop(subscription_id, None)
        if subscription is not None:
            subscription.close()

    def publish(self, packet: T) -> int:
        """Publish a packet stamped with its own ``epoch`` attribute."""
        return self.publish_epoch(packet, getattr(packet, "epoch", 0))

    def publish_epoch(self, packet: T, epoch: int) -> int:
        """Publish with an explicit epoch (channels own the authoritative value).

        Safe to call from a worker thread: the queue mutation happens under the
        broadcaster lock and consumers are woken via their bound loop.
        """
        with self._lock:
            if self._closed:
                return 0
            self._published += 1
            dropped = 0
            subscriptions = list(self._subs.values())
            for subscription in subscriptions:
                queue = subscription._queue
                if len(queue) >= self._maxsize:
                    queue.popleft()
                    self._dropped += 1
                    subscription._consumed_dropped += 1
                    dropped += 1
                queue.append(_Queued(epoch=epoch, packet=packet))
        for subscription in subscriptions:
            subscription.wake()
        return dropped

    def clear(self) -> int:
        with self._lock:
            cleared = sum(len(sub._queue) for sub in self._subs.values())
            for subscription in self._subs.values():
                subscription._queue.clear()
            return cleared

    def clear_stale(self, epoch: int) -> tuple[int, int]:
        """Drop queued packets older than ``epoch``; returns (packets, subscribers)."""
        with self._lock:
            packets = 0
            subscribers = 0
            for subscription in self._subs.values():
                queue = subscription._queue
                if not queue:
                    continue
                kept = deque(item for item in queue if item.epoch >= epoch)
                removed = len(queue) - len(kept)
                if removed:
                    packets += removed
                    subscribers += 1
                    queue.clear()
                    queue.extend(kept)
            self._dropped += packets
            return packets, subscribers

    def close(self) -> None:
        with self._lock:
            self._closed = True
            subscriptions = list(self._subs.values())
            self._subs.clear()
        for subscription in subscriptions:
            subscription.close()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "subscribers": len(self._subs),
                "maxsize": self._maxsize,
                "pending": sum(len(sub._queue) for sub in self._subs.values()),
                "published": self._published,
                "dropped": self._dropped,
            }


class InMemoryMediaChannel(MediaChannel):
    """Addressable A/V stream backed by two bounded broadcasters."""

    def __init__(
        self,
        channel_id: str,
        *,
        video_queue_size: int = 8,
        audio_queue_size: int = 32,
        subscriber_limit: int = 16,
        publish_kind: ChannelKind = "pending",
    ) -> None:
        if not channel_id:
            raise ValueError("channel_id must not be empty")
        self._channel_id = channel_id
        self._publish_kind: ChannelKind = publish_kind
        self._publisher_id: str | None = None
        self._publisher_online = False
        self._subscriber_limit = subscriber_limit
        self._video: BoundedBroadcaster[VideoPacket] = BoundedBroadcaster(
            video_queue_size, name=f"{channel_id}:video"
        )
        self._audio: BoundedBroadcaster[AudioPacket] = BoundedBroadcaster(
            audio_queue_size, name=f"{channel_id}:audio"
        )
        self._subscriptions: dict[str, ChannelSubscription] = {}
        self._lock = threading.Lock()
        self._t0 = now_s()
        self.created_at = now_s()
        self.last_activity = self.created_at
        self.epoch = 0

    # -- identity -----------------------------------------------------------
    @property
    def channel_id(self) -> str:
        return self._channel_id

    @property
    def publish_kind(self) -> ChannelKind:
        return self._publish_kind

    @property
    def publisher_id(self) -> str | None:
        return self._publisher_id

    @property
    def publisher_online(self) -> bool:
        return self._publisher_online

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscriptions)

    @property
    def video_ready(self) -> bool:
        return self._video.published > 0

    @property
    def audio_ready(self) -> bool:
        return self._audio.published > 0

    @property
    def video(self) -> BoundedBroadcaster[VideoPacket]:
        return self._video

    @property
    def audio(self) -> BoundedBroadcaster[AudioPacket]:
        return self._audio

    def elapsed_ms(self) -> float:
        return max(0.0, (now_s() - self._t0) * 1000.0)

    # -- lifecycle ----------------------------------------------------------
    def touch(self) -> None:
        self.last_activity = now_s()

    def subscribe(self) -> ChannelSubscription:
        subscription_id = uuid.uuid4().hex[:12]
        with self._lock:
            if len(self._subscriptions) >= self._subscriber_limit:
                raise RuntimeError("channel subscriber limit reached")
            subscription = ChannelSubscription(subscription_id=subscription_id)
            subscription.video = self._video.subscribe(subscription_id)
            subscription.audio = self._audio.subscribe(subscription_id)
            self._subscriptions[subscription_id] = subscription
        self.touch()
        return subscription

    def unsubscribe(self, subscription: ChannelSubscription) -> None:
        with self._lock:
            self._subscriptions.pop(subscription.subscription_id, None)
        subscription.close()
        self.touch()

    def set_publisher(self, peer_id: str, kind: ChannelKind) -> None:
        self._publisher_id = peer_id
        self._publisher_online = True
        self._publish_kind = kind
        if self._video.published == 0 and self._audio.published == 0:
            self._t0 = now_s()
        self.touch()

    def clear_publisher(self, peer_id: str | None = None) -> None:
        if peer_id is not None and self._publisher_id not in (None, peer_id):
            return
        self._publisher_online = False
        self._publisher_id = None
        self.touch()

    def publish_video(self, packet: VideoPacket) -> int:
        """Publish a frame stamped with the channel's authoritative epoch.

        The channel owns ``epoch``: a packet produced before a barge-in is
        re-stamped here (or dropped by ``reset_media``) so every consumer sees a
        truthful ``packet.epoch``.
        """
        self.touch()
        epoch = self.epoch
        if packet.epoch != epoch:
            packet = dataclasses.replace(packet, epoch=epoch)
        return self._video.publish_epoch(packet, epoch)

    def publish_audio(self, packet: AudioPacket) -> int:
        self.touch()
        epoch = self.epoch
        if packet.epoch != epoch:
            packet = dataclasses.replace(packet, epoch=epoch)
        return self._audio.publish_epoch(packet, epoch)

    def reset_media(self, epoch: int) -> MediaResetReport:
        """Barge-in: adopt ``epoch`` and drop everything queued before it."""
        with self._lock:
            self.epoch = max(self.epoch, epoch)
            current = self.epoch
        video_packets, video_subs = self._video.clear_stale(current)
        audio_packets, audio_subs = self._audio.clear_stale(current)
        self.touch()
        return MediaResetReport(
            epoch=current,
            cleared_video_packets=video_packets,
            cleared_audio_packets=audio_packets,
            subscribers_cleared=max(video_subs, audio_subs),
        )

    def close(self) -> None:
        with self._lock:
            subscriptions = list(self._subscriptions.values())
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()
        self._video.close()
        self._audio.close()
        self._publisher_online = False
        self._publisher_id = None

    def stats(self) -> dict[str, Any]:
        return {
            "channel": self._channel_id,
            "kind": self._publish_kind,
            "publisher_id": self._publisher_id,
            "publisher_online": self._publisher_online,
            "subscribers": self.subscriber_count,
            "epoch": self.epoch,
            "video": self._video.stats(),
            "audio": self._audio.stats(),
            "video_ready": self.video_ready,
            "audio_ready": self.audio_ready,
            "uptime_s": round(now_s() - self.created_at, 3),
            "idle_s": round(now_s() - self.last_activity, 3),
        }


class InMemoryChannelRegistry:
    """Process-wide channel table (one instance per app)."""

    SWEEP_IDLE_S = 60.0

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._channels: dict[str, InMemoryMediaChannel] = {}
        self._lock = threading.Lock()

    def get(self, channel_id: str) -> InMemoryMediaChannel | None:
        with self._lock:
            return self._channels.get(channel_id)

    def get_or_create(
        self, channel_id: str, publish_kind: ChannelKind = "pending"
    ) -> InMemoryMediaChannel:
        with self._lock:
            channel = self._channels.get(channel_id)
            if channel is None:
                channel = InMemoryMediaChannel(
                    channel_id,
                    video_queue_size=self._settings.rtc_video_queue_size,
                    audio_queue_size=self._settings.rtc_audio_queue_size,
                    subscriber_limit=self._settings.max_subscribers_per_channel,
                    publish_kind=publish_kind,
                )
                self._channels[channel_id] = channel
            return channel

    def remove(self, channel_id: str) -> None:
        with self._lock:
            channel = self._channels.pop(channel_id, None)
        if channel is not None:
            channel.close()

    def sweep(self, idle_seconds: float = SWEEP_IDLE_S) -> list[str]:
        now = now_s()
        removed: list[str] = []
        with self._lock:
            candidates = [
                channel
                for channel in self._channels.values()
                if not channel.publisher_online and channel.subscriber_count == 0
            ]
        for channel in candidates:
            if now - channel.last_activity >= idle_seconds:
                removed.append(channel.channel_id)
                self.remove(channel.channel_id)
        return removed

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            channels = list(self._channels.values())
        return [channel.stats() for channel in channels]

    def close_all(self) -> None:
        with self._lock:
            channel_ids = list(self._channels)
        for channel_id in channel_ids:
            self.remove(channel_id)
