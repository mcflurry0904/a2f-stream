"""Per-client session state contract.

A session owns exactly one engine, at most one headless media pipeline, and the
counters exposed to ``/metrics``. Nothing in this module touches global state,
so two sessions can never mix audio, weights or epochs.

``SessionContext`` is the **single source of truth for ``epoch``**: engines and
pipelines never keep their own counter, they receive the authoritative value on
every ``reset(epoch)`` call. This prevents the session, the engine and the media
channel from drifting apart after a barge-in.

The engine, the headless pipeline and the media channel are referenced through
structural protocols defined here, so ``src.core`` never imports
``src.engine`` / ``src.pipeline`` / ``src.rtc`` at runtime (see
``docs/ARCHITECTURE.md`` §3 "Layering").
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Protocol, runtime_checkable

from src.core.clock import now_s
from src.core.media import MediaResetReport
from src.schemas.protocol import ChannelId, RenderMode, SessionId

if TYPE_CHECKING:  # pragma: no cover - typing only
    from src.engine.base import BaseA2FEngine
    from src.pipeline.base import HeadlessMediaPipeline

EPOCH_START = 0


@runtime_checkable
class MediaResetter(Protocol):
    """Minimal channel surface needed to invalidate media on barge-in.

    Implemented by ``src.rtc.base.MediaChannel``; declared here to keep the
    dependency direction ``core <- rtc`` and to let tests inject a fake.
    """

    def reset_media(self, epoch: int) -> MediaResetReport:
        """Drop every queued packet that belongs to an older epoch."""


@dataclass
class SessionStats:
    """Mutable per-session counters (single event-loop task owns writes).

    All timestamps come from :func:`src.core.clock.now_s` (``perf_counter``) so
    sub-millisecond TTFF / reset latency survives on Windows.
    """

    started_at: float = field(default_factory=now_s)
    first_frame_at: float | None = None
    last_frame_at: float | None = None
    last_activity_at: float | None = None
    frames_out: int = 0
    frames_dropped: int = 0
    audio_bytes_in: int = 0
    audio_chunks_in: int = 0
    resets: int = 0
    last_seq: int = -1
    ended: bool = False

    def touch(self, now: float | None = None) -> None:
        """Mark the session as active right now.

        Must update unconditionally: a long-running stream keeps producing
        frames, and the idle reaper compares against this value rather than
        against the first frame timestamp.
        """
        self.last_activity_at = now_s() if now is None else now

    def record_audio(self, byte_count: int, chunk_count: int = 1) -> None:
        self.audio_bytes_in += byte_count
        self.audio_chunks_in += chunk_count
        self.touch()

    def record_frame(self, seq: int, now: float | None = None) -> float:
        """Record an emitted frame and return the time-to-first-frame in ms."""
        stamp = now_s() if now is None else now
        if self.first_frame_at is None:
            self.first_frame_at = stamp
        self.frames_out += 1
        self.last_seq = seq
        self.last_frame_at = stamp
        self.touch(stamp)
        return (self.first_frame_at - self.started_at) * 1000.0

    def snapshot(self) -> dict[str, Any]:
        now = now_s()
        ttff_ms = (
            (self.first_frame_at - self.started_at) * 1000.0
            if self.first_frame_at is not None
            else None
        )
        active_at = self.last_activity_at or self.last_frame_at or self.started_at
        return {
            "uptime_s": round(now - self.started_at, 3),
            "idle_s": round(now - active_at, 3),
            "frames_out": self.frames_out,
            "frames_dropped": self.frames_dropped,
            "last_seq": self.last_seq,
            "audio_bytes_in": self.audio_bytes_in,
            "audio_chunks_in": self.audio_chunks_in,
            "resets": self.resets,
            "ttff_ms": round(ttff_ms, 3) if ttff_ms is not None else None,
            "ended": self.ended,
        }


@dataclass(frozen=True, slots=True)
class SessionResetResult:
    """Outcome of a barge-in reset, reported back to the client."""

    epoch: int
    elapsed_ms: float
    media_cleared: bool
    engine_reset: bool
    channel_reset: bool = False
    cleared_video_packets: int = 0
    cleared_audio_packets: int = 0
    subscribers_cleared: int = 0


@dataclass
class SessionContext:
    """Everything that belongs to one client's stream."""

    session_id: SessionId
    channel: ChannelId
    sample_rate: int
    channels: int
    render_mode: RenderMode
    engine: "BaseA2FEngine"
    model_id: str | None = None
    model_path: Path | None = None
    emotion_params: Mapping[str, float] = field(default_factory=dict)
    stats: SessionStats = field(default_factory=SessionStats)
    headless: "HeadlessMediaPipeline | None" = None
    media_channel: MediaResetter | None = None
    epoch: int = EPOCH_START
    released: bool = False

    @property
    def created_at(self) -> float:
        return self.stats.started_at

    @property
    def last_activity(self) -> float:
        return (
            self.stats.last_activity_at
            or self.stats.last_frame_at
            or self.stats.started_at
        )

    def touch(self) -> None:
        self.stats.touch()

    async def reset(self) -> SessionResetResult:
        """Barge-in: invalidate the current epoch, clear buffers, reset state.

        ``SessionContext`` owns the epoch counter; the new value is pushed to
        every collaborator so no component keeps a private counter. Order is
        part of the contract:

        1. bump ``epoch`` -- every frame/packet already in flight becomes
           identifiable as stale (invariant I1),
        2. clear the media channel queues (``reset_media``) -- runs for both
           pipelines, because both publish into a ``MediaChannel``,
        3. reset the headless pipeline (pipeline 2 only) with the same epoch,
        4. reset the engine with the same epoch; ``seq``/``pts_ms`` restart at
           zero and subsequent frames carry the new epoch.

        The method must complete inside the 100 ms budget from SPEC.md phase 2.
        It MUST NOT wait for an in-flight inference: the epoch check discards
        that result instead.
        """
        started = now_s()
        self.epoch += 1
        self.stats.resets += 1
        epoch = self.epoch

        report: MediaResetReport | None = None
        if self.media_channel is not None:
            report = self.media_channel.reset_media(epoch)

        media_cleared = False
        if self.headless is not None:
            await self.headless.reset(epoch)
            media_cleared = True

        await self.engine.reset(epoch)
        self.stats.touch()

        return SessionResetResult(
            epoch=epoch,
            elapsed_ms=(now_s() - started) * 1000.0,
            media_cleared=media_cleared or report is not None,
            engine_reset=True,
            channel_reset=report is not None,
            cleared_video_packets=report.cleared_video_packets if report else 0,
            cleared_audio_packets=report.cleared_audio_packets if report else 0,
            subscribers_cleared=report.subscribers_cleared if report else 0,
        )

    async def aclose(self) -> None:
        """Release everything owned by the session; safe to call twice."""
        if self.released:
            return
        self.released = True
        self.stats.ended = True
        try:
            if self.headless is not None:
                await self.headless.aclose()
                self.headless = None
        finally:
            await self.engine.aclose()

    def snapshot(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "channel": self.channel,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "render_mode": self.render_mode,
            "model_id": self.model_id,
            "model_path": str(self.model_path) if self.model_path is not None else None,
            "epoch": self.epoch,
            "stats": self.stats.snapshot(),
        }
        if self.headless is not None:
            payload["headless"] = self.headless.stats()
        return payload
