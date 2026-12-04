"""Unit tests for the WebRTC tracks that fan a channel out to subscribers."""

from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest
from aiortc.mediastreams import MediaStreamError

from src.core.media import AudioPacket, VideoPacket
from src.rtc.channel import InMemoryMediaChannel
from src.rtc.tracks import ChannelAudioTrack, ChannelVideoTrack


def _rgb_frame(width: int = 8, height: int = 6, value: int = 0x40) -> bytes:
    return bytes([value, value // 2, 255 - value]) * (width * height)


def test_video_track_converts_packets_to_av_frames() -> None:
    channel = InMemoryMediaChannel("v1")
    subscription = channel.subscribe()
    assert subscription.video is not None
    track = ChannelVideoTrack(subscription.video)
    channel.publish_video(VideoPacket(width=8, height=6, rgb=_rgb_frame(), pts_ms=0.0))
    channel.publish_video(VideoPacket(width=8, height=6, rgb=_rgb_frame(value=0x80), pts_ms=33.3))

    async def scenario() -> tuple[int, int, float]:
        first = await asyncio.wait_for(track.recv(), timeout=2.0)
        second = await asyncio.wait_for(track.recv(), timeout=2.0)
        assert first.width == 8 and first.height == 6
        assert second.pts > first.pts
        return first.width, first.height, float(second.pts)

    width, height, pts = asyncio.run(scenario())
    assert (width, height) == (8, 6)
    assert pts == pytest.approx(33.3 * 90, rel=1e-3)
    stats = track.stats()
    assert stats["frames_sent"] == 2
    assert stats["bytes_sent"] == 2 * (8 * 6 * 3)


def test_video_track_stops_when_channel_closes() -> None:
    channel = InMemoryMediaChannel("v2")
    subscription = channel.subscribe()
    assert subscription.video is not None
    track = ChannelVideoTrack(subscription.video)

    async def scenario() -> None:
        task = asyncio.create_task(track.recv())
        await asyncio.sleep(0.02)
        channel.close()
        with pytest.raises(MediaStreamError):
            await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(scenario())


def test_video_track_paces_by_pts() -> None:
    channel = InMemoryMediaChannel("v3")
    subscription = channel.subscribe()
    assert subscription.video is not None
    track = ChannelVideoTrack(subscription.video)
    channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=0.0))
    channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=60.0))

    async def scenario() -> float:
        await asyncio.wait_for(track.recv(), timeout=2.0)
        started = time.perf_counter()
        await asyncio.wait_for(track.recv(), timeout=2.0)
        return (time.perf_counter() - started) * 1000.0

    elapsed_ms = asyncio.run(scenario())
    assert 30.0 <= elapsed_ms <= 200.0, f"unexpected pacing: {elapsed_ms:.1f} ms"


def test_audio_track_emits_fixed_20ms_frames() -> None:
    channel = InMemoryMediaChannel("a1")
    subscription = channel.subscribe()
    assert subscription.audio is not None
    track = ChannelAudioTrack(subscription.audio, sample_rate=48000)
    # 2 x 20 ms of a 440 Hz tone.
    t = np.arange(1920) / 48000.0
    pcm = (np.sin(2 * np.pi * 440 * t) * 8000).astype("<i2").tobytes()
    channel.publish_audio(AudioPacket(pcm=pcm[:1920], sample_rate=48000, pts_ms=0.0))
    channel.publish_audio(AudioPacket(pcm=pcm[1920:], sample_rate=48000, pts_ms=20.0))

    async def scenario() -> list[int]:
        sizes = []
        for _ in range(2):
            frame = await asyncio.wait_for(track.recv(), timeout=2.0)
            assert frame.sample_rate == 48000
            assert frame.layout.name == "mono"
            sizes.append(frame.samples)
        return sizes

    sizes = asyncio.run(scenario())
    assert sizes == [960, 960]
    assert track.stats()["packets_consumed"] >= 2


def test_audio_track_emits_silence_on_underrun() -> None:
    channel = InMemoryMediaChannel("a2")
    subscription = channel.subscribe()
    assert subscription.audio is not None
    track = ChannelAudioTrack(subscription.audio, sample_rate=48000)

    async def scenario() -> bytes:
        frame = await asyncio.wait_for(track.recv(), timeout=2.0)
        return np.asarray(frame.to_ndarray()).tobytes()

    pcm = asyncio.run(scenario())
    assert len(pcm) == 960 * 2
    assert set(pcm) == {0}
    assert track.stats()["silence_frames"] >= 1


def test_audio_track_rejects_mismatched_sample_rate() -> None:
    channel = InMemoryMediaChannel("a3")
    subscription = channel.subscribe()
    assert subscription.audio is not None
    track = ChannelAudioTrack(subscription.audio, sample_rate=48000)
    channel.publish_audio(
        AudioPacket(pcm=b"\x00\x00" * 320, sample_rate=16000, pts_ms=0.0)
    )

    async def scenario() -> None:
        for _ in range(3):
            try:
                await asyncio.wait_for(track.recv(), timeout=1.0)
            except MediaStreamError:
                return
        pytest.fail("track kept running with a mismatched sample rate")

    asyncio.run(scenario())
