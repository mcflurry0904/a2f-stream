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


# ---------------------------------------------------------------------------
# barge-in (epoch switch) behaviour
# ---------------------------------------------------------------------------
def _tone_pcm15k(value: int, samples: int) -> bytes:
    return np.full(samples, value, dtype="<i2").tobytes()


def test_video_track_keeps_rtp_pts_monotonic_across_reset() -> None:
    """A post-reset packet with pts_ms=0 must not rewind RTP timestamps."""
    channel = InMemoryMediaChannel("v-reset")
    subscription = channel.subscribe()
    assert subscription.video is not None
    track = ChannelVideoTrack(subscription.video)

    channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=0.0))
    channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=33.3))

    async def scenario() -> list[int]:
        pts: list[int] = []
        pts.append((await asyncio.wait_for(track.recv(), timeout=2.0)).pts)
        pts.append((await asyncio.wait_for(track.recv(), timeout=2.0)).pts)

        # Barge-in: session bumps epoch and its media timeline restarts at 0.
        channel.reset_media(1)
        channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=0.0))
        pts.append((await asyncio.wait_for(track.recv(), timeout=2.0)).pts)
        channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=33.3))
        pts.append((await asyncio.wait_for(track.recv(), timeout=2.0)).pts)
        return pts

    pts = asyncio.run(scenario())
    assert pts == sorted(pts), f"RTP pts went backwards across reset: {pts}"
    assert len(set(pts)) == len(pts), f"RTP pts must be strictly increasing: {pts}"
    stats = track.stats()
    assert stats["epoch"] == 1
    assert stats["epoch_switches"] == 1
    assert stats["frames_sent"] == 4


def test_video_track_reanchors_pacing_after_reset() -> None:
    """The new epoch is paced from its own wall-clock anchor, not the old one."""
    channel = InMemoryMediaChannel("v-pace")
    subscription = channel.subscribe()
    assert subscription.video is not None
    track = ChannelVideoTrack(subscription.video)

    async def scenario() -> float:
        channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=0.0))
        await asyncio.wait_for(track.recv(), timeout=2.0)
        # Consume a packet that is 5 s ahead on the *old* timeline: without
        # re-anchoring we would sleep for seconds.
        channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=5000.0))
        channel.reset_media(1)
        channel.publish_video(VideoPacket(width=4, height=4, rgb=_rgb_frame(4, 4), pts_ms=0.0))
        started = time.perf_counter()
        frame = await asyncio.wait_for(track.recv(), timeout=2.0)
        assert frame is not None
        return (time.perf_counter() - started) * 1000.0

    elapsed_ms = asyncio.run(scenario())
    assert elapsed_ms < 500.0, f"pacing was not re-anchored ({elapsed_ms:.0f} ms)"


def test_audio_track_drops_stale_buffer_on_epoch_change() -> None:
    """Pre-reset audio must not leak into the new epoch's first frame."""
    channel = InMemoryMediaChannel("a-reset")
    subscription = channel.subscribe()
    assert subscription.audio is not None
    track = ChannelAudioTrack(subscription.audio, sample_rate=48000)

    # 1500 samples of the old epoch; a 960-sample frame leaves 540 buffered.
    channel.publish_audio(
        AudioPacket(pcm=_tone_pcm15k(1000, 1500), sample_rate=48000, pts_ms=0.0)
    )

    async def scenario() -> tuple[np.ndarray, np.ndarray]:
        first = np.asarray(
            (await asyncio.wait_for(track.recv(), timeout=2.0)).to_ndarray()
        ).reshape(-1)
        # Barge-in mid-buffer, then a clearly distinguishable new epoch.
        channel.reset_media(1)
        channel.publish_audio(
            AudioPacket(pcm=_tone_pcm15k(7000, 1920), sample_rate=48000, pts_ms=0.0)
        )
        second = np.asarray(
            (await asyncio.wait_for(track.recv(), timeout=2.0)).to_ndarray()
        ).reshape(-1)
        return first, second

    first, second = asyncio.run(scenario())
    assert set(np.unique(first).tolist()) == {1000}
    assert set(np.unique(second).tolist()) == {7000}, (
        "stale pre-reset samples leaked into the new epoch"
    )
    stats = track.stats()
    assert stats["epoch"] == 1
    assert stats["epoch_switches"] == 1
    assert stats["buffered_samples"] == 960  # 1920 new - 960 emitted


def test_audio_track_rtp_pts_never_rewinds_across_reset() -> None:
    channel = InMemoryMediaChannel("a-pts")
    subscription = channel.subscribe()
    assert subscription.audio is not None
    track = ChannelAudioTrack(subscription.audio, sample_rate=48000)
    channel.publish_audio(
        AudioPacket(pcm=_tone_pcm15k(500, 960), sample_rate=48000, pts_ms=0.0)
    )

    async def scenario() -> list[int]:
        pts = [(await asyncio.wait_for(track.recv(), timeout=2.0)).pts]
        channel.reset_media(3)
        channel.publish_audio(
            AudioPacket(pcm=_tone_pcm15k(600, 960), sample_rate=48000, pts_ms=0.0)
        )
        pts.append((await asyncio.wait_for(track.recv(), timeout=2.0)).pts)
        return pts

    pts = asyncio.run(scenario())
    assert pts[1] > pts[0], f"audio RTP pts rewound across reset: {pts}"
