"""FastAPI application factory, static hosting and lifespan wiring."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from configs.settings import PROJECT_ROOT, Settings, get_settings
from src.api import audio_ws, ops, rtc_ws
from src.core.clock import (
    disable_high_resolution_timer,
    enable_high_resolution_timer,
    now_s,
)
from src.core.executor import MediaExecutor
from src.core.metrics import MetricsRegistry
from src.core.session_manager import SessionManager
from src.rtc.channel import InMemoryChannelRegistry
from src.rtc.hub import RtcHub

logger = logging.getLogger("a2f.app")

WEB_ROOT = PROJECT_ROOT / "web"
ASSETS_ROOT = PROJECT_ROOT / "assets"
_SWEEP_INTERVAL_S = 10.0
_CHANNEL_SWEEP_IDLE_S = 60.0


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    settings.ensure_directories()
    sweeper = asyncio.create_task(_background_sweeper(app), name="a2f-sweeper")
    logger.info(
        "a2f-stream started engine=%s fps=%s web=%s",
        settings.engine_type,
        settings.engine_fps,
        WEB_ROOT.is_dir(),
    )
    try:
        yield
    finally:
        sweeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sweeper
        await app.state.rtc.aclose()
        await app.state.sessions.close_all()
        app.state.channels.close_all()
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
            removed = app.state.channels.sweep(idle_seconds=_CHANNEL_SWEEP_IDLE_S)
            if removed:
                logger.info("removed idle channels: %s", removed)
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
        description="Audio2Face blendshape streaming service (phase 5)",
        lifespan=lifespan,
    )
    channels = InMemoryChannelRegistry(settings)
    app.state.settings = settings
    app.state.metrics = metrics
    app.state.executor = MediaExecutor(prefix="a2f-worker")
    app.state.sessions = SessionManager(settings.max_sessions, metrics)
    app.state.channels = channels
    app.state.rtc = RtcHub(settings, metrics, channels, app.state.executor)
    app.state.started_at = now_s()
    for gauge in (
        "ws_audio_active",
        "sessions_active",
        "rtc_ws_active",
        "rtc_peers_active",
        "rtc_publishers_active",
        "rtc_subscribers_active",
        "headless_pipelines_active",
        "headless_renderers_active",
    ):
        metrics.set_gauge(gauge, 0.0)

    app.include_router(ops.router)
    app.include_router(audio_ws.router)
    app.include_router(rtc_ws.router)

    @app.get("/", include_in_schema=False)
    async def index() -> RedirectResponse:
        return RedirectResponse(url="/workbench/")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        return Response(status_code=204)

    _mount_static(app)
    return app


def _mount_static(app: FastAPI) -> None:
    for name, directory, mount_path in (
        ("workbench", WEB_ROOT / "workbench", "/workbench"),
        ("tv", WEB_ROOT / "tv", "/tv"),
        ("headless", WEB_ROOT / "headless", "/headless"),
        ("shared", WEB_ROOT / "shared", "/shared"),
        ("assets", ASSETS_ROOT, "/assets"),
    ):
        if directory.is_dir():
            app.mount(
                mount_path, StaticFiles(directory=str(directory), html=True), name=name
            )
        else:  # pragma: no cover - packaging mistake
            logger.warning("static directory missing: %s", directory)


def _configure_logging(settings: Settings) -> None:
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    )


app = create_app()
