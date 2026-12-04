"""Session registry with concurrency limits and idle reaping."""

from __future__ import annotations

import asyncio
from src.core.clock import now_s
from src.core.metrics import MetricsSink
from src.core.session import SessionContext


class SessionLimitError(RuntimeError):
    """The configured concurrent session budget is exhausted."""


class DuplicateSessionError(RuntimeError):
    """The session id is already in use."""


class SessionManager:
    """Owns the process-wide session table (one instance per app)."""

    def __init__(self, max_sessions: int, metrics: MetricsSink) -> None:
        if max_sessions <= 0:
            raise ValueError("max_sessions must be positive")
        self._max_sessions = max_sessions
        self._metrics = metrics
        self._sessions: dict[str, SessionContext] = {}
        self._lock = asyncio.Lock()

    @property
    def max_sessions(self) -> int:
        return self._max_sessions

    @property
    def active_count(self) -> int:
        return len(self._sessions)

    def get(self, session_id: str) -> SessionContext | None:
        return self._sessions.get(session_id)

    def all(self) -> list[SessionContext]:
        return list(self._sessions.values())

    async def register(self, session: SessionContext) -> None:
        async with self._lock:
            if session.session_id in self._sessions:
                raise DuplicateSessionError(session.session_id)
            if len(self._sessions) >= self._max_sessions:
                raise SessionLimitError(f"session limit reached ({self._max_sessions})")
            self._sessions[session.session_id] = session
            count = len(self._sessions)
        self._metrics.set_gauge("sessions_active", float(count))
        self._metrics.inc("sessions_started_total")

    async def unregister(self, session_id: str) -> SessionContext | None:
        async with self._lock:
            session = self._sessions.pop(session_id, None)
            count = len(self._sessions)
        self._metrics.set_gauge("sessions_active", float(count))
        return session

    async def reap_idle(
        self, timeout_s: float, now: float | None = None
    ) -> list[str]:
        """Close and drop sessions idle for longer than ``timeout_s``."""
        stamp = now_s() if now is None else now
        stale: list[SessionContext] = []
        async with self._lock:
            for session in list(self._sessions.values()):
                if stamp - session.last_activity > timeout_s:
                    stale.append(self._sessions.pop(session.session_id))
            count = len(self._sessions)
        self._metrics.set_gauge("sessions_active", float(count))
        for session in stale:
            await session.aclose()
        if stale:
            self._metrics.inc("sessions_reaped_total", len(stale))
        return [session.session_id for session in stale]

    async def close_all(self) -> None:
        async with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        self._metrics.set_gauge("sessions_active", 0.0)
        for session in sessions:
            await session.aclose()

    def snapshot(self) -> list[dict[str, object]]:
        return [session.snapshot() for session in self._sessions.values()]
