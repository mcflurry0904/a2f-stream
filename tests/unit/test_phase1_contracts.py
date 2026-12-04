"""Phase 1 contract tests: data models, packet invariants and session reset."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from configs.arkit import (
    ARKIT_BLENDSHAPE_COUNT,
    ARKIT_BLENDSHAPE_NAMES,
    ARKIT_BLENDSHAPE_SET,
)
from src.core.media import AudioPacket, MediaResetReport, VideoPacket
from src.core.session import SessionContext, SessionStats
from src.engine.base import BaseA2FEngine
from src.pipeline.base import BaseRenderer, BaseStreamPublisher, HeadlessMediaPipeline, RenderFrame
from src.rtc.base import MediaChannel
from src.schemas.protocol import (
    CONTROL_COMMAND_ADAPTER,
    SIGNALING_COMMAND_ADAPTER,
    BlendshapeFrame,
    ChannelState,
    ControlCommand,
    ErrorCode,
    ResetAck,
    ServerError,
    SessionStarted,
    SignalingAnswer,
    SignalingHello,
    SignalingOffer,
    SignalingWelcome,
    StartCommand,
)

ROOT = Path(__file__).resolve().parents[2]


def _weights(value: float = 0.0) -> dict[str, float]:
    return {name: value for name in ARKIT_BLENDSHAPE_NAMES}


def test_arkit_contract_is_exactly_52_unique_targets() -> None:
    assert ARKIT_BLENDSHAPE_COUNT == 52
    assert len(ARKIT_BLENDSHAPE_SET) == 52
    assert len(set(ARKIT_BLENDSHAPE_NAMES)) == 52
    assert {"jawOpen", "eyeBlinkLeft", "mouthSmileRight", "tongueOut"}.issubset(
        ARKIT_BLENDSHAPE_SET
    )


def test_start_command_defaults_and_render_modes() -> None:
    command = StartCommand.model_validate(
        {"type": "start", "session_id": "session-1"}
    )
    assert command.sample_rate == 16000
    assert command.channels == 1
    assert command.render_mode == "none"
    assert command.publish_channel is None


@pytest.mark.parametrize(
    "model_id",
    [
        "../../etc/passwd",
        "..\\..\\windows\\system32\\evil.glb",
        "/absolute/model.glb",
        "C:\\models\\model.glb",
        "not-a-glb.bin",
        "",
    ],
)
def test_start_command_rejects_unsafe_model_ids(model_id: str) -> None:
    with pytest.raises(Exception):
        StartCommand.model_validate(
            {"type": "start", "session_id": "s1", "model_id": model_id}
        )


def test_start_command_accepts_sandboxed_glb_ids() -> None:
    command = StartCommand.model_validate(
        {
            "type": "start",
            "session_id": "s1",
            "model_id": "demo/arkit_demo.glb",
            "render_mode": "headless",
            "publish_channel": "channel-1",
            "emotion_params": {"smile": 0.4},
        }
    )
    assert command.model_id == "demo/arkit_demo.glb"
    assert command.render_mode == "headless"
    assert command.publish_channel == "channel-1"


def test_start_command_rejects_bad_sample_rate_and_emotions() -> None:
    with pytest.raises(Exception):
        StartCommand.model_validate(
            {"type": "start", "session_id": "s1", "sample_rate": 12345}
        )
    with pytest.raises(Exception):
        StartCommand.model_validate(
            {"type": "start", "session_id": "s1", "emotion_params": {"smile": 2.0}}
        )


def test_blendshape_frame_requires_the_full_arkit_set() -> None:
    frame = BlendshapeFrame(
        session_id="s1", seq=7, pts_ms=7 * 1000 / 60, fps=60, weights=_weights()
    )
    assert list(frame.weights) == list(ARKIT_BLENDSHAPE_NAMES)
    payload = frame.model_dump()
    assert payload["type"] == "blendshape"
    assert payload["encoding"] == "json"
    assert payload["epoch"] == 0

    with pytest.raises(Exception):
        BlendshapeFrame(
            session_id="s1", seq=0, pts_ms=0.0, fps=60, weights={"jawOpen": 1.0}
        )
    extra = _weights()
    extra["notAnArkitTarget"] = 1.0
    with pytest.raises(Exception):
        BlendshapeFrame(session_id="s1", seq=0, pts_ms=0.0, fps=60, weights=extra)


def test_blendshape_frame_clamps_weights() -> None:
    weights = _weights()
    weights["jawOpen"] = 3.5
    weights["eyeBlinkLeft"] = -2.0
    frame = BlendshapeFrame(
        session_id="s1", seq=0, pts_ms=0.0, fps=60, weights=weights
    )
    assert frame.weights["jawOpen"] == 1.0
    assert frame.weights["eyeBlinkLeft"] == 0.0


def test_control_command_union_dispatches_on_type() -> None:
    reset = CONTROL_COMMAND_ADAPTER.validate_python({"type": "reset"})
    end = CONTROL_COMMAND_ADAPTER.validate_python({"type": "end"})
    start = CONTROL_COMMAND_ADAPTER.validate_python(
        {"type": "start", "session_id": "s1"}
    )
    assert isinstance(start, StartCommand)
    assert reset.type == "reset"
    assert end.type == "end"
    assert ControlCommand is not None


def test_signaling_models_roundtrip() -> None:
    hello = SIGNALING_COMMAND_ADAPTER.validate_python(
        {"type": "hello", "role": "subscriber", "channel": "tv-1"}
    )
    offer = SIGNALING_COMMAND_ADAPTER.validate_python(
        {
            "type": "offer",
            "sdp": "v=0\r\n",
            "role": "publisher",
            "channel": "tv-1",
        }
    )
    ice = SIGNALING_COMMAND_ADAPTER.validate_python(
        {"type": "ice", "candidate": {"candidate": "candidate:1 1 udp 1 127.0.0.1 9000 typ host"}}
    )
    assert isinstance(hello, SignalingHello)
    assert isinstance(offer, SignalingOffer)
    answer = SignalingAnswer(sdp="v=0", role="publisher", channel="tv-1")
    welcome = SignalingWelcome(
        role="subscriber", channel="tv-1", server_time_ms=1.0
    )
    assert answer.type == "answer"
    assert welcome.protocol_version == 1
    assert ice.type == "ice"


def test_downstream_session_messages() -> None:
    started = SessionStarted(
        session_id="s1",
        channel="s1",
        fps=60,
        sample_rate=16000,
        channels=1,
        render_mode="headless",
        engine_type="mock",
        arkit_count=52,
        server_time_ms=0.0,
    )
    ack = ResetAck(session_id="s1", epoch=1, server_time_ms=0.0)
    error = ServerError(code=ErrorCode.OFFER_FAILED, message="nope")
    channel = ChannelState(
        channel="s1",
        kind="headless",
        publisher_online=True,
        subscribers=0,
        video_ready=False,
        audio_ready=False,
    )
    assert started.type == "started"
    assert ack.epoch == 1
    assert error.code is ErrorCode.OFFER_FAILED
    assert channel.kind == "headless"


def test_media_packets_validate_shape() -> None:
    packet = VideoPacket(width=2, height=2, rgb=b"\x00" * 12, pts_ms=0.0)
    assert packet.size_bytes == 12
    with pytest.raises(ValueError):
        VideoPacket(width=2, height=2, rgb=b"\x00" * 11, pts_ms=0.0)

    audio = AudioPacket(pcm=b"\x00\x00" * 960, sample_rate=48000, pts_ms=20.0)
    assert audio.channels == 1
    assert audio.frame_count == 960
    assert audio.duration_ms == pytest.approx(20.0)

    stereo = AudioPacket(pcm=b"\x00\x00" * 1920, sample_rate=48000, pts_ms=0.0, channels=2)
    assert stereo.frame_count == 960
    assert stereo.duration_ms == pytest.approx(20.0)

    with pytest.raises(ValueError):
        AudioPacket(pcm=b"\x00", sample_rate=48000, pts_ms=0.0)
    with pytest.raises(ValueError):
        AudioPacket(pcm=b"\x00\x00" * 4, sample_rate=48000, pts_ms=0.0, channels=3)


def test_media_packets_carry_epoch() -> None:
    video = VideoPacket(width=2, height=2, rgb=b"\x00" * 12, pts_ms=0.0, epoch=3)
    audio = AudioPacket(pcm=b"\x00\x00" * 8, sample_rate=48000, pts_ms=0.0, epoch=3)
    assert video.epoch == 3
    assert audio.epoch == 3
    assert VideoPacket(width=1, height=1, rgb=b"\x00" * 3, pts_ms=0.0).epoch == 0
    with pytest.raises(ValueError):
        VideoPacket(width=1, height=1, rgb=b"\x00" * 3, pts_ms=0.0, epoch=-1)
    with pytest.raises(ValueError):
        AudioPacket(pcm=b"\x00\x00", sample_rate=48000, pts_ms=0.0, epoch=-1)


def test_media_reset_report_validation() -> None:
    report = MediaResetReport(
        epoch=2, cleared_video_packets=4, cleared_audio_packets=8, subscribers_cleared=1
    )
    assert report.epoch == 2
    assert report.cleared_audio_packets == 8
    assert MediaResetReport(epoch=0).subscribers_cleared == 0
    with pytest.raises(ValueError):
        MediaResetReport(epoch=-1)
    with pytest.raises(ValueError):
        MediaResetReport(epoch=0, cleared_video_packets=-1)


def test_render_frame_validate_shape() -> None:
    frame = RenderFrame(width=2, height=2, rgb=b"\x00" * 12, pts_ms=16.0, epoch=5)
    assert frame.pts_ms == 16.0
    assert frame.epoch == 5
    assert RenderFrame(width=2, height=2, rgb=b"\x00" * 12, pts_ms=0.0).epoch == 0
    with pytest.raises(ValueError):
        RenderFrame(width=4, height=4, rgb=b"\x00" * 12, pts_ms=0.0)
    with pytest.raises(ValueError):
        RenderFrame(width=2, height=2, rgb=b"\x00" * 12, pts_ms=0.0, epoch=-1)


def test_abstract_interface_surface() -> None:
    assert BaseA2FEngine.__abstractmethods__ == {
        "fps",
        "analysis_sample_rate",
        "start",
        "feed_audio",
        "end_stream",
        "read_frame",
        "reset",
        "aclose",
        "stats",
    }
    assert BaseRenderer.__abstractmethods__ == {
        "width",
        "height",
        "fps",
        "render",
        "aclose",
        "stats",
    }
    assert BaseStreamPublisher.__abstractmethods__ == {
        "has_subscribers",
        "start",
        "push_video",
        "push_audio",
        "aclose",
        "stats",
    }
    assert "reset_media" in MediaChannel.__abstractmethods__
    protocol_attrs = set(HeadlessMediaPipeline.__protocol_attrs__)
    assert {
        "start",
        "update_weights",
        "push_audio",
        "reset",
        "aclose",
        "stats",
    }.issubset(protocol_attrs)


def test_session_stats_ttff_and_activity() -> None:
    stats = SessionStats(started_at=10.0)
    ttff = stats.record_frame(seq=0, now=10.123)
    assert ttff == pytest.approx(123.0)
    assert stats.last_activity_at == pytest.approx(10.123)
    stats.record_audio(640, 1)
    assert stats.audio_bytes_in == 640
    assert stats.audio_chunks_in == 1
    assert stats.snapshot()["last_seq"] == 0


def test_session_touch_updates_every_call() -> None:
    stats = SessionStats(started_at=5.0)
    stats.record_frame(seq=0, now=5.5)
    assert stats.last_frame_at == pytest.approx(5.5)
    first_touch = stats.last_activity_at

    stats.touch(now=9.0)
    assert stats.last_activity_at == pytest.approx(9.0)
    assert stats.last_activity_at != first_touch

    # a second touch must move the timestamp forward again, not be ignored
    stats.touch(now=12.0)
    assert stats.last_activity_at == pytest.approx(12.0)

    # frames must not freeze activity when last_frame_at is already set
    stats.record_frame(seq=1, now=13.0)
    assert stats.last_activity_at == pytest.approx(13.0)
    assert stats.last_frame_at == pytest.approx(13.0)


def test_session_last_activity_prefers_latest_touch() -> None:
    session = SessionContext(
        session_id="s1",
        channel="c1",
        sample_rate=16000,
        channels=1,
        render_mode="none",
        engine=cast(BaseA2FEngine, _FakeEngine()),
    )
    session.stats.started_at = 1.0
    session.stats.record_frame(seq=0, now=2.0)
    assert session.last_activity == pytest.approx(2.0)
    session.stats.touch(now=7.5)
    assert session.last_activity == pytest.approx(7.5)


class _FakeEngine:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def reset(self, epoch: int) -> None:
        self.calls.append(f"engine.reset:{epoch}")

    async def aclose(self) -> None:
        self.calls.append("engine.aclose")


class _FakeHeadless:
    def __init__(self, engine: _FakeEngine) -> None:
        self.calls = engine.calls
        self.weight_epochs: list[int] = []

    async def start(self) -> None:
        self.calls.append("headless.start")

    def update_weights(self, weights: Any, pts_ms: float, epoch: int) -> None:
        self.weight_epochs.append(epoch)

    async def push_audio(self, pcm: bytes, sample_rate: int, channels: int) -> None:
        pass

    async def reset(self, epoch: int) -> None:
        self.calls.append(f"headless.reset:{epoch}")

    async def aclose(self) -> None:
        self.calls.append("headless.aclose")

    def stats(self) -> dict[str, Any]:
        return {"type": "fake"}


class _FakeChannel:
    def __init__(self, engine: _FakeEngine) -> None:
        self.calls = engine.calls
        self.epochs: list[int] = []

    def reset_media(self, epoch: int) -> MediaResetReport:
        self.epochs.append(epoch)
        self.calls.append(f"channel.reset_media:{epoch}")
        return MediaResetReport(
            epoch=epoch,
            cleared_video_packets=2,
            cleared_audio_packets=3,
            subscribers_cleared=1,
        )


def _session(
    engine: _FakeEngine,
    headless: _FakeHeadless | None = None,
    channel: _FakeChannel | None = None,
    render_mode: str = "headless",
) -> SessionContext:
    return SessionContext(
        session_id="s1",
        channel="c1",
        sample_rate=16000,
        channels=1,
        render_mode=cast(Any, render_mode),
        engine=cast(BaseA2FEngine, engine),
        headless=cast(HeadlessMediaPipeline | None, headless),
        media_channel=channel,
    )


def test_session_reset_pushes_epoch_to_all_collaborators() -> None:
    engine = _FakeEngine()
    headless = _FakeHeadless(engine)
    channel = _FakeChannel(engine)
    session = _session(engine, headless, channel)

    result = asyncio.run(session.reset())

    assert result.epoch == 1
    assert session.epoch == 1
    assert result.engine_reset is True
    assert result.media_cleared is True
    assert result.channel_reset is True
    assert result.cleared_video_packets == 2
    assert result.cleared_audio_packets == 3
    assert result.subscribers_cleared == 1
    assert result.elapsed_ms >= 0.0
    # media channel -> headless -> engine, all with the session-owned epoch
    assert engine.calls == [
        "channel.reset_media:1",
        "headless.reset:1",
        "engine.reset:1",
    ]
    assert channel.epochs == [1]
    assert session.stats.resets == 1


def test_session_reset_without_headless_still_clears_channel() -> None:
    """Pipeline 1 has a channel but no headless pipeline."""
    engine = _FakeEngine()
    channel = _FakeChannel(engine)
    session = _session(engine, headless=None, channel=channel, render_mode="none")

    result = asyncio.run(session.reset())

    assert result.media_cleared is True
    assert result.channel_reset is True
    assert engine.calls == ["channel.reset_media:1", "engine.reset:1"]


def test_session_reset_without_channel_reports_no_channel_reset() -> None:
    engine = _FakeEngine()
    headless = _FakeHeadless(engine)
    session = _session(engine, headless=headless, channel=None)

    result = asyncio.run(session.reset())

    assert result.channel_reset is False
    assert result.cleared_video_packets == 0
    assert engine.calls == ["headless.reset:1", "engine.reset:1"]


def test_session_reset_epoch_increments_monotonically() -> None:
    engine = _FakeEngine()
    channel = _FakeChannel(engine)
    session = _session(engine, headless=None, channel=channel, render_mode="none")

    asyncio.run(session.reset())
    asyncio.run(session.reset())
    third = asyncio.run(session.reset())

    assert third.epoch == 3
    assert channel.epochs == [1, 2, 3]
    assert session.stats.resets == 3


def test_session_aclose_is_idempotent() -> None:
    engine = _FakeEngine()
    headless = _FakeHeadless(engine)
    session = _session(engine, headless=headless)
    asyncio.run(session.aclose())
    asyncio.run(session.aclose())
    assert engine.calls == ["headless.aclose", "engine.aclose"]
    assert session.released is True
    assert session.stats.ended is True


def test_phase1_self_check_passes() -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_phase1.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "PHASE 1 CHECKS PASSED" in completed.stdout
