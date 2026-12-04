"""Operational endpoints: ``/health``, ``/metrics`` and read-only introspection."""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from configs.arkit import ARKIT_BLENDSHAPE_COUNT, ARKIT_BLENDSHAPE_NAMES
from configs.settings import Settings
from src.core.clock import now_s
from src.core.executor import MediaExecutor
from src.core.models import (
    GlbInfo,
    ModelError,
    inspect_glb,
    list_models,
    resolve_model_path,
)
from src.core.session_manager import SessionManager

router = APIRouter()


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


@router.get("/health")
async def health(request: Request) -> JSONResponse:
    settings = _settings(request)
    sessions: SessionManager = request.app.state.sessions
    data_dir_ok = settings.data_dir.is_dir() and os.access(settings.data_dir, os.W_OK)
    payload = {
        "status": "ok" if data_dir_ok else "degraded",
        "app": settings.app_name,
        "version": settings.app_version,
        "phase": 5,
        "engine_type": settings.engine_type,
        "engine_fps": settings.engine_fps,
        "sample_rate": settings.default_sample_rate,
        "channels": settings.default_channels,
        "chunk_ms": settings.audio_chunk_ms,
        "data_dir": str(settings.data_dir),
        "data_dir_writable": data_dir_ok,
        "uptime_s": round(now_s() - request.app.state.started_at, 3),
        "sessions_active": sessions.active_count,
        "max_sessions": sessions.max_sessions,
        "server_time_ms": time.time() * 1000.0,
    }
    return JSONResponse(payload, status_code=200 if data_dir_ok else 503)


@router.get("/metrics")
async def metrics(request: Request) -> JSONResponse:
    registry = request.app.state.metrics
    sessions: SessionManager = request.app.state.sessions
    settings = _settings(request)
    payload = registry.snapshot()
    payload["runtime"] = {
        "pid": os.getpid(),
        "python": sys.version.split()[0],
        "threads": threading.active_count(),
        "platform": sys.platform,
        "engine_type": settings.engine_type,
        "engine_fps": settings.engine_fps,
        "data_dir": str(settings.data_dir),
    }
    payload["sessions"] = _session_snapshots(sessions)
    payload["channels"] = request.app.state.channels.snapshot()
    payload["rtc_peers"] = request.app.state.rtc.snapshot()
    return JSONResponse(payload)


@router.get("/metrics/prometheus", response_class=PlainTextResponse)
async def metrics_prometheus(request: Request) -> PlainTextResponse:
    settings = _settings(request)
    if not settings.metrics_enable_prometheus:
        raise HTTPException(status_code=404, detail="prometheus metrics disabled")
    registry = request.app.state.metrics
    sessions: SessionManager = request.app.state.sessions
    return PlainTextResponse(
        registry.render_prometheus(
            [("sessions_active", float(sessions.active_count))]
        )
    )


@router.get("/api/arkit")
async def arkit_blendshapes() -> dict[str, object]:
    return {"count": ARKIT_BLENDSHAPE_COUNT, "names": list(ARKIT_BLENDSHAPE_NAMES)}


@router.get("/api/info")
async def info(request: Request) -> dict[str, object]:
    settings = _settings(request)
    return {
        "app": settings.app_name,
        "version": settings.app_version,
        "phase": 5,
        "engine_type": settings.engine_type,
        "engine_fps": settings.engine_fps,
        "sample_rate": settings.default_sample_rate,
        "channels": settings.default_channels,
        "chunk_ms": settings.audio_chunk_ms,
        "arkit_count": ARKIT_BLENDSHAPE_COUNT,
        "max_sessions": settings.max_sessions,
        "render_backend": settings.render_backend,
        "render": {
            "backend": settings.render_backend,
            "width": settings.render_width,
            "height": settings.render_height,
            "fps": settings.render_fps,
            "when_idle": settings.render_when_idle,
            "browser_channel": settings.render_browser_channel,
        },
        "demo_model": _demo_model_id(settings),
        "relay": {
            "max_width": settings.relay_max_width,
            "max_height": settings.relay_max_height,
            "max_fps": settings.relay_max_fps,
            "video_bitrate_kbps": settings.relay_video_bitrate_kbps,
        },
        "ice_servers": list(settings.ice_server_list),
    }


@router.get("/api/models")
async def models(request: Request) -> dict[str, object]:
    settings = _settings(request)
    return {
        "models": list_models(settings),
        "roots": [str(root) for root in settings.model_roots],
    }


@router.get("/api/models/inspect")
async def inspect_model(
    request: Request, model_id: str = Query(min_length=1, max_length=256)
) -> dict[str, object]:
    settings = _settings(request)
    executor: MediaExecutor = request.app.state.executor
    try:
        path = resolve_model_path(model_id, settings)
        if path is None:
            raise HTTPException(status_code=404, detail="model not found")
        info: GlbInfo = await executor.run(inspect_glb, path)
    except ModelError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    payload: dict[str, object] = dict(info.as_dict())
    payload["model_id"] = model_id
    return payload


@router.get("/api/models/file/{model_id:path}")
async def model_file(request: Request, model_id: str) -> FileResponse:
    """Serve a sandboxed `.glb` so the headless renderer can load it same-origin."""
    settings = _settings(request)
    try:
        path = resolve_model_path(model_id, settings)
    except ModelError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if path is None:
        raise HTTPException(status_code=404, detail="model not found")
    return FileResponse(
        path, media_type="model/gltf-binary", filename=path.name
    )


@router.get("/api/sessions")
async def sessions(request: Request) -> dict[str, object]:
    manager: SessionManager = request.app.state.sessions
    return {"sessions": _session_snapshots(manager)}


@router.get("/api/channels")
async def channels(request: Request) -> dict[str, object]:
    registry = request.app.state.channels
    snapshot = registry.snapshot()
    return {
        "channels": snapshot,
        "queue_limits": {
            "video": app_settings(request).rtc_video_queue_size,
            "audio": app_settings(request).rtc_audio_queue_size,
        },
    }


@router.get("/api/rtc")
async def rtc_peers(request: Request) -> dict[str, object]:
    hub = request.app.state.rtc
    return {"peers": hub.snapshot()}


def app_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _session_snapshots(manager: SessionManager) -> list[dict[str, Any]]:
    snapshots: list[dict[str, Any]] = []
    for session in manager.all():
        payload: dict[str, Any] = dict(session.snapshot())
        payload["engine"] = session.engine.stats()
        snapshots.append(payload)
    return snapshots


def _demo_model_id(settings: Settings) -> str | None:
    for entry in list_models(settings):
        if str(entry["name"]).endswith(".glb"):
            return str(entry["model_id"])
    return None
