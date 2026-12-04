"""Pipeline 2 unit tests: renderers, publisher and the headless pipeline.

The acceptance path (Playwright + Headless Chromium) is covered end-to-end by
``tests/test_headless_pipeline.py``; here everything runs against the mock
renderer so the suite stays browser-free and fast.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from configs.arkit import ARKIT_BLENDSHAPE_NAMES, empty_weights
from configs.settings import Settings
from src.core.media import AudioPacket, VideoPacket
from src.core.metrics import MetricsRegistry
from src.pipeline.base import BaseStreamPublisher, RenderFrame
from src.pipeline.headless import HeadlessPipeline
from src.pipeline.publisher import WebRTCStreamPublisher
from src.pipeline.renderer import (
    MockRenderer,
    RendererError,
    RendererUnavailable,
    create_renderer,
    headless_page_url,
    warmup_renderer,
)
from src.rtc.channel import InMemoryMediaChannel
from tests.unit.helpers import make_settings, tone_pcm


class RecordingPublisher(BaseStreamPublisher):
    """In-memory sink that records packets and lets tests toggle subscribers."""

    def __init__(self, channel_id: str = "test") -> None:
        super().__init__(channel_id)
        self.video: list[VideoPacket] = []
        self.audio: list[AudioPacket] = []
        self.subscribers = False
        self.started = False
        self.closed = False

    @property
    def has_subscribers(self) -> bool:
        return self.subscribers

    async def start(self) -> None:
        self.started = True

    async def push_video(self, packet: VideoPacket) -> None:
        self.video.append(packet)

    async def push_audio(self, packet: AudioPacket) -> None:
        self.audio.append(packet)

    async def aclose(self) -> None:
        self.closed = True

    def stats(self) -> dict[str, Any]:
        return {"video": len(self.video), "audio": len(self.audio)}


def _pipeline(
    settings: Settings,
    publisher: BaseStreamPublisher | None = None,
    renderer: MockRenderer | None = None,
) -> tuple[HeadlessPipeline, RecordingPublisher]:
    sink = publisher if publisher is not None else RecordingPublisher()
    assert isinstance(sink, RecordingPublisher)
    pipeline = HeadlessPipeline(
        settings=settings,
        executor=_null_executor(),
        renderer=renderer or MockRenderer(settings),
        publisher=sink,
        metrics=MetricsRegistry(),
        session_id="session-1",
    )
    return pipeline, sink


class _NullExecutor:
    """Minimal MediaExecutor stand-in: runs the call inline."""

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, func: Any, *args: object) -> Any:
        self.calls += 1
        return func(*args)

    def submit(self, func: Any, *args: object) -> Any:  # pragma: no cover
        raise AssertionError("not used in tests")

    def shutdown(self, wait: bool = True) -> None:  # pragma: no cover
        return None


def _null_executor() -> Any:
    return _NullExecutor()


# ---------------------------------------------------------------------------
# renderers
# ---------------------------------------------------------------------------
def test_mock_renderer_produces_frames(settings: Settings) -> None:
    renderer = MockRenderer(settings)

    async def scenario() -> RenderFrame:
        return await renderer.render(empty_weights(), 123.0, 7)

    frame = asyncio.run(scenario())
    assert frame.width == settings.render_width
    assert frame.height == settings.render_height
    assert frame.pts_ms == 123.0
    assert frame.epoch == 7
    assert len(frame.rgb) == settings.render_width * settings.render_height * 3
    assert renderer.stats()["frames_rendered"] == 1


def test_mock_renderer_reacts_to_jaw_open(settings: Settings) -> None:
    """Different weights must produce different pixels (it is not a static image)."""
    renderer = MockRenderer(settings)
    rest = dict(empty_weights())
    open_mouth = dict(empty_weights())
    open_mouth["jawOpen"] = 1.0

    async def scenario() -> tuple[bytes, bytes]:
        first = await renderer.render(rest, 0.0, 0)
        second = await renderer.render(open_mouth, 33.0, 0)
        return first.rgb, second.rgb

    closed_rgb, open_rgb = asyncio.run(scenario())
    assert closed_rgb != open_rgb


def test_factory_selects_the_configured_backend(tmp_path: Path) -> None:
    mock_settings = make_settings(tmp_path, render_backend="mock")
    assert isinstance(create_renderer(mock_settings), MockRenderer)

    browser_settings = make_settings(tmp_path, render_backend="browser")
    with pytest.raises(RendererError):
        create_renderer(browser_settings)  # needs a page URL

    renderer = create_renderer(
        browser_settings, page_url="http://127.0.0.1:1/headless/"
    )
    assert renderer.backend_name == "browser"  # constructed lazily, no browser yet

    offscreen = make_settings(tmp_path, render_backend="offscreen")
    with pytest.raises(RendererUnavailable):
        create_renderer(offscreen)


def test_headless_page_url_carries_the_render_size(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, render_width=800, render_height=600)
    url = headless_page_url("http://127.0.0.1:6006/", settings)
    assert url == "http://127.0.0.1:6006/headless/?width=800&height=600"


def test_warmup_is_a_noop_for_the_mock_renderer(tmp_path: Path) -> None:
    renderer = MockRenderer(make_settings(tmp_path))
    asyncio.run(warmup_renderer(renderer))  # must not raise


# ---------------------------------------------------------------------------
# publisher
# ---------------------------------------------------------------------------
def test_webrtc_publisher_publishes_into_the_channel(tmp_path: Path) -> None:
    channel = InMemoryMediaChannel("ch-1", video_queue_size=8, audio_queue_size=8)
    publisher = WebRTCStreamPublisher(channel, "session-1")

    async def scenario() -> tuple[VideoPacket | None, AudioPacket | None]:
        await publisher.start()
        assert channel.publisher_online is True
        assert channel.publish_kind == "headless"
        assert publisher.has_subscribers is False
        subscription = channel.subscribe()
        await publisher.push_video(
            VideoPacket(width=2, height=2, rgb=b"\x00" * 12, pts_ms=0.0, epoch=0)
        )
        await publisher.push_audio(
            AudioPacket(pcm=b"\x00\x00" * 16, sample_rate=48000, pts_ms=0.0, epoch=0)
        )
        assert subscription.video is not None and subscription.audio is not None
        video = subscription.video.recv_nowait()
        audio = subscription.audio.recv_nowait()
        assert publisher.has_subscribers is True
        await publisher.aclose()
        assert channel.publisher_online is False
        channel.unsubscribe(subscription)
        return video, audio

    video, audio = asyncio.run(scenario())
    assert video is not None and audio is not None
    assert publisher.stats()["video_packets"] == 1
    assert publisher.stats()["audio_packets"] == 1


# ---------------------------------------------------------------------------
# headless pipeline
# ---------------------------------------------------------------------------
def test_pipeline_skips_rendering_without_subscribers(settings: Settings) -> None:
    async def scenario() -> tuple[int, int]:
        pipeline, sink = _pipeline(settings)
        await pipeline.start()
        await asyncio.sleep(0.15)
        await pipeline.aclose()
        return pipeline.rendered_frames, pipeline.idle_skips

    rendered, idle_skips = asyncio.run(scenario())
    assert rendered == 0
    assert idle_skips > 0


def test_pipeline_renders_and_publishes_for_subscribers(settings: Settings) -> None:
    async def scenario() -> tuple[int, list[VideoPacket], list[AudioPacket]]:
        pipeline, sink = _pipeline(settings)
        sink.subscribers = True
        await pipeline.start()
        await pipeline.push_audio(tone_pcm(0.2), 16000, 1)
        await asyncio.sleep(0.25)
        await pipeline.aclose()
        return pipeline.rendered_frames, list(sink.video), list(sink.audio)

    rendered, video, audio = asyncio.run(scenario())
    assert rendered >= 4, "expected ~30 fps inside a 250 ms window"
    assert video and all(packet.epoch == 0 for packet in video)
    # Video PTS are on the render grid and strictly increasing.
    pts = [packet.pts_ms for packet in video]
    assert pts == sorted(pts)
    assert pts[0] == 0.0
    # Audio: 48 kHz mono, 20 ms frames, 960 samples each.
    assert audio, "audio loop must publish even without a subscriber"
    assert all(packet.sample_rate == 48000 for packet in audio)
    assert audio[0].frame_count == 960
    assert audio[0].pts_ms == 0.0
    assert audio[1].pts_ms == 20.0


def test_pipeline_update_weights_is_latest_wins(settings: Settings) -> None:
    async def scenario() -> HeadlessPipeline:
        pipeline, _ = _pipeline(settings)
        weights = dict(empty_weights())
        weights["jawOpen"] = 0.4
        pipeline.update_weights(weights, 0.0, 2)
        pipeline.update_weights(weights, 33.0, 1)  # stale epoch: ignored
        pipeline.update_weights(weights, 66.0, 2)
        return pipeline

    pipeline = asyncio.run(scenario())
    assert pipeline.weight_updates == 2
    assert pipeline.stats()["weight_updates"] == 2


def test_pipeline_reset_restarts_the_timeline_and_drops_audio(
    settings: Settings,
) -> None:
    async def scenario() -> tuple[HeadlessPipeline, list[VideoPacket], list[AudioPacket]]:
        pipeline, sink = _pipeline(settings)
        sink.subscribers = True
        await pipeline.start()
        await pipeline.push_audio(tone_pcm(0.2), 16000, 1)
        await asyncio.sleep(0.15)
        before = len(sink.video)
        await pipeline.reset(5)
        await asyncio.sleep(0.12)
        await pipeline.aclose()
        return pipeline, sink.video[before:], sink.audio

    pipeline, after_reset, _audio = asyncio.run(scenario())
    assert pipeline.resets == 1
    assert pipeline.stats()["epoch"] == 5
    assert after_reset, "frames must keep flowing after a barge-in"
    assert {packet.epoch for packet in after_reset} == {5}
    assert after_reset[0].pts_ms < 100.0, "the media timeline restarts at zero"


def test_pipeline_audio_resamples_to_48k(settings: Settings) -> None:
    async def scenario() -> tuple[int, list[AudioPacket]]:
        pipeline, sink = _pipeline(settings)
        await pipeline.start()
        await pipeline.push_audio(tone_pcm(0.1, rate=16000), 16000, 1)
        await asyncio.sleep(0.12)
        await pipeline.aclose()
        return pipeline.audio_samples_pushed, list(sink.audio)

    pushed, audio = asyncio.run(scenario())
    assert pushed == pytest.approx(4800, rel=0.05)  # 0.1 s @ 48 kHz
    assert audio
    assert sum(packet.frame_count for packet in audio) >= 4800


def test_pipeline_close_is_idempotent(settings: Settings) -> None:
    async def scenario() -> None:
        pipeline, sink = _pipeline(settings)
        await pipeline.start()
        await pipeline.aclose()
        await pipeline.aclose()
        assert sink.closed is True

    asyncio.run(scenario())


def test_pipeline_swallows_renderer_errors(settings: Settings) -> None:
    class BrokenRenderer(MockRenderer):
        async def render(
            self, weights: Mapping[str, float], pts_ms: float, epoch: int
        ) -> RenderFrame:
            raise RendererError("boom")

    async def scenario() -> tuple[int, int]:
        sink = RecordingPublisher()
        sink.subscribers = True
        pipeline = HeadlessPipeline(
            settings=settings,
            executor=_null_executor(),
            renderer=BrokenRenderer(settings),
            publisher=sink,
            metrics=MetricsRegistry(),
            session_id="broken",
        )
        await pipeline.start()
        await asyncio.sleep(0.12)
        await pipeline.aclose()
        return pipeline.render_errors, len(sink.video)

    errors, published = asyncio.run(scenario())
    assert errors > 0
    assert published == 0


def test_pipeline_stats_expose_the_contract_fields(settings: Settings) -> None:
    async def scenario() -> dict[str, Any]:
        pipeline, _ = _pipeline(settings)
        await pipeline.start()
        await asyncio.sleep(0.05)
        stats = pipeline.stats()
        await pipeline.aclose()
        return stats

    stats = asyncio.run(scenario())
    for key in (
        "session_id",
        "channel",
        "epoch",
        "rendered_frames",
        "render_errors",
        "idle_skips",
        "stale_frames",
        "weight_updates",
        "resets",
        "audio_frames",
        "audio",
        "renderer",
        "publisher",
    ):
        assert key in stats
    assert stats["renderer"]["backend"] == "mock"
    assert set(ARKIT_BLENDSHAPE_NAMES).issuperset({"jawOpen", "eyeBlinkLeft"})
