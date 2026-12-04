"""Per-client session state contract.

A session owns exactly one engine, at most one headless media pipeline, and the
counters exposed to ``/metrics``. Nothing in this module touches global state,
so two sessions can never mix audio, weights or epochs.

The engine and the headless pipeline are referenced through
``TYPE_CHECKING`` imports on purpose: ``src.core`` must not import the concrete
engine/pipeline packages at runtime, which keeps the dependency graph acyclic
(see ``docs/ARCHITECTURE.md`` section "Layering").
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from src.schemas.protocol import ChannelId, RenderMode, SessionId

if TYPE_CHECKING:  # pragma: no cover - typing only
    from src.engine.base import BaseA2FEngine
    from src.pipeline.base import HeadlessMediaPipeline

EPOCH_START = 0


@dataclass
class SessionStats:
    """Mutable per-session counters (single event-loop task owns writes)."""

    started_at: float = field(default_factory=time.monotonic)
    first_frame_at: float | None = None
    last_frame_at: float | None = None
    frames_out: int = 0
    frames_dropped: int = 0
    audio_bytes_in: int = 0
    audio_chunks_in: int = 0
    resets: int = 0
    last_seq: int = -1
    ended: bool = False

    def record_audio(self, byte_count: int, chunk_count: int = 1) -> None:
        self.audio_bytes_in += byte_count
        self.audio_chunks_in += chunk_count

    def record_frame(self, seq: int, now: float | None = None) -> float:
        """Record an emitted frame and return the time-to-first-frame in ms."""
        stamp = time.monotonic() if now is None else now
        if self.first_frame_at is None:
            self.first_frame_at = stamp
        self.frames_out += 1
        self.last_seq = seq
        self.last_frame_at = stamp
        return (self.first_frame_at - self.started_at) * 1000.0

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        ttff_ms = (
            (self.first_frame_at - self.started_at) * 1000.0
            if self.first_frame_at is not None
            else None
        )
        return {
            "uptime_s": round(now - self.started_at, 3),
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
    epoch: int = EPOCH_START
    released: bool = False

    @property
    def created_at(self) -> float:
        return self.stats.started_at

    @property
    def last_activity(self) -> float:
        return self.stats.last_frame_at or self.stats.started_at

    def touch(self) -> None:
        if self.stats.last_frame_at is None:
            self.stats.last_frame_at = time.monotonic()

    async def reset(self) -> SessionResetResult:
        """Barge-in: invalidate the current epoch, clear buffers, reset state.

        Order matters and is part of the contract:

        1. bump ``epoch`` so every frame already in flight is identifiable,
        2. reset the headless media pipeline (drops queued audio, rests the
           face) when pipeline 2 is active,
        3. reset the engine (clears the input ring, ``seq``/``pts_ms`` restart
           at zero and the backend state is dropped).

        The method must complete inside the 100 ms budget from SPEC.md phase 2.
        Implementations MUST NOT wait for an in-flight inference: they
        invalidate by epoch instead.
        """
        started = time.monotonic()
        self.epoch += 1
        self.stats.resets += 1
        media_cleared = False
        if self.headless is not None:
            await self.headless.reset()
            media_cleared = True
        await self.engine.reset()
        return SessionResetResult(
            epoch=self.epoch,
            elapsed_ms=(time.monotonic() - started) * 1000.0,
            media_cleared=media_cleared,
            engine_reset=True,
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
