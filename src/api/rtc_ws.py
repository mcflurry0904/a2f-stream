"""WebRTC signaling endpoint: ``WS /ws/rtc?role=publisher|subscriber&channel=...``."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from src.rtc.hub import RtcHub, SignalingError, SignalingPeer
from src.schemas.protocol import (
    SIGNALING_COMMAND_ADAPTER,
    ErrorCode,
    ServerError,
    SignalingAnswer,
    SignalingBye,
    SignalingHello,
    SignalingIce,
    SignalingOffer,
    SignalingWelcome,
)

logger = logging.getLogger("a2f.api.rtc")

router = APIRouter()

_ROLES = {"publisher", "subscriber"}


def _valid_channel(channel: str) -> bool:
    if not channel or len(channel) > 64:
        return False
    return all(ch.isalnum() or ch in "._:-" for ch in channel)


@router.websocket("/ws/rtc")
async def rtc_websocket(ws: WebSocket, role: str = "", channel: str = "") -> None:
    await ws.accept()
    lock = asyncio.Lock()

    async def send(payload: Mapping[str, Any]) -> None:
        async with lock:
            await ws.send_text(json.dumps(dict(payload), separators=(",", ":")))

    if role not in _ROLES or not _valid_channel(channel):
        await send(
            ServerError(
                code=ErrorCode.BAD_REQUEST,
                message="role must be publisher|subscriber and channel must be a valid id",
            ).model_dump()
        )
        await _close_quietly(ws, 1008)
        return

    hub: RtcHub = ws.app.state.rtc
    metrics = ws.app.state.metrics
    peer: SignalingPeer = hub.create_peer(role, channel, send)
    metrics.inc("rtc_connections_total")
    metrics.add_gauge("rtc_ws_active", 1.0)
    await send(
        SignalingWelcome(
            role=role,
            channel=channel,
            server_time_ms=time.time() * 1000.0,
        ).model_dump()
    )
    try:
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                break
            text = message.get("text")
            if text is None:
                continue
            try:
                command = SIGNALING_COMMAND_ADAPTER.validate_json(text)
            except ValidationError as exc:
                await send(
                    ServerError(
                        code=ErrorCode.BAD_SIGNALING,
                        message="invalid signaling message",
                        detail={"errors": exc.errors(include_url=False)[:3]},
                    ).model_dump()
                )
                continue
            if isinstance(command, SignalingHello):
                if command.role != role or command.channel != channel:
                    await send(
                        ServerError(
                            code=ErrorCode.CHANNEL_MISMATCH,
                            message="hello does not match the socket role/channel",
                        ).model_dump()
                    )
                continue
            if isinstance(command, SignalingOffer):
                if command.role is not None and command.role != role:
                    await send(
                        ServerError(
                            code=ErrorCode.ROLE_MISMATCH,
                            message="offer role does not match the socket role",
                        ).model_dump()
                    )
                    continue
                if command.channel is not None and command.channel != channel:
                    await send(
                        ServerError(
                            code=ErrorCode.CHANNEL_MISMATCH,
                            message="offer channel does not match the socket channel",
                        ).model_dump()
                    )
                    continue
                try:
                    answer = await peer.handle_offer(command.sdp)
                except SignalingError as exc:
                    await send(
                        ServerError(code=exc.code, message=exc.message).model_dump()
                    )
                    break
                await send(
                    SignalingAnswer(
                        sdp=answer,
                        role=role,
                        channel=channel,
                    ).model_dump()
                )
            elif isinstance(command, SignalingIce):
                await peer.add_remote_ice(command.candidate or {})
            elif isinstance(command, SignalingBye):
                break
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("signaling socket failed: %s", exc)
        try:
            await send(
                ServerError(
                    code=ErrorCode.INTERNAL_ERROR, message="signaling failed"
                ).model_dump()
            )
        except Exception:
            pass
    finally:
        metrics.add_gauge("rtc_ws_active", -1.0)
        await peer.close(reason="signaling_socket_closed")
        # Close explicitly: returning from the handler alone leaves the client
        # waiting for a close frame under some ASGI transports.
        await _close_quietly(ws, 1000)


async def _close_quietly(ws: WebSocket, code: int) -> None:
    try:
        await ws.close(code=code)
    except Exception:  # pragma: no cover - already closed
        pass
