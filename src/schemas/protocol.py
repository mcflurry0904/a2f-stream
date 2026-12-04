"""Pydantic data contracts shared by both pipelines and the web clients.

These models are the single source of truth for the wire protocol:

* upstream ``/ws/audio`` control frames (client -> server),
* upstream PCM packets (binary, see :mod:`docs.PROTOCOL`),
* downstream 60 FPS blendshape frames (server -> client),
* ``/ws/rtc`` WebRTC signaling messages.

Every model forbids unknown fields so that a typo in a client implementation
fails loudly instead of silently degrading the stream.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from configs.arkit import ARKIT_BLENDSHAPE_NAMES, ARKIT_BLENDSHAPE_SET

PROTOCOL_VERSION = 1

SessionId = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
]
ChannelId = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
]
RenderMode = Literal["none", "headless"]
SignalingRole = Literal["publisher", "subscriber"]
ChannelKind = Literal["pending", "workbench", "headless"]

_SUPPORTED_SAMPLE_RATES: tuple[int, ...] = (8000, 16000, 22050, 24000, 32000, 44100, 48000)


class ErrorCode(StrEnum):
    """Stable machine-readable error codes used by both websockets."""

    BAD_REQUEST = "bad_request"
    BAD_START = "bad_start"
    START_TIMEOUT = "start_timeout"
    MODEL_ERROR = "model_error"
    MODEL_NOT_FOUND = "model_not_found"
    MODEL_REQUIRED = "model_required"
    SESSION_REJECTED = "session_rejected"
    ENGINE_ERROR = "engine_error"
    ENGINE_UNAVAILABLE = "engine_unavailable"
    FRAME_TOO_LARGE = "frame_too_large"
    BAD_MESSAGE = "bad_message"
    ALREADY_STARTED = "already_started"
    NOT_IMPLEMENTED = "not_implemented"
    INTERNAL_ERROR = "internal_error"
    BAD_SIGNALING = "bad_signaling"
    ROLE_MISMATCH = "role_mismatch"
    CHANNEL_MISMATCH = "channel_mismatch"
    OFFER_FAILED = "offer_failed"
    REPLACED = "replaced"


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Upstream control frames (client -> server over /ws/audio)
# ---------------------------------------------------------------------------
class StartCommand(_StrictModel):
    """Opens a streaming session.

    ``render_mode`` is the only extension over SPEC.md section 3.1:

    * ``none``  -- pipeline 1, the workbench renders the model in the browser,
    * ``headless`` -- pipeline 2, the server renders + publishes a channel.
    """

    type: Literal["start"]
    session_id: SessionId
    sample_rate: int = Field(default=16000, ge=8000, le=48000)
    channels: int = Field(default=1, ge=1, le=2)
    model_id: str | None = Field(default=None, max_length=256)
    emotion_params: dict[str, float] = Field(default_factory=dict)
    render_mode: RenderMode = "none"
    publish_channel: ChannelId | None = None

    @field_validator("model_id")
    @classmethod
    def _safe_model_id(cls, value: str | None) -> str | None:
        """Model ids are sandboxed relative paths, never arbitrary filesystem paths."""
        if value is None:
            return None
        raw = value.replace("\\", "/")
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
            raise ValueError("model_id must be relative to the configured model root")
        parts = [part for part in raw.split("/") if part]
        if not parts or any(part == ".." for part in parts):
            raise ValueError("model_id must not escape the model root")
        if not raw.lower().endswith(".glb"):
            raise ValueError("only .glb models are supported")
        return value

    @field_validator("sample_rate")
    @classmethod
    def _supported_rate(cls, value: int) -> int:
        if value not in _SUPPORTED_SAMPLE_RATES:
            raise ValueError(f"unsupported sample_rate: {value}")
        return value

    @field_validator("emotion_params")
    @classmethod
    def _bounded_emotions(cls, value: dict[str, float]) -> dict[str, float]:
        if len(value) > 32:
            raise ValueError("too many emotion_params")
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 40:
                raise ValueError("invalid emotion param name")
            if not (-1.0 <= float(item) <= 1.0):
                raise ValueError(f"emotion param {key!r} must be within [-1, 1]")
        return {key: float(item) for key, item in value.items()}


class EndCommand(_StrictModel):
    type: Literal["end"]


class ResetCommand(_StrictModel):
    type: Literal["reset"]


ControlCommand = Annotated[
    StartCommand | EndCommand | ResetCommand, Field(discriminator="type")
]
CONTROL_COMMAND_ADAPTER: TypeAdapter[StartCommand | EndCommand | ResetCommand] = (
    TypeAdapter(ControlCommand)
)


# ---------------------------------------------------------------------------
# Downstream frames (server -> client over /ws/audio)
# ---------------------------------------------------------------------------
class BlendshapeFrame(_StrictModel):
    """One 60 FPS blendshape sample on the session media timeline.

    ``pts_ms`` is milliseconds since the session (or the last ``reset``) origin.
    ``epoch`` is incremented on every ``reset``; clients MUST ignore frames whose
    epoch is older than the last ``reset_ack`` they received.
    """

    type: Literal["blendshape"] = "blendshape"
    session_id: SessionId
    seq: int = Field(ge=0)
    pts_ms: float = Field(ge=0.0)
    fps: int = Field(gt=0)
    epoch: int = Field(default=0, ge=0)
    is_final: bool = False
    # Reserved extension slot for a future binary payload (e.g. base64/base85).
    encoding: Literal["json"] = "json"
    weights: dict[str, float]

    @field_validator("weights")
    @classmethod
    def _canonical_weights(cls, value: dict[str, float]) -> dict[str, float]:
        if value.keys() != set(ARKIT_BLENDSHAPE_SET):
            missing = sorted(ARKIT_BLENDSHAPE_SET.difference(value))
            extra = sorted(set(value).difference(ARKIT_BLENDSHAPE_SET))
            raise ValueError(
                "weights must contain exactly the 52 ARKit targets "
                f"(missing={missing}, extra={extra})"
            )
        return {
            name: min(1.0, max(0.0, float(value[name])))
            for name in ARKIT_BLENDSHAPE_NAMES
        }


class SessionStarted(_StrictModel):
    type: Literal["started"] = "started"
    protocol_version: int = PROTOCOL_VERSION
    session_id: SessionId
    channel: ChannelId
    fps: int = Field(gt=0)
    sample_rate: int = Field(gt=0)
    channels: int = Field(ge=1, le=2)
    render_mode: RenderMode
    engine_type: Literal["mock", "real"]
    model_id: str | None = None
    model_path: str | None = None
    morph_targets_found: list[str] = Field(default_factory=list)
    morph_targets_missing: list[str] = Field(default_factory=list)
    arkit_count: int = Field(gt=0)
    server_time_ms: float


class SessionEnded(_StrictModel):
    type: Literal["end"] = "end"
    session_id: SessionId
    frames: int = Field(ge=0)
    reason: str = "client_end"


class ResetAck(_StrictModel):
    type: Literal["reset_ack"] = "reset_ack"
    session_id: SessionId
    epoch: int = Field(ge=0)
    server_time_ms: float


class ServerError(_StrictModel):
    type: Literal["error"] = "error"
    code: ErrorCode
    message: str
    detail: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# WebRTC signaling (JSON over /ws/rtc)
# ---------------------------------------------------------------------------
class SignalingHello(_StrictModel):
    type: Literal["hello"]
    role: SignalingRole
    channel: ChannelId


class SignalingOffer(_StrictModel):
    type: Literal["offer"]
    sdp: str = Field(min_length=1)
    role: SignalingRole | None = None
    channel: ChannelId | None = None


class SignalingIce(_StrictModel):
    type: Literal["ice"]
    candidate: dict[str, Any] | None = None


class SignalingBye(_StrictModel):
    type: Literal["bye"]


SignalingCommand = Annotated[
    SignalingHello | SignalingOffer | SignalingIce | SignalingBye,
    Field(discriminator="type"),
]
SIGNALING_COMMAND_ADAPTER: TypeAdapter[
    SignalingHello | SignalingOffer | SignalingIce | SignalingBye
] = TypeAdapter(SignalingCommand)


class SignalingWelcome(_StrictModel):
    type: Literal["welcome"] = "welcome"
    protocol_version: int = PROTOCOL_VERSION
    role: SignalingRole
    channel: ChannelId
    server_time_ms: float


class SignalingAnswer(_StrictModel):
    type: Literal["answer"] = "answer"
    sdp: str
    role: SignalingRole
    channel: ChannelId


class SignalingIceOut(_StrictModel):
    type: Literal["ice"] = "ice"
    candidate: dict[str, Any] | None = None


class SignalingState(_StrictModel):
    type: Literal["state"] = "state"
    state: str
    role: SignalingRole
    channel: ChannelId


class ChannelState(_StrictModel):
    """Pushed to subscribers whenever the channel's publisher changes."""

    type: Literal["channel"] = "channel"
    channel: ChannelId
    kind: ChannelKind = "pending"
    publisher_online: bool
    subscribers: int = Field(ge=0)
    video_ready: bool
    audio_ready: bool
