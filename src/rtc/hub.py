"""WebRTC signaling hub built on aiortc.

One endpoint (``/ws/rtc``) serves both roles, distinguished by ``role``:

* ``publisher`` -- a browser sends its canvas video + mixed audio; the server
  relays the decoded media into the channel,
* ``subscriber`` -- the server attaches :class:`ChannelVideoTrack` /
  :class:`ChannelAudioTrack` so ``/tv`` can play any channel, no matter which
  pipeline produced it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from typing import Any, cast

from aiortc import (
    RTCConfiguration,
    RTCIceCandidate,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aioice import Candidate as IceCandidate

from configs.settings import Settings
from src.core.clock import now_s
from src.core.executor import MediaExecutor
from src.core.metrics import MetricsRegistry
from src.rtc.base import SignalingSender
from src.rtc.channel import InMemoryChannelRegistry, InMemoryMediaChannel
from src.rtc.relay import IncomingMediaRelay
from src.rtc.tracks import ChannelAudioTrack, ChannelVideoTrack
from src.schemas.protocol import ChannelState, ErrorCode, ServerError, SignalingState

logger = logging.getLogger("a2f.rtc.hub")

Sender = Callable[[dict[str, Any]], Awaitable[None]]


class SignalingError(RuntimeError):
    """Invalid signaling exchange (bad offer, duplicate offer, ...)."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _candidate_to_sdp(candidate: RTCIceCandidate) -> str:
    """Render an :class:`RTCIceCandidate` back into SDP attribute form.

    aiortc exposes the parsed fields rather than the original string, and the
    browser's ``RTCIceCandidate`` constructor needs the ``candidate:...`` text.
    """
    parts = [
        "candidate:"
        f"{candidate.foundation} {candidate.component} {candidate.protocol} "
        f"{candidate.priority} {candidate.ip} {candidate.port} typ {candidate.type}"
    ]
    if candidate.relatedAddress:
        parts.append(f"raddr {candidate.relatedAddress}")
    if candidate.relatedPort:
        parts.append(f"rport {candidate.relatedPort}")
    if candidate.tcpType:
        parts.append(f"tcptype {candidate.tcpType}")
    parts.append("generation 0")
    return " ".join(parts)


def _to_rtc_candidate(payload: dict[str, Any]) -> RTCIceCandidate | None:
    raw = payload.get("candidate")
    if not raw:
        return None
    text = str(raw)
    if text.startswith("candidate:"):
        text = text.split(":", 1)[1]
    parsed = IceCandidate.from_sdp(text)
    return RTCIceCandidate(
        component=parsed.component,
        foundation=parsed.foundation,
        ip=parsed.host,
        port=parsed.port,
        priority=parsed.priority,
        protocol=parsed.transport,
        type=parsed.type,
        relatedAddress=parsed.related_address,
        relatedPort=parsed.related_port,
        sdpMid=payload.get("sdpMid"),
        sdpMLineIndex=payload.get("sdpMLineIndex"),
        tcpType=parsed.tcptype,
    )


class SignalingPeer:
    """One WebRTC endpoint (publisher or subscriber) attached to a channel."""

    def __init__(
        self,
        hub: "RtcHub",
        role: str,
        channel_id: str,
        sender: SignalingSender,
    ) -> None:
        self.hub = hub
        self.role = role
        self.channel_id = channel_id
        self.peer_id = uuid.uuid4().hex
        self.created_at = now_s()
        self.state = "new"
        self.ice_candidates = 0
        self.subscription: Any = None
        self.relay: IncomingMediaRelay | None = None
        self.video_track: ChannelVideoTrack | None = None
        self.audio_track: ChannelAudioTrack | None = None
        self._sender = sender
        self._send_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._pc: RTCPeerConnection | None = None
        self._offer_lock = asyncio.Lock()
        self._answer_sent = False
        self._pending_ice: list[dict[str, Any]] = []
        self._closed = False
        self._closing = False

    # -- messaging ----------------------------------------------------------
    async def _send(self, payload: dict[str, Any]) -> None:
        async with self._send_lock:
            try:
                await self._sender(payload)
            except Exception:  # pragma: no cover - socket already gone
                logger.debug("peer %s could not deliver %s", self.peer_id[:8], payload.get("type"))

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _emit(self, payload: dict[str, Any]) -> None:
        self._spawn(self._send(payload))

    async def _emit_error(self, code: ErrorCode, message: str) -> None:
        await self._send(ServerError(code=code, message=message).model_dump())

    # -- offer / answer -----------------------------------------------------
    async def handle_offer(self, sdp: str) -> str:
        async with self._offer_lock:
            if self._closed:
                raise SignalingError(ErrorCode.OFFER_FAILED, "peer is closed")
            if self._pc is not None:
                raise SignalingError(
                    ErrorCode.OFFER_FAILED, "an offer was already negotiated on this socket"
                )
            pc = RTCPeerConnection(self.hub.rtc_configuration)
            self._pc = pc
            self._wire_peer(pc)
            if self.role == "publisher":
                await self._prepare_publisher()
            else:
                self.hub.channels.get_or_create(self.channel_id, "pending")
            try:
                await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
                if self.role == "subscriber":
                    self._attach_subscriber_tracks(pc)
                answer = await pc.createAnswer()
                await pc.setLocalDescription(answer)
            except SignalingError:
                await self.close(reason="offer_failed")
                raise
            except Exception as exc:
                await self.close(reason="offer_failed")
                raise SignalingError(
                    ErrorCode.OFFER_FAILED, f"cannot negotiate offer: {exc}"
                ) from exc
            self._answer_sent = True
            pending, self._pending_ice = self._pending_ice, []
            for payload in pending:
                self._emit(payload)
            self.hub.metrics.inc("rtc_offers_total")
            assert pc.localDescription is not None
            return pc.localDescription.sdp

    async def add_remote_ice(self, payload: dict[str, Any]) -> None:
        pc = self._pc
        if pc is None or self._closed:
            return
        try:
            candidate = _to_rtc_candidate(payload)
        except Exception as exc:
            logger.warning("ignoring malformed ICE candidate: %s", exc)
            return
        try:
            await pc.addIceCandidate(candidate)
            self.ice_candidates += 1
            self.hub.metrics.inc("rtc_remote_ice_candidates_total")
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("addIceCandidate failed: %s", exc)

    # -- peer wiring --------------------------------------------------------
    def _wire_peer(self, pc: RTCPeerConnection) -> None:
        @pc.on("icecandidate")
        def on_icecandidate(candidate: RTCIceCandidate | None) -> None:
            if candidate is None:
                return
            payload = {
                "type": "ice",
                "candidate": {
                    "candidate": _candidate_to_sdp(candidate),
                    "sdpMid": candidate.sdpMid,
                    "sdpMLineIndex": candidate.sdpMLineIndex,
                },
            }
            if self._answer_sent:
                self._emit(payload)
            else:
                self._pending_ice.append(payload)

        @pc.on("connectionstatechange")
        def on_state() -> None:
            self.state = pc.connectionState
            self.hub.metrics.set_gauge(
                "rtc_peers_active", float(self.hub.active_peer_count)
            )
            self._emit(
                SignalingState(
                    state=self.state,
                    role=cast(Any, self.role),
                    channel=self.channel_id,
                ).model_dump()
            )
            if self.state == "failed":
                self._spawn(self.close(reason="connection_failed"))
            elif self.state == "disconnected":
                self._spawn(self._close_if_still_disconnected(pc))

        @pc.on("track")
        def on_track(track: Any) -> None:
            if self.role == "publisher" and self.relay is not None:
                self.relay.attach(track)
                self.hub.metrics.inc("rtc_publisher_tracks_total")
            else:
                logger.debug("unexpected %s track on %s peer", track.kind, self.role)

    async def _close_if_still_disconnected(self, pc: RTCPeerConnection) -> None:
        await asyncio.sleep(5.0)
        if pc.connectionState == "disconnected":
            await self.close(reason="connection_timeout")

    async def _prepare_publisher(self) -> None:
        # A channel has a single publisher: stop the previous one *before* the
        # new relay starts so old and new frames never interleave.
        await self.hub.kick_publisher(self.channel_id, exclude_peer=self.peer_id)
        channel = self.hub.channels.get_or_create(self.channel_id, "workbench")
        channel.set_publisher(self.peer_id, "workbench")
        self.relay = IncomingMediaRelay(
            channel, self.hub.settings, self.hub.metrics, self.hub.executor
        )
        self.hub.metrics.inc("rtc_publishers_total")
        self.hub.notify_channel_state(channel)

    def _attach_subscriber_tracks(self, pc: RTCPeerConnection) -> None:
        channel = self.hub.channels.get_or_create(self.channel_id, "pending")
        try:
            self.subscription = channel.subscribe()
        except RuntimeError as exc:
            raise SignalingError(ErrorCode.OFFER_FAILED, str(exc)) from exc
        kinds = {transceiver.kind for transceiver in pc.getTransceivers()}
        if "video" in kinds:
            self.video_track = ChannelVideoTrack(self.subscription.video)
            pc.addTrack(self.video_track)
        if "audio" in kinds:
            self.audio_track = ChannelAudioTrack(
                self.subscription.audio, sample_rate=self.hub.settings.rtc_relay_audio_rate
            )
            pc.addTrack(self.audio_track)
        self.hub.metrics.inc("rtc_subscribers_total")
        self.hub.notify_channel_state(channel)

    # -- teardown -----------------------------------------------------------
    async def close(self, reason: str = "closed") -> None:
        if self._closing:
            return
        self._closing = True
        self._closed = True
        current = asyncio.current_task()
        for task in list(self._tasks):
            if task is not current:
                task.cancel()
        if self._pc is not None:
            try:
                await self._pc.close()
            except Exception:  # pragma: no cover - defensive
                pass
        channel = self.hub.channels.get(self.channel_id)
        if self.subscription is not None and channel is not None:
            channel.unsubscribe(self.subscription)
            self.subscription = None
            # Subscriber count changed: tell the remaining viewers.
            self.hub.notify_channel_state(channel)
        if self.relay is not None:
            await self.relay.close()
            self.relay = None
        if self.role == "publisher" and channel is not None:
            channel.clear_publisher(self.peer_id)
            self.hub.notify_channel_state(channel)
        self.state = "closed"
        self.hub.unregister(self)
        logger.info(
            "rtc peer closed peer=%s role=%s channel=%s reason=%s",
            self.peer_id[:8],
            self.role,
            self.channel_id,
            reason,
        )

    def stats(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "peer_id": self.peer_id,
            "role": self.role,
            "channel": self.channel_id,
            "state": self.state,
            "ice_candidates": self.ice_candidates,
            "uptime_s": round(now_s() - self.created_at, 3),
        }
        if self.video_track is not None:
            payload["video_track"] = self.video_track.stats()
        if self.audio_track is not None:
            payload["audio_track"] = self.audio_track.stats()
        if self.relay is not None:
            payload["relay"] = self.relay.stats()
        return payload


class RtcHub:
    """Process-wide peer table and channel-state fan-out (one per app)."""

    def __init__(
        self,
        settings: Settings,
        metrics: MetricsRegistry,
        channels: InMemoryChannelRegistry,
        executor: MediaExecutor,
    ) -> None:
        self.settings = settings
        self.metrics = metrics
        self.channels = channels
        self.executor = executor
        self._peers: dict[str, SignalingPeer] = {}
        # TODO(VERIFY_ON_CLOUD): confirm the AutoDL egress/NAT topology and the
        # TURN (or WHIP gateway) actually reachable from the public internet;
        # host candidates alone only work on localhost/LAN.
        self.rtc_configuration = RTCConfiguration(
            iceServers=[RTCIceServer(urls=url) for url in settings.ice_server_list]
        )

    @property
    def active_peer_count(self) -> int:
        return len(self._peers)

    @property
    def publisher_count(self) -> int:
        return sum(1 for peer in self._peers.values() if peer.role == "publisher")

    @property
    def subscriber_count(self) -> int:
        return sum(1 for peer in self._peers.values() if peer.role == "subscriber")

    def create_peer(self, role: str, channel_id: str, sender: SignalingSender) -> SignalingPeer:
        if role not in ("publisher", "subscriber"):
            raise SignalingError(ErrorCode.BAD_REQUEST, f"invalid role: {role}")
        peer = SignalingPeer(self, role, channel_id, sender)
        self._peers[peer.peer_id] = peer
        self.metrics.set_gauge("rtc_peers_active", float(self.active_peer_count))
        self.metrics.set_gauge("rtc_publishers_active", float(self.publisher_count))
        self.metrics.set_gauge("rtc_subscribers_active", float(self.subscriber_count))
        logger.info(
            "rtc peer created peer=%s role=%s channel=%s",
            peer.peer_id[:8],
            role,
            channel_id,
        )
        return peer

    def unregister(self, peer: SignalingPeer) -> None:
        self._peers.pop(peer.peer_id, None)
        self.metrics.set_gauge("rtc_peers_active", float(self.active_peer_count))
        self.metrics.set_gauge("rtc_publishers_active", float(self.publisher_count))
        self.metrics.set_gauge("rtc_subscribers_active", float(self.subscriber_count))

    async def kick_publisher(self, channel_id: str, exclude_peer: str) -> None:
        """Stop the previous publisher of ``channel_id`` before a new one starts."""
        stale = [
            peer
            for peer in list(self._peers.values())
            if peer.role == "publisher"
            and peer.channel_id == channel_id
            and peer.peer_id != exclude_peer
        ]
        for peer in stale:
            peer._emit(
                ServerError(
                    code=ErrorCode.REPLACED,
                    message="replaced by a new publisher on this channel",
                ).model_dump()
            )
        await asyncio.gather(
            *(peer.close(reason="replaced_by_new_publisher") for peer in stale),
            return_exceptions=True,
        )

    def notify_channel_state(self, channel: InMemoryMediaChannel) -> None:
        payload = ChannelState(
            channel=channel.channel_id,
            kind=channel.publish_kind,
            publisher_online=channel.publisher_online,
            subscribers=channel.subscriber_count,
            video_ready=channel.video_ready,
            audio_ready=channel.audio_ready,
        ).model_dump()
        for peer in list(self._peers.values()):
            if peer.role == "subscriber" and peer.channel_id == channel.channel_id:
                peer._emit(payload)

    def snapshot(self) -> list[dict[str, Any]]:
        return [peer.stats() for peer in self._peers.values()]

    async def aclose(self) -> None:
        peers = list(self._peers.values())
        await asyncio.gather(
            *(peer.close(reason="server_shutdown") for peer in peers), return_exceptions=True
        )
