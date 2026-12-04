#!/usr/bin/env python
"""Phase 3 acceptance: real WebRTC loopback through ``/ws/rtc``.

Spawns the service, publishes a synthetic canvas-like video track plus a sine
audio track as ``publisher``, then subscribes the way ``/tv`` does and verifies
that media actually arrives. This exercises the whole pipeline-1 media path:

    publisher tracks -> IncomingMediaRelay -> MediaChannel ->
    ChannelVideoTrack / ChannelAudioTrack -> subscriber tracks

Usage::

    python tests/test_rtc_loopback.py                  # spawn a temporary server
    python tests/test_rtc_loopback.py --url ws://127.0.0.1:6006
"""

from __future__ import annotations

import argparse
import asyncio
import fractions
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

import av
import numpy as np
import websockets

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIDTH, HEIGHT = 640, 480
AUDIO_RATE = 48000
FRAME_MS = 20


# ---------------------------------------------------------------------------
# synthetic publisher media
# ---------------------------------------------------------------------------
def build_tracks() -> tuple[Any, Any]:
    """Video pattern + sine audio, mimicking what the workbench captures."""
    from aiortc import AudioStreamTrack, VideoStreamTrack
    from aiortc.mediastreams import MediaStreamError

    class PatternTrack(VideoStreamTrack):
        kind = "video"

        def __init__(self) -> None:
            super().__init__()
            self.frames = 0

        async def recv(self) -> Any:
            if self.readyState != "live":
                raise MediaStreamError
            pts, time_base = await self.next_timestamp()
            self.frames += 1
            array = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
            array[:, :, 0] = 24
            array[:, :, 1] = 36
            bar = (self.frames * 8) % WIDTH
            array[:, bar : bar + 40, 2] = 220
            array[::32, :, :] = 96
            frame = av.VideoFrame.from_ndarray(array, format="rgb24")
            frame.pts, frame.time_base = pts, time_base
            return frame

    class SineTrack(AudioStreamTrack):
        kind = "audio"

        def __init__(self) -> None:
            super().__init__()
            self.sent_samples = 0
            self.started_at = time.perf_counter()

        async def recv(self) -> Any:
            if self.readyState != "live":
                raise MediaStreamError
            count = int(AUDIO_RATE * FRAME_MS / 1000)
            t = (np.arange(count) + self.sent_samples) / AUDIO_RATE
            data = (np.sin(2 * np.pi * 440 * t) * 12000).astype("<i2").reshape(1, -1)
            frame = av.AudioFrame.from_ndarray(
                np.ascontiguousarray(data), format="s16", layout="mono"
            )
            frame.sample_rate = AUDIO_RATE
            frame.pts = self.sent_samples
            frame.time_base = fractions.Fraction(1, AUDIO_RATE)
            self.sent_samples += count
            delay = self.started_at + self.sent_samples / AUDIO_RATE - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            return frame

    return PatternTrack(), SineTrack()


# ---------------------------------------------------------------------------
# signaling
# ---------------------------------------------------------------------------
async def negotiate(
    role: str, channel: str, rtc_url: str, pc: Any, *, sdp_timeout: float = 20.0
) -> dict[str, Any]:
    """Full offer/answer + trickle ICE exchange with the server."""
    from aiortc import RTCIceCandidate, RTCSessionDescription

    from src.rtc.hub import _to_rtc_candidate  # same parser as the server side

    ws = await websockets.connect(
        f"{rtc_url}?role={role}&channel={channel}", max_size=8 * 1024 * 1024
    )
    welcome = json.loads(await ws.recv())
    if welcome.get("type") != "welcome":
        raise RuntimeError(f"expected welcome, got {welcome}")

    pending: list[dict[str, Any]] = []
    answer_received = [False]

    @pc.on("icecandidate")
    def on_candidate(candidate: Any) -> None:
        if candidate is None:
            return
        payload = {
            "type": "ice",
            "candidate": {
                "candidate": _candidate_to_sdp(candidate),
                "sdpMid": candidate.sdpMid or "0",
                "sdpMLineIndex": candidate.sdpMLineIndex or 0,
            },
        }
        if answer_received[0]:
            asyncio.create_task(ws.send(json.dumps(payload)))
        else:
            pending.append(payload)

    offer = await pc.createOffer()
    await pc.setLocalDescription(offer)
    await ws.send(
        json.dumps({"type": "offer", "sdp": offer.sdp, "role": role, "channel": channel})
    )

    answer: dict[str, Any] | None = None
    deadline = time.monotonic() + sdp_timeout
    while time.monotonic() < deadline:
        try:
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
        except asyncio.TimeoutError:
            continue
        kind = message.get("type")
        if kind == "answer":
            answer = message
            break
        if kind == "error":
            raise RuntimeError(f"signaling error: {message}")
        if kind == "ice":
            await pc.addIceCandidate(_to_rtc_candidate(message["candidate"]))
    if answer is None:
        raise RuntimeError("no answer from server")

    await pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type="answer"))
    answer_received[0] = True
    for payload in pending:
        await ws.send(json.dumps(payload))
    pending.clear()

    async def reader() -> None:
        try:
            while True:
                message = json.loads(await ws.recv())
                if message.get("type") == "ice":
                    await pc.addIceCandidate(_to_rtc_candidate(message["candidate"]))
        except Exception:
            return

    reader_task = asyncio.create_task(reader())
    return {"ws": ws, "reader": reader_task}


def _candidate_to_sdp(candidate: Any) -> str:
    parts = [
        "candidate:"
        f"{candidate.foundation} {candidate.component} {candidate.protocol} "
        f"{candidate.priority} {candidate.ip} {candidate.port} typ {candidate.type}"
    ]
    if candidate.relatedAddress:
        parts.append(f"raddr {candidate.relatedAddress}")
    if candidate.relatedPort:
        parts.append(f"rport {candidate.relatedPort}")
    parts.append("generation 0")
    return " ".join(parts)


async def wait_for_state(pc: Any, wanted: set[str], timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pc.connectionState in wanted:
            return str(pc.connectionState)
        await asyncio.sleep(0.05)
    return str(pc.connectionState)


# ---------------------------------------------------------------------------
# measurement
# ---------------------------------------------------------------------------
async def run_loopback(ws_base: str, duration: float) -> dict[str, Any]:
    from aiortc import RTCPeerConnection

    channel = f"rtc-{int(time.time() * 1000) % 1000000}"
    rtc_url = f"{ws_base}/ws/rtc"

    publisher_pc = RTCPeerConnection()
    video_track, audio_track = build_tracks()
    publisher_pc.addTrack(video_track)
    publisher_pc.addTrack(audio_track)
    publisher_link = await negotiate("publisher", channel, rtc_url, publisher_pc)
    publisher_state = await wait_for_state(publisher_pc, {"connected", "failed", "closed"})

    subscriber_pc = RTCPeerConnection()
    subscriber_pc.addTransceiver("video", direction="recvonly")
    subscriber_pc.addTransceiver("audio", direction="recvonly")

    stats: dict[str, Any] = {
        "channel": channel,
        "publisher_state": publisher_state,
        "video_frames": 0,
        "audio_frames": 0,
        "video_size": None,
        "audio_peak": 0.0,
        "first_video_ms": None,
    }
    started_at: list[float] = []
    readers: list[asyncio.Task[None]] = []

    @subscriber_pc.on("track")
    def on_track(track: Any) -> None:
        async def consume() -> None:
            while True:
                try:
                    frame = await track.recv()
                except Exception:
                    return
                if track.kind == "video":
                    if stats["video_frames"] == 0:
                        started_at.append(time.perf_counter())
                        stats["video_size"] = [frame.width, frame.height]
                    stats["video_frames"] += 1
                else:
                    stats["audio_frames"] += 1
                    pcm = np.asarray(frame.to_ndarray())
                    if pcm.size:
                        stats["audio_peak"] = max(stats["audio_peak"], float(np.abs(pcm).max()))

        readers.append(asyncio.create_task(consume()))

    subscriber_link = await negotiate("subscriber", channel, rtc_url, subscriber_pc)
    stats["subscriber_state"] = await wait_for_state(
        subscriber_pc, {"connected", "failed", "closed"}
    )

    window_start = time.perf_counter()
    await asyncio.sleep(duration)
    elapsed = max(1e-6, time.perf_counter() - window_start)
    stats["measured_fps"] = round(stats["video_frames"] / elapsed, 2)
    stats["window_s"] = round(elapsed, 3)
    stats["audio_peak"] = round(float(stats["audio_peak"]), 1)
    if started_at:
        stats["first_video_ms"] = round((started_at[0] - window_start) * 1000.0, 1)

    for task in readers:
        task.cancel()
    await asyncio.gather(*readers, return_exceptions=True)
    for link in (publisher_link, subscriber_link):
        link["reader"].cancel()
        try:
            await link["ws"].close()
        except Exception:
            pass
    await publisher_pc.close()
    await subscriber_pc.close()
    return stats


# ---------------------------------------------------------------------------
# server lifecycle
# ---------------------------------------------------------------------------
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_health(base_url: str, timeout_s: float = 25.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=1.0) as response:
                if response.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


def spawn_server(port: int) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env.update(
        {
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "ENGINE_TYPE": "mock",
            "LOG_LEVEL": "warning",
            "DATA_DIR": tempfile.mkdtemp(prefix="a2f-rtc-"),
            "PYTHONPATH": str(ROOT),
        }
    )
    return subprocess.Popen(
        [sys.executable, "-m", "src.main"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def stop_server(process: subprocess.Popen[bytes]) -> str:
    output = ""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()
    if process.stdout is not None:
        try:
            output = process.stdout.read().decode("utf-8", "replace")
        finally:
            process.stdout.close()
    return output


def http_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5.0) as response:
        return json.loads(response.read())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=None, help="existing ws://host:port")
    parser.add_argument("--duration", type=float, default=4.0, help="measure window (s)")
    parser.add_argument("--server-log", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    process: subprocess.Popen[bytes] | None = None
    try:
        if args.url:
            ws_base = args.url.rstrip("/")
            if ws_base.endswith("/ws/rtc"):
                ws_base = ws_base[: -len("/ws/rtc")]
            base_url = ws_base.replace("ws://", "http://").replace("wss://", "https://")
            server_label = "reused"
        else:
            port = free_port()
            process = spawn_server(port)
            base_url = f"http://127.0.0.1:{port}"
            ws_base = f"ws://127.0.0.1:{port}"
            if not wait_health(base_url):
                print("server failed to start")
                print(stop_server(process))
                return 1
            server_label = f"spawned pid={process.pid}"

        result = asyncio.run(run_loopback(ws_base, args.duration))
        channels = http_json(f"{base_url}/api/channels")
        peers = http_json(f"{base_url}/api/rtc")
        metrics = http_json(f"{base_url}/metrics")

        print("=== a2f-stream phase 3 WebRTC loopback ===")
        print(f"server           : {server_label}  {base_url}")
        print(f"channel          : {result['channel']}")
        print(f"publisher state  : {result['publisher_state']}")
        print(f"subscriber state : {result['subscriber_state']}")
        print(f"video frames     : {result['video_frames']}  ({result['measured_fps']} fps)")
        print(f"video size       : {result['video_size']}")
        print(f"audio frames     : {result['audio_frames']}  (peak {result['audio_peak']})")
        print(f"first video      : {result['first_video_ms']} ms")
        print(f"channel snapshot : {json.dumps(channels['channels'], default=str)[:320]}")
        print(f"peers (post)     : {len(peers['peers'])}")
        print(
            "relay counters   : "
            + json.dumps(
                {
                    key: metrics["counters"].get(key)
                    for key in (
                        "rtc_connections_total",
                        "rtc_offers_total",
                        "relay_video_frames_total",
                        "relay_audio_frames_total",
                    )
                }
            )
        )
        checks = {
            "publisher_connected": result["publisher_state"] == "connected",
            "subscriber_connected": result["subscriber_state"] == "connected",
            "video_received": result["video_frames"] > 0,
            "video_size_within_budget": bool(result["video_size"])
            and result["video_size"][0] <= 640
            and result["video_size"][1] <= 480,
            "audio_received": result["audio_frames"] > 0,
            "audio_not_silent": result["audio_peak"] > 100.0,
            "fps_in_range": 20.0 <= result["measured_fps"] <= 34.0,
            "channel_published": bool(channels["channels"]),
        }
        print("-" * 60)
        for name, ok in checks.items():
            print(f"[{'PASS' if ok else 'FAIL'}] {name}")
        failed = [name for name, ok in checks.items() if not ok]
        print(f"RESULT: {'PASS' if not failed else 'FAIL'}")
        if args.server_log and process is not None:
            print("--- server output ---")
            print(stop_server(process))
            process = None
        return 0 if not failed else 1
    finally:
        if process is not None:
            stop_server(process)


if __name__ == "__main__":
    raise SystemExit(main())
