"""``/ws/audio``: PCM audio upstream, 60 FPS blendshape frames downstream.

Two render modes share the same socket and the same engine:

* ``render_mode="none"`` -- pipeline 1, the browser renders the model itself,
* ``render_mode="headless"`` -- pipeline 2, the server renders the ``.glb`` with
  :class:`src.pipeline.headless.HeadlessPipeline` and publishes a channel that
  ``/tv`` can subscribe to without any workbench open.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from configs.arkit import ARKIT_BLENDSHAPE_COUNT, ARKIT_BLENDSHAPE_NAMES
from configs.settings import Settings
from src.core.audio import AudioChunker
from src.core.executor import MediaExecutor
from src.core.metrics import MetricsRegistry
from src.core.models import ModelError, inspect_glb, model_url_for_path, resolve_model_path
from src.core.session import SessionContext
from src.core.session_manager import (
    DuplicateSessionError,
    SessionLimitError,
    SessionManager,
)
from src.engine.base import EngineError, EngineStartRequest, EngineUnavailableError
from src.engine.factory import create_engine
from src.pipeline.headless import HeadlessPipeline
from src.pipeline.publisher import WebRTCStreamPublisher
from src.pipeline.renderer import (
    RendererError,
    RendererUnavailable,
    create_renderer,
    headless_page_url,
)
from src.rtc.channel import InMemoryChannelRegistry, InMemoryMediaChannel
from src.schemas.protocol import (
    BlendshapeFrame,
    EndCommand,
    ErrorCode,
    ResetAck,
    ResetCommand,
    ServerError,
    SessionEnded,
    SessionStarted,
    StartCommand,
)

logger = logging.getLogger("a2f.api.audio")

router = APIRouter()

SUPPORTED_RENDER_MODES = ("none", "headless")


class ProtocolError(RuntimeError):
    """Client-visible protocol violation."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _send_text(ws: WebSocket, lock: asyncio.Lock, payload: str) -> None:
    async with lock:
        await ws.send_text(payload)


async def _send_error(
    ws: WebSocket, lock: asyncio.Lock, code: ErrorCode, message: str
) -> None:
    try:
        await _send_text(
            ws, lock, ServerError(code=code, message=message).model_dump_json()
        )
    except Exception:  # pragma: no cover - socket already gone
        logger.debug("could not deliver error frame %s", code)


async def _receive_start(ws: WebSocket, timeout_s: float) -> StartCommand:
    try:
        raw: Any = await asyncio.wait_for(ws.receive_json(), timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        raise ProtocolError(
            ErrorCode.START_TIMEOUT, "no start command received in time"
        ) from exc
    if not isinstance(raw, dict):
        raise ProtocolError(ErrorCode.BAD_START, "start command must be a JSON object")
    try:
        return StartCommand.model_validate(raw)
    except ValidationError as exc:
        raise ProtocolError(
            ErrorCode.BAD_START, f"invalid start command: {exc.error_count()} field(s)"
        ) from exc


async def _build_session(
    start: StartCommand,
    settings: Settings,
    sessions: SessionManager,
    executor: MediaExecutor,
    channels: InMemoryChannelRegistry,
    metrics: MetricsRegistry,
    base_url: str,
) -> SessionContext:
    if start.render_mode not in SUPPORTED_RENDER_MODES:
        raise ProtocolError(
            ErrorCode.NOT_IMPLEMENTED,
            f'render_mode="{start.render_mode}" is not supported; '
            f'use one of {", ".join(SUPPORTED_RENDER_MODES)}',
        )
    headless = start.render_mode == "headless"
    if headless and not start.model_id:
        raise ProtocolError(
            ErrorCode.MODEL_REQUIRED,
            'render_mode="headless" requires a model_id (.glb inside the model root)',
        )
    model_path = None
    if start.model_id:
        try:
            model_path = resolve_model_path(start.model_id, settings)
        except ModelError as exc:
            raise ProtocolError(ErrorCode.MODEL_ERROR, str(exc)) from exc
        if model_path is None:  # pragma: no cover - resolve returns None only for empty ids
            raise ProtocolError(ErrorCode.MODEL_NOT_FOUND, "model not found")

    channel_id = start.publish_channel or start.session_id
    session = SessionContext(
        session_id=start.session_id,
        channel=channel_id,
        sample_rate=start.sample_rate,
        channels=start.channels,
        render_mode=start.render_mode,
        engine=create_engine(settings, executor),
        model_id=start.model_id,
        model_path=model_path,
        emotion_params=dict(start.emotion_params),
    )
    # Binding the channel lets a barge-in clear subscriber queues through
    # SessionContext (invariant I1) for both pipelines.
    channel: InMemoryMediaChannel = channels.get_or_create(
        channel_id, "headless" if headless else "pending"
    )
    session.media_channel = channel

    if headless:
        session.headless = _build_headless_pipeline(
            session, channel, settings, executor, metrics, base_url, model_path
        )

    try:
        await sessions.register(session)
    except (DuplicateSessionError, SessionLimitError) as exc:
        await session.engine.aclose()
        raise ProtocolError(ErrorCode.SESSION_REJECTED, str(exc)) from exc

    try:
        await session.engine.start(
            EngineStartRequest(
                session_id=session.session_id,
                sample_rate=session.sample_rate,
                channels=session.channels,
                fps=settings.engine_fps,
                model_id=session.model_id,
                model_path=session.model_path,
                emotion_params=session.emotion_params,
            )
        )
        if session.headless is not None:
            # Warms the render backend (browser launch + .glb bind) so the first
            # audio packet already produces frames.
            await session.headless.start()
    except EngineUnavailableError as exc:
        await sessions.unregister(session.session_id)
        await session.aclose()
        raise ProtocolError(ErrorCode.ENGINE_UNAVAILABLE, str(exc)) from exc
    except EngineError as exc:
        await sessions.unregister(session.session_id)
        await session.aclose()
        raise ProtocolError(ErrorCode.ENGINE_ERROR, str(exc)) from exc
    except RendererUnavailable as exc:
        await sessions.unregister(session.session_id)
        await session.aclose()
        raise ProtocolError(ErrorCode.NOT_IMPLEMENTED, str(exc)) from exc
    except RendererError as exc:
        metrics.inc("headless_render_errors_total")
        await sessions.unregister(session.session_id)
        await session.aclose()
        raise ProtocolError(ErrorCode.ENGINE_UNAVAILABLE, str(exc)) from exc
    except Exception:
        await sessions.unregister(session.session_id)
        await session.aclose()
        raise
    return session


def _build_headless_pipeline(
    session: SessionContext,
    channel: InMemoryMediaChannel,
    settings: Settings,
    executor: MediaExecutor,
    metrics: MetricsRegistry,
    base_url: str,
    model_path: Path | None,
) -> HeadlessPipeline:
    """Create the renderer + publisher + pipeline for ``render_mode="headless"``."""
    model_url: str | None = None
    if model_path is not None:
        model_url = model_url_for_path(model_path, settings)
    elif settings.render_backend == "browser":
        raise ProtocolError(
            ErrorCode.MODEL_REQUIRED, "the browser renderer needs a .glb model"
        )
    try:
        renderer = create_renderer(
            settings,
            page_url=headless_page_url(base_url, settings),
            model_url=model_url,
            executor=executor,
            metrics=metrics,
        )
    except RendererError as exc:
        raise ProtocolError(ErrorCode.NOT_IMPLEMENTED, str(exc)) from exc
    publisher = WebRTCStreamPublisher(channel, session.session_id, metrics=metrics)
    return HeadlessPipeline(
        settings=settings,
        executor=executor,
        renderer=renderer,
        publisher=publisher,
        metrics=metrics,
        session_id=session.session_id,
        epoch=session.epoch,
    )


async def _sender_loop(
    ws: WebSocket,
    lock: asyncio.Lock,
    session: SessionContext,
    metrics: MetricsRegistry,
) -> None:
    engine = session.engine
    ttff_observed = False
    while True:
        frame = await engine.read_frame()
        if frame is None:
            break
        if frame.epoch != session.epoch:
            # reset happened: never leak frames from an older epoch
            continue
        payload = BlendshapeFrame(
            session_id=session.session_id,
            seq=frame.seq,
            pts_ms=frame.pts_ms,
            fps=engine.fps,
            epoch=frame.epoch,
            is_final=frame.is_final,
            weights=dict(frame.weights),
        ).model_dump_json()
        if session.headless is not None:
            # Latest-wins: the render loop always reads the newest weights.
            session.headless.update_weights(frame.weights, frame.pts_ms, frame.epoch)
        await _send_text(ws, lock, payload)
        ttff_ms = session.stats.record_frame(frame.seq)
        metrics.inc("blendshape_frames_total")
        if not ttff_observed:
            ttff_observed = True
            metrics.observe("ws_ttff_ms", ttff_ms)
    await _send_text(
        ws,
        lock,
        SessionEnded(
            session_id=session.session_id, frames=session.stats.frames_out
        ).model_dump_json(),
    )


async def _handle_reset(
    ws: WebSocket,
    lock: asyncio.Lock,
    session: SessionContext,
    metrics: MetricsRegistry,
) -> None:
    result = await session.reset()
    metrics.inc("reset_commands_total")
    metrics.observe("reset_latency_ms", result.elapsed_ms)
    await _send_text(
        ws,
        lock,
        ResetAck(
            session_id=session.session_id,
            epoch=result.epoch,
            server_time_ms=time.time() * 1000.0,
        ).model_dump_json(),
    )


async def _receive_loop(
    ws: WebSocket,
    lock: asyncio.Lock,
    session: SessionContext,
    settings: Settings,
    metrics: MetricsRegistry,
) -> str:
    chunker = AudioChunker(
        session.sample_rate, session.channels, settings.audio_chunk_ms
    )
    frame_bytes = 2 * session.channels
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return "disconnect"
        binary = message.get("bytes")
        if binary is not None:
            if len(binary) > settings.ws_max_message_bytes:
                raise ProtocolError(
                    ErrorCode.FRAME_TOO_LARGE, "audio packet exceeds WS_MAX_MESSAGE_BYTES"
                )
            if len(binary) % frame_bytes:
                binary = binary[: len(binary) - (len(binary) % frame_bytes)]
                metrics.inc("ws_audio_unaligned_trimmed_total")
            if not binary:
                continue
            chunks = chunker.push(binary)
            session.stats.record_audio(len(binary), len(chunks))
            metrics.inc("audio_bytes_in_total", len(binary))
            metrics.inc("audio_chunks_in_total", len(chunks))
            for chunk in chunks:
                await session.engine.feed_audio(chunk)
                if session.headless is not None:
                    await session.headless.push_audio(
                        chunk, session.sample_rate, session.channels
                    )
            continue

        text = message.get("text")
        if text is None:
            continue
        try:
            raw: Any = json.loads(text)
        except ValueError as exc:
            raise ProtocolError(
                ErrorCode.BAD_MESSAGE, "control frame is not valid JSON"
            ) from exc
        if not isinstance(raw, dict):
            raise ProtocolError(ErrorCode.BAD_MESSAGE, "control frame must be an object")
        command_type = raw.get("type")
        if command_type == "reset":
            try:
                ResetCommand.model_validate(raw)
            except ValidationError as exc:
                raise ProtocolError(ErrorCode.BAD_MESSAGE, "invalid reset command") from exc
            # Drop the partially buffered packet so pre-barge-in PCM cannot leak
            # into the new epoch.
            pending = chunker.pending_bytes
            chunker.reset()
            if pending:
                metrics.inc("ws_audio_reset_carry_dropped_bytes_total", pending)
            await _handle_reset(ws, lock, session, metrics)
        elif command_type == "end":
            try:
                EndCommand.model_validate(raw)
            except ValidationError as exc:
                raise ProtocolError(ErrorCode.BAD_MESSAGE, "invalid end command") from exc
            remainder = chunker.flush()
            if remainder is not None:
                await session.engine.feed_audio(remainder)
                if session.headless is not None:
                    # The padded tail is real audio too: render it on the new
                    # timeline instead of letting the last chunk go silent.
                    await session.headless.push_audio(
                        remainder, session.sample_rate, session.channels
                    )
            await session.engine.end_stream()
            metrics.inc("end_commands_total")
            return "end"
        elif command_type == "start":
            raise ProtocolError(
                ErrorCode.ALREADY_STARTED, "start was already sent on this socket"
            )
        else:
            raise ProtocolError(
                ErrorCode.BAD_MESSAGE, f"unknown control type: {command_type!r}"
            )


@router.websocket("/ws/audio")
async def audio_websocket(ws: WebSocket) -> None:
    app = ws.app
    settings: Settings = app.state.settings
    metrics: MetricsRegistry = app.state.metrics
    sessions: SessionManager = app.state.sessions
    channels: InMemoryChannelRegistry = app.state.channels
    executor: MediaExecutor = app.state.executor

    await ws.accept()
    lock = asyncio.Lock()
    session: SessionContext | None = None
    sender_task: asyncio.Task[None] | None = None
    metrics.inc("ws_audio_connections_total")
    metrics.add_gauge("ws_audio_active", 1.0)
    try:
        start = await _receive_start(ws, settings.ws_start_timeout_s)
        session = await _build_session(
            start,
            settings,
            sessions,
            executor,
            channels,
            metrics,
            _public_base_url(ws, settings),
        )

        found: list[str] = []
        missing: list[str] = []
        if session.model_path is not None:
            try:
                info = await executor.run(inspect_glb, session.model_path)
                found = list(info.arkit_found)
                missing = list(info.arkit_missing)
            except Exception as exc:  # pragma: no cover - unreadable asset
                logger.warning("model inspection failed: %s", exc)
                missing = list(ARKIT_BLENDSHAPE_NAMES)

        await _send_text(
            ws,
            lock,
            SessionStarted(
                session_id=session.session_id,
                channel=session.channel,
                fps=session.engine.fps,
                sample_rate=session.sample_rate,
                channels=session.channels,
                render_mode=session.render_mode,
                engine_type=settings.engine_type,
                model_id=session.model_id,
                model_path=str(session.model_path) if session.model_path else None,
                morph_targets_found=found,
                morph_targets_missing=missing,
                arkit_count=ARKIT_BLENDSHAPE_COUNT,
                server_time_ms=time.time() * 1000.0,
            ).model_dump_json(),
        )
        sender_task = asyncio.create_task(
            _sender_loop(ws, lock, session, metrics), name="a2f-sender"
        )
        if session.headless is not None:
            # Pipeline 2 registered itself as the channel's publisher.
            app.state.rtc.notify_channel_state(
                channels.get_or_create(session.channel, "headless")
            )
        reason = await _receive_loop(ws, lock, session, settings, metrics)
        if reason == "end":
            try:
                await asyncio.wait_for(
                    asyncio.shield(sender_task), timeout=settings.ws_end_flush_timeout_s
                )
            except asyncio.TimeoutError:
                logger.warning("session %s did not flush in time", session.session_id)
            await _close_quietly(ws, 1000)
    except ProtocolError as exc:
        metrics.inc("ws_errors_total")
        await _send_error(ws, lock, exc.code, exc.message)
        await _close_quietly(ws, 1008)
    except WebSocketDisconnect:
        logger.info("upstream websocket disconnected")
    except EngineUnavailableError as exc:
        metrics.inc("engine_unavailable_total")
        await _send_error(ws, lock, ErrorCode.ENGINE_UNAVAILABLE, str(exc))
        await _close_quietly(ws, 1011)
    except Exception as exc:  # pragma: no cover - defensive
        metrics.inc("ws_errors_total")
        logger.exception("audio websocket failed: %s", exc)
        await _send_error(
            ws, lock, ErrorCode.INTERNAL_ERROR, "internal server error"
        )
        await _close_quietly(ws, 1011)
    finally:
        metrics.add_gauge("ws_audio_active", -1.0)
        await _release_session(session, sender_task, sessions, channels, app.state.rtc)


async def _release_session(
    session: SessionContext | None,
    sender_task: asyncio.Task[None] | None,
    sessions: SessionManager,
    channels: InMemoryChannelRegistry,
    rtc: Any,
) -> None:
    """Tear a session down even when this handler task is being cancelled.

    Abandoning the cleanup would leak a headless renderer (Chromium process),
    which SPEC phase 4 explicitly forbids, so the work runs in its own task and
    is shielded from the cancellation that unwound the handler.
    """
    task = asyncio.create_task(
        _release_session_inner(session, sender_task, sessions, channels, rtc),
        name="a2f-session-release",
    )
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.shield(task)
        raise


async def _release_session_inner(
    session: SessionContext | None,
    sender_task: asyncio.Task[None] | None,
    sessions: SessionManager,
    channels: InMemoryChannelRegistry,
    rtc: Any,
) -> None:
    if sender_task is not None:
        if not sender_task.done():
            sender_task.cancel()
        await asyncio.gather(sender_task, return_exceptions=True)
    if session is None:
        return
    await sessions.unregister(session.session_id)
    channel = channels.get(session.channel)
    await session.aclose()
    if channel is not None:
        rtc.notify_channel_state(channel)


def _public_base_url(ws: WebSocket, settings: Settings) -> str:
    """Origin the headless browser should load the render page from."""
    override = settings.render_public_base_url.strip()
    if override:
        return override.rstrip("/")
    scheme = ws.headers.get("x-forwarded-proto") or "http"
    host = ws.headers.get("host") or f"127.0.0.1:{settings.port}"
    return f"{scheme}://{host}"


async def _close_quietly(ws: WebSocket, code: int) -> None:
    try:
        await ws.close(code=code)
    except Exception:  # pragma: no cover - already closed
        pass
