"""Unit tests for SessionManager registration, limits and idle reaping."""

from __future__ import annotations

import asyncio
from typing import cast

import pytest

from src.core.clock import now_s
from src.core.metrics import MetricsRegistry
from src.core.session import SessionContext
from src.core.session_manager import (
    DuplicateSessionError,
    SessionLimitError,
    SessionManager,
)
from src.engine.base import BaseA2FEngine


class FakeEngine:
    def __init__(self) -> None:
        self.reset_epochs: list[int] = []
        self.closed = False

    async def reset(self, epoch: int) -> None:
        self.reset_epochs.append(epoch)

    async def aclose(self) -> None:
        self.closed = True


def make_session(session_id: str = "s1", engine: FakeEngine | None = None) -> SessionContext:
    return SessionContext(
        session_id=session_id,
        channel=session_id,
        sample_rate=16000,
        channels=1,
        render_mode="none",
        engine=cast(BaseA2FEngine, engine or FakeEngine()),
    )


def test_register_and_unregister_track_active_sessions() -> None:
    metrics = MetricsRegistry()
    manager = SessionManager(max_sessions=2, metrics=metrics)
    session = make_session("alpha")

    async def scenario() -> None:
        await manager.register(session)
        assert manager.active_count == 1
        assert manager.get("alpha") is session
        assert metrics.get_gauge("sessions_active") == 1
        assert metrics.get_counter("sessions_started_total") == 1

        removed = await manager.unregister("alpha")
        assert removed is session
        assert manager.active_count == 0
        assert metrics.get_gauge("sessions_active") == 0
        assert await manager.unregister("alpha") is None

    asyncio.run(scenario())


def test_duplicate_session_id_is_rejected() -> None:
    manager = SessionManager(max_sessions=4, metrics=MetricsRegistry())
    session = make_session("dup")

    async def scenario() -> None:
        await manager.register(session)
        with pytest.raises(DuplicateSessionError):
            await manager.register(make_session("dup"))

    asyncio.run(scenario())


def test_session_limit_is_enforced() -> None:
    manager = SessionManager(max_sessions=1, metrics=MetricsRegistry())

    async def scenario() -> None:
        await manager.register(make_session("one"))
        with pytest.raises(SessionLimitError):
            await manager.register(make_session("two"))
        assert manager.active_count == 1

    asyncio.run(scenario())


def test_reap_idle_closes_only_stale_sessions() -> None:
    metrics = MetricsRegistry()
    manager = SessionManager(max_sessions=4, metrics=metrics)
    stale_engine = FakeEngine()
    fresh_engine = FakeEngine()
    stale = make_session("stale", stale_engine)
    fresh = make_session("fresh", fresh_engine)

    async def scenario() -> list[str]:
        await manager.register(stale)
        await manager.register(fresh)
        now = now_s()
        stale.stats.touch(now=now - 500.0)
        fresh.stats.touch(now=now)
        return await manager.reap_idle(timeout_s=60.0, now=now)

    reaped = asyncio.run(scenario())
    assert reaped == ["stale"]
    assert manager.active_count == 1
    assert manager.get("fresh") is fresh
    assert stale_engine.closed is True
    assert fresh_engine.closed is False
    assert metrics.get_gauge("sessions_active") == 1
    assert metrics.get_counter("sessions_reaped_total") == 1


def test_close_all_releases_every_session() -> None:
    manager = SessionManager(max_sessions=4, metrics=MetricsRegistry())
    engines = [FakeEngine(), FakeEngine(), FakeEngine()]

    async def scenario() -> None:
        for index, engine in enumerate(engines):
            await manager.register(make_session(f"s{index}", engine))
        await manager.close_all()
        assert manager.active_count == 0

    asyncio.run(scenario())
    assert all(engine.closed for engine in engines)


def test_snapshot_contains_session_and_engine_state() -> None:
    manager = SessionManager(max_sessions=2, metrics=MetricsRegistry())
    session = make_session("snap")

    async def scenario() -> list[dict[str, object]]:
        await manager.register(session)
        return manager.snapshot()

    snapshot = asyncio.run(scenario())
    assert len(snapshot) == 1
    assert snapshot[0]["session_id"] == "snap"
    assert snapshot[0]["render_mode"] == "none"
    assert "stats" in snapshot[0]
