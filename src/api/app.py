"""FastAPI application factory.

Phase 2 mounts only the operations endpoints and ``/ws/audio``. Static frontends
(``/workbench``, ``/tv``) and the ``/ws/rtc`` signaling endpoint arrive in phase 3.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from configs.settings import Settings, get_settings
from src.api import audio_ws, ops
from src.core.clock import (
    disable_high_resolution_timer,
    enable_high_resolution_timer,
    now_s,
)
from src.core.executor import MediaExecutor
from src.core.metrics import MetricsRegistry
from src.core.session_manager import SessionManager

logger = logging.getLogger("a2f.app")

_SWEEP_INTERVAL_S = 10.0


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    settings.ensure_directories()
    sweeper = asyncio.create_task(_background_sweeper(app), name="a2f-sweeper")
    logger.info(
        "a2f-stream phase 2 started engine=%s fps=%s data_dir=%s",
        settings.engine_type,
        settings.engine_fps,
        settings.data_dir,
    )
    try:
        yield
    finally:
        sweeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sweeper
        await app.state.sessions.close_all()
        app.state.executor.shutdown(wait=False)
        disable_high_resolution_timer()
        logger.info("a2f-stream stopped")


async def _background_sweeper(app: FastAPI) -> None:
    settings: Settings = app.state.settings
    sessions: SessionManager = app.state.sessions
    while True:
        await asyncio.sleep(_SWEEP_INTERVAL_S)
        try:
            reaped = await sessions.reap_idle(settings.session_idle_timeout_s)
            if reaped:
                logger.info("reaped idle sessions: %s", reaped)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("background sweeper error: %s", exc)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    _configure_logging(settings)
    enable_high_resolution_timer()

    metrics = MetricsRegistry()
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="Audio2Face blendshape streaming service (phase 2)",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.metrics = metrics
    app.state.executor = MediaExecutor(prefix="a2f-worker")
    app.state.sessions = SessionManager(settings.max_sessions, metrics)
    app.state.started_at = now_s()
    for gauge in ("ws_audio_active", "sessions_active"):
        metrics.set_gauge(gauge, 0.0)

    app.include_router(ops.router)
    app.include_router(audio_ws.router)

    @app.get("/", include_in_schema=False)
    async def index() -> JSONResponse:
        return JSONResponse(
            {
                "app": settings.app_name,
                "version": settings.app_version,
                "phase": 2,
                "endpoints": ["/health", "/metrics", "/ws/audio", "/docs"],
                "note": "web clients (/workbench, /tv) and /ws/rtc arrive in phase 3",
            }
        )

    return app


def _configure_logging(settings: Settings) -> None:
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    )


app = create_app()
