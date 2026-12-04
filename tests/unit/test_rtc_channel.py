"""Unit tests for the media bus: broadcasters, channels and the registry."""

from __future__ import annotations

import asyncio
import threading

import numpy as np
import pytest

from src.core.media import AudioPacket, MediaResetReport, VideoPacket
from src.rtc.channel import (
    BoundedBroadcaster,
    InMemoryChannelRegistry,
    InMemoryMediaChannel,
)
from tests.unit.helpers import make_settings


def _video(pts_ms: float = 0.0, epoch: int = 0, size: int = 2) -> VideoPacket:
    return VideoPacket(
        width=size, height=size, rgb=b"\x20" * (size * size * 3), pts_ms=pts_ms, epoch=epoch
    )


def _audio(pts_ms: float = 0.0, epoch: int = 0, samples: int = 960) -> AudioPacket:
    return AudioPacket(
        pcm=b"\x00\x00" * samples, sample_rate=48000, pts_ms=pts_ms, epoch=epoch
    )


def test_broadcaster_drops_oldest_per_subscriber() -> None:
    broadcaster: BoundedBroadcaster[int] = BoundedBroadcaster(3, name="t")
    subscription = broadcaster.subscribe("a")
    drops = [broadcaster.publish(value) for value in range(5)]
    assert drops == [0, 0, 0, 1, 1]  # capacity 3: values 0 and 1 are evicted
    assert subscription.pending == 3
    assert subscription.recv_nowait() == 2
    assert subscription.recv_nowait() == 3
    assert subscription.recv_nowait() == 4
    assert subscription.recv_nowait() is None
    assert broadcaster.dropped == 2
    stats = broadcaster.stats()
    assert stats["published"] == 5
    assert stats["dropped"] == 2
    assert stats["maxsize"] == 3


def test_broadcaster_fans_out_to_all_subscribers() -> None:
    broadcaster: BoundedBroadcaster[str] = BoundedBroadcaster(4, name="fan")
    a = broadcaster.subscribe("a")
    b = broadcaster.subscribe("b")
    broadcaster.publish("x")
    assert a.recv_nowait() == "x"
    assert b.recv_nowait() == "x"
    with pytest.raises(ValueError):
        broadcaster.subscribe("a")
    broadcaster.unsubscribe("b")
    assert broadcaster.subscriber_count == 1
    broadcaster.close()
    assert broadcaster.closed is True
    assert a.recv_nowait() is None


def test_subscription_recv_awaits_publish() -> None:
    broadcaster: BoundedBroadcaster[int] = BoundedBroadcaster(2, name="await")
    subscription = broadcaster.subscribe("s")

    async def scenario() -> int | None:
        task = asyncio.create_task(subscription.recv())
        await asyncio.sleep(0.01)
        broadcaster.publish(42)
        return await asyncio.wait_for(task, timeout=1.0)

    assert asyncio.run(scenario()) == 42


def test_subscription_recv_wakes_from_other_thread() -> None:
    """``publish`` may run in a worker thread; consumers must still wake."""
    broadcaster: BoundedBroadcaster[int] = BoundedBroadcaster(2, name="threaded")
    subscription = broadcaster.subscribe("s")

    async def scenario() -> int | None:
        task = asyncio.create_task(subscription.recv())
        await asyncio.sleep(0.05)

        def publish_from_thread() -> None:
            broadcaster.publish(7)

        thread = threading.Thread(target=publish_from_thread, daemon=True)
        thread.start()
        try:
            return await asyncio.wait_for(task, timeout=2.0)
        finally:
            thread.join(timeout=1.0)

    assert asyncio.run(scenario()) == 7


def test_pop_and_publish_share_the_lock() -> None:
    """Interleaved publish/pop from many threads must not lose or duplicate items."""
    broadcaster: BoundedBroadcaster[int] = BoundedBroadcaster(100_000, name="race")
    subscription = broadcaster.subscribe("s")
    received: list[int] = []
    stop = threading.Event()

    def producer() -> None:
        for value in range(2000):
            broadcaster.publish(value)

    def consumer() -> None:
        while not stop.is_set():
            item = subscription.recv_nowait()
            if item is not None:
                received.append(item)

    producer_thread = threading.Thread(target=producer)
    consumer_thread = threading.Thread(target=consumer)
    consumer_thread.start()
    producer_thread.start()
    producer_thread.join(timeout=5.0)
    stop.set()
    consumer_thread.join(timeout=5.0)

    while True:
        item = subscription.recv_nowait()
        if item is None:
            break
        received.append(item)

    assert len(received) == 2000
    assert received == sorted(received)


def test_broadcaster_close_during_active_wait() -> None:
    broadcaster: BoundedBroadcaster[int] = BoundedBroadcaster(2, name="close")
    subscription = broadcaster.subscribe("s")

    async def scenario() -> int | None:
        task = asyncio.create_task(subscription.recv())
        await asyncio.sleep(0.01)
        broadcaster.close()
        return await asyncio.wait_for(task, timeout=1.0)

    assert asyncio.run(scenario()) is None


def test_subscription_recv_returns_none_when_unsubscribed_directly() -> None:
    broadcaster: BoundedBroadcaster[int] = BoundedBroadcaster(2, name="unsub")
    subscription = broadcaster.subscribe("s")

    async def scenario() -> int | None:
        task = asyncio.create_task(subscription.recv())
        await asyncio.sleep(0.01)
        broadcaster.unsubscribe("s")
        return await asyncio.wait_for(task, timeout=1.0)

    assert asyncio.run(scenario()) is None


def test_channel_publish_and_readiness() -> None:
    channel = InMemoryMediaChannel("c1", video_queue_size=4, audio_queue_size=4)
    assert channel.video_ready is False and channel.audio_ready is False
    channel.publish_video(_video(0.0))
    channel.publish_audio(_audio(0.0))
    assert channel.video_ready is True
    assert channel.audio_ready is True
    stats = channel.stats()
    assert stats["channel"] == "c1"
    assert stats["video"]["published"] == 1
    assert stats["audio"]["published"] == 1


def test_channel_reset_media_drops_old_epoch_packets() -> None:
    channel = InMemoryMediaChannel("c2", video_queue_size=8, audio_queue_size=8)
    subscription = channel.subscribe()
    for index in range(4):
        channel.publish_video(_video(float(index), epoch=0))
    channel.publish_audio(_audio(0.0, epoch=0))
    assert subscription.video is not None and subscription.video.pending == 4

    report = channel.reset_media(1)
    assert isinstance(report, MediaResetReport)
    assert report.epoch == 1
    assert report.cleared_video_packets == 4
    assert report.cleared_audio_packets == 1
    assert report.subscribers_cleared == 1
    assert channel.epoch == 1
    assert subscription.video.pending == 0

    channel.publish_video(_video(0.0, epoch=1))
    popped = subscription.video.recv_nowait_epoch()
    assert popped is not None
    assert popped[0] == 1  # the channel stamps packets with its own epoch


def test_channel_reset_media_is_monotonic() -> None:
    channel = InMemoryMediaChannel("c3")
    channel.reset_media(5)
    assert channel.epoch == 5
    channel.reset_media(2)  # stale request must not roll the epoch back
    assert channel.epoch == 5


def test_channel_stamps_packets_with_its_own_epoch() -> None:
    """Consumers must observe ``packet.epoch``, not the producer's stale value."""
    channel = InMemoryMediaChannel("c-epoch", video_queue_size=4, audio_queue_size=4)
    subscription = channel.subscribe()
    assert subscription.video is not None and subscription.audio is not None

    channel.publish_video(_video(0.0, epoch=0))
    assert subscription.video.recv_nowait().epoch == 0

    channel.reset_media(4)
    channel.publish_video(_video(0.0, epoch=0))  # producer's stale epoch
    channel.publish_audio(_audio(0.0, epoch=0))
    frame = subscription.video.recv_nowait()
    audio = subscription.audio.recv_nowait()
    assert frame is not None and frame.epoch == 4
    assert audio is not None and audio.epoch == 4


def test_channel_publisher_and_subscriber_lifecycle() -> None:
    channel = InMemoryMediaChannel("c4", subscriber_limit=1)
    subscription = channel.subscribe()
    assert channel.subscriber_count == 1
    with pytest.raises(RuntimeError):
        channel.subscribe()

    channel.set_publisher("peer-1", "workbench")
    assert channel.publisher_online is True
    assert channel.publish_kind == "workbench"
    channel.clear_publisher("other-peer")  # ignored: different owner
    assert channel.publisher_online is True
    channel.clear_publisher("peer-1")
    assert channel.publisher_online is False

    channel.unsubscribe(subscription)
    assert channel.subscriber_count == 0
    channel.close()
    assert channel.stats()["publisher_online"] is False


def test_channel_registry_lifecycle(tmp_path) -> None:
    settings = make_settings(tmp_path)
    registry = InMemoryChannelRegistry(settings)
    channel = registry.get_or_create("r1", "workbench")
    assert registry.get("r1") is channel
    assert registry.get_or_create("r1") is channel
    assert len(registry.snapshot()) == 1
    assert registry.sweep(idle_seconds=0.0) == ["r1"]
    assert registry.get("r1") is None


def test_channel_registry_keeps_active_channels(tmp_path) -> None:
    settings = make_settings(tmp_path)
    registry = InMemoryChannelRegistry(settings)
    channel = registry.get_or_create("busy")
    channel.set_publisher("peer", "workbench")
    assert registry.sweep(idle_seconds=0.0) == []
    registry.close_all()
    assert registry.snapshot() == []


def test_audio_packet_helpers_are_usable_from_channel() -> None:
    channel = InMemoryMediaChannel("c5", audio_queue_size=4)
    subscription = channel.subscribe()
    packet = _audio(samples=480)
    channel.publish_audio(packet)
    assert subscription.audio is not None
    received = subscription.audio.recv_nowait()
    assert received is not None
    assert received.frame_count == 480
    assert received.duration_ms == pytest.approx(10.0)
    assert received.epoch == channel.epoch
