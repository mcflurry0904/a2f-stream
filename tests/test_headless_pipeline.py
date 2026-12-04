#!/usr/bin/env python
"""Phase 4 acceptance: headless pipeline (pipeline 2) end to end.

No browser page is opened by hand: this script only

1. spawns the service with ``RENDER_BACKEND=browser`` (Playwright + Headless
   Chromium rendering the real ``.glb``),
2. pushes 16 kHz PCM into ``/ws/audio`` with ``render_mode="headless"``,
3. subscribes the way ``/tv`` does and measures the received A/V stream,
4. barge-ins (``reset``) and finally kills the client without ``end`` to prove
   that no renderer/Chromium process survives.

Usage::

    python tests/test_headless_pipeline.py                    # spawn a server
    python tests/test_headless_pipeline.py --backend mock     # no Chromium
    python tests/test_headless_pipeline.py --url ws://127.0.0.1:6006
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import numpy as np
import websockets

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.process_utils import (  # noqa: E402 - path set above
    count_marker_processes,
    free_port,
    process_tree_rss_mb,
    spawn_server as _spawn_server,
    stop_server as _stop_server,
    wait_for_marker_exit,
    wait_health,
)
from tests.test_rtc_loopback import http_json, negotiate, wait_for_state  # noqa: E402

AUDIO_RATE = 16000
CHUNK_SAMPLES = 320  # 20 ms
FRAME_MS = 20


# ---------------------------------------------------------------------------
# synthetic speech-like audio
# ---------------------------------------------------------------------------
def _chunk(index: int) -> bytes:
    """Amplitude-modulated tone: plenty of jaw movement for the mock engine."""
    t = (np.arange(CHUNK_SAMPLES) + index * CHUNK_SAMPLES) / AUDIO_RATE
    envelope = 0.35 + 0.35 * np.sin(2 * np.pi * 3.1 * t)
    carrier = np.sin(2 * np.pi * 190.0 * t)
    return (carrier * envelope * 24000.0).astype("<i2").tobytes()


async def feed_audio(ws: Any, seconds: float, start_index: int = 0) -> int:
    """Push real-time paced PCM chunks; returns the next chunk index."""
    index = start_index
    deadline = time.perf_counter()
    total = int(seconds * 1000 / FRAME_MS)
    for _ in range(total):
        await ws.send(_chunk(index))
        index += 1
        deadline += FRAME_MS / 1000.0
        delay = deadline - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
    return index


# ---------------------------------------------------------------------------
# subscriber (mirrors what /tv does with WebRTC)
# ---------------------------------------------------------------------------
async def start_subscriber(ws_base: str, channel: str) -> dict[str, Any]:
    from aiortc import RTCPeerConnection

    pc = RTCPeerConnection()
    pc.addTransceiver("video", direction="recvonly")
    pc.addTransceiver("audio", direction="recvonly")

    stats: dict[str, Any] = {
        "video_frames": 0,
        "audio_frames": 0,
        "audio_peak": 0.0,
        "video_size": None,
        "video_pts": [],
        "video_times": [],
        "frame_std": 0.0,
        "background_fraction": 0.0,
    }
    readers: list[asyncio.Task[None]] = []

    @pc.on("track")
    def on_track(track: Any) -> None:
        async def consume() -> None:
            while True:
                try:
                    frame = await track.recv()
                except Exception:
                    return
                if track.kind == "video":
                    if stats["video_frames"] == 0:
                        stats["video_size"] = [frame.width, frame.height]
                    stats["video_frames"] += 1
                    stats["video_times"].append(time.perf_counter())
                    if frame.pts is not None:
                        stats["video_pts"].append(int(frame.pts))
                    array = frame.to_ndarray(format="rgb24")
                    stats["frame_std"] = round(float(np.asarray(array).std()), 2)
                    pixels = np.asarray(array).reshape(-1, 3)
                    background = np.all(np.abs(pixels.astype(np.int16) - 243) <= 12, axis=1)
                    stats["background_fraction"] = round(
                        1.0 - float(background.mean()), 4
                    )
                else:
                    stats["audio_frames"] += 1
                    pcm = np.asarray(frame.to_ndarray())
                    if pcm.size:
                        stats["audio_peak"] = max(
                            stats["audio_peak"], float(np.abs(pcm).max())
                        )

        readers.append(asyncio.create_task(consume()))

    link = await negotiate("subscriber", channel, f"{ws_base}/ws/rtc", pc)
    stats["state"] = await wait_for_state(
        pc, {"connected", "failed", "closed"}, timeout=20.0
    )
    stats["readers"] = readers
    stats["pc"] = pc
    stats["link"] = link
    return stats


async def stop_subscriber(stats: dict[str, Any]) -> None:
    readers = stats.pop("readers", [])
    for task in readers:
        task.cancel()
    await asyncio.gather(*readers, return_exceptions=True)
    link = stats.pop("link", None)
    if link is not None:
        link["reader"].cancel()
        try:
            await link["ws"].close()
        except Exception:
            pass
    pc = stats.pop("pc", None)
    if pc is not None:
        await pc.close()


# ---------------------------------------------------------------------------
# one headless session
# ---------------------------------------------------------------------------
async def run_session(
    ws_base: str, base_url: str, mode: str, duration: float
) -> dict[str, Any]:
    """``mode`` is ``end`` (graceful) or ``kill`` (abrupt client death)."""
    channel = f"hl-{mode}-{uuid.uuid4().hex[:8]}"
    session_id = f"hl-{mode}-{uuid.uuid4().hex[:6]}"
    subscriber = await start_subscriber(ws_base, channel)

    ws = await websockets.connect(f"{ws_base}/ws/audio", max_size=8 * 1024 * 1024)
    t_start = time.perf_counter()
    await ws.send(
        json.dumps(
            {
                "type": "start",
                "session_id": session_id,
                "render_mode": "headless",
                "model_id": "arkit_demo.glb",
                "publish_channel": channel,
            }
        )
    )
    result: dict[str, Any] = {"channel": channel, "session_id": session_id}

    started = json.loads(await asyncio.wait_for(ws.recv(), timeout=90.0))
    result["started"] = started
    result["startup_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
    if started.get("type") != "started":
        result["error"] = started
        await ws.close()
        await stop_subscriber(subscriber)
        return result

    received: list[dict[str, Any]] = []

    async def drain() -> None:
        try:
            while True:
                message = json.loads(await ws.recv())
                received.append(message)
        except Exception:
            return

    drain_task = asyncio.create_task(drain())
    next_index = await feed_audio(ws, duration)
    # Snapshot the renderer while the session is alive.
    result["renderer"] = {}
    result["headless_stats"] = {}
    try:
        snapshot = await asyncio.to_thread(http_json, f"{base_url}/api/sessions")
        for item in snapshot.get("sessions", []):
            if item.get("session_id") == session_id:
                headless = item.get("headless") or {}
                result["headless_stats"] = headless
                result["renderer"] = headless.get("renderer") or {}
    except Exception:  # pragma: no cover - diagnostics only
        pass

    # ---- barge-in --------------------------------------------------------
    await ws.send(json.dumps({"type": "reset"}))
    reset_ack: dict[str, Any] | None = None
    deadline = time.perf_counter() + 10.0
    while time.perf_counter() < deadline:
        for message in received:
            if message.get("type") == "reset_ack":
                reset_ack = message
        if reset_ack is not None:
            break
        await asyncio.sleep(0.02)
    result["reset_ack"] = reset_ack
    before_reset_frames = subscriber["video_frames"]
    next_index = await feed_audio(ws, 1.0, next_index)
    result["frames_after_reset"] = subscriber["video_frames"] - before_reset_frames

    if mode == "end":
        await ws.send(json.dumps({"type": "end"}))
        deadline = time.perf_counter() + 15.0
        while time.perf_counter() < deadline:
            if any(m.get("type") == "end" for m in received):
                break
            await asyncio.sleep(0.02)
        result["end_message"] = any(m.get("type") == "end" for m in received)
        try:
            await ws.close()
        except Exception:
            pass
    else:
        # Simulate a hard client kill: abort the TCP connection, no `end`/`bye`.
        transport = ws.transport
        if transport is not None:
            transport.abort()
        else:  # pragma: no cover - very old websockets
            await ws.close()

    drain_task.cancel()
    await asyncio.gather(drain_task, return_exceptions=True)

    result["video_frames"] = subscriber["video_frames"]
    result["video_size"] = subscriber["video_size"]
    result["frame_std"] = subscriber["frame_std"]
    result["background_fraction"] = subscriber["background_fraction"]
    result["audio_frames"] = subscriber["audio_frames"]
    result["audio_peak"] = round(float(subscriber["audio_peak"]), 1)
    result["subscriber_state"] = subscriber["state"]
    result["video_pts"] = subscriber["video_pts"]
    times = subscriber["video_times"]
    result["window_s"] = round(times[-1] - times[0], 3) if len(times) > 1 else 0.0
    result["fps"] = (
        round((len(times) - 1) / (times[-1] - times[0]), 2) if len(times) > 1 else 0.0
    )
    result["blendshape_frames"] = sum(
        1 for m in received if m.get("type") == "blendshape"
    )
    result["max_epoch"] = max(
        (m.get("epoch", 0) for m in received if m.get("type") == "blendshape"),
        default=0,
    )
    await stop_subscriber(subscriber)
    return result


# ---------------------------------------------------------------------------
# process helpers
# ---------------------------------------------------------------------------
def spawn_server(port: int, backend: str, marker: str) -> subprocess.Popen[bytes]:
    return _spawn_server(
        port,
        {
            "ENGINE_TYPE": "mock",
            "LOG_LEVEL": "info",
            "DATA_DIR": tempfile.mkdtemp(prefix="a2f-headless-"),
            "RENDER_BACKEND": backend,
            "RENDER_FPS": "30",
            "RENDER_WIDTH": "640",
            "RENDER_HEIGHT": "480",
            "RENDER_PROCESS_MARKER": marker,
        },
    )


def stop_server(process: subprocess.Popen[bytes]) -> str:
    return _stop_server(process)


def wait_for_cleanup(base_url: str, timeout_s: float = 45.0) -> tuple[dict[str, Any], float]:
    """Poll until every session and renderer is gone; returns (metrics, waited)."""
    started = time.monotonic()
    metrics: dict[str, Any] = {}
    while time.monotonic() - started < timeout_s:
        try:
            metrics = http_json(f"{base_url}/metrics")
        except Exception:  # pragma: no cover - server shutting down
            break
        gauges = metrics.get("gauges", {})
        sessions = metrics.get("sessions", [])
        if (
            not sessions
            and float(gauges.get("headless_renderers_active", 0.0)) == 0.0
            and float(gauges.get("headless_pipelines_active", 0.0)) == 0.0
        ):
            break
        time.sleep(0.2)
    return metrics, round(time.monotonic() - started, 2)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=None, help="existing ws://host:port")
    parser.add_argument("--backend", default="browser", choices=["browser", "mock"])
    parser.add_argument("--duration", type=float, default=3.0, help="audio seconds")
    parser.add_argument("--server-log", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    process: subprocess.Popen[bytes] | None = None
    marker = f"a2f-e2e-{uuid.uuid4().hex[:10]}"
    try:
        if args.url:
            ws_base = args.url.rstrip("/")
            base_url = ws_base.replace("ws://", "http://").replace("wss://", "https://")
            label = "reused"
            backend = "unknown"
        else:
            port = free_port()
            process = spawn_server(port, args.backend, marker)
            base_url = f"http://127.0.0.1:{port}"
            ws_base = f"ws://127.0.0.1:{port}"
            if not wait_health(base_url):
                print("server failed to start")
                print(stop_server(process))
                return 1
            label = f"spawned pid={process.pid}"
            backend = args.backend

        info = http_json(f"{base_url}/api/info")
        backend = str(info["render"]["backend"])
        rss_before = process_tree_rss_mb(process.pid) if process is not None else None

        graceful = asyncio.run(run_session(ws_base, base_url, "end", args.duration))
        metrics_running = http_json(f"{base_url}/metrics")
        channels = http_json(f"{base_url}/api/channels")
        renderer_info = graceful.get("renderer") or {}
        headless_stats = graceful.get("headless_stats") or {}

        # Hard kill scenario: the client vanishes without `end`.
        killed = asyncio.run(run_session(ws_base, base_url, "kill", 1.5))
        _ = killed
        metrics_after, cleanup_s = wait_for_cleanup(base_url)
        zombie_count = (
            wait_for_marker_exit(marker, timeout_s=20.0)
            if args.backend == "browser"
            else count_marker_processes(marker)
        )
        rss_after = process_tree_rss_mb(process.pid) if process is not None else None

        print("=== a2f-stream phase 4 headless pipeline ===")
        print(f"server            : {label}  {base_url}")
        print(f"render backend    : {backend}")
        print(f"channel           : {graceful['channel']}")
        print(f"startup           : {graceful['startup_ms']} ms (renderer warmup included)")
        started = graceful.get("started", {})
        print(
            "started           : "
            f"render_mode={started.get('render_mode')} "
            f"arkit={len(started.get('morph_targets_found') or [])}/"
            f"{started.get('arkit_count')}"
        )
        print(
            "subscriber        : "
            f"{graceful['subscriber_state']}  video={graceful['video_frames']} frames "
            f"@ {graceful['video_size']}  audio={graceful['audio_frames']} frames"
        )
        window_s = graceful.get("window_s") or 1.0
        print(f"video fps         : {graceful['fps']:.2f} (window {window_s}s)")
        print(
            "frame content     : "
            f"std={graceful['frame_std']} non-background={graceful['background_fraction'] * 100:.1f}%"
        )
        print(f"audio peak        : {graceful['audio_peak']}")
        print(
            "reset             : "
            f"epoch={graceful['reset_ack'].get('epoch') if graceful.get('reset_ack') else None} "
            f"frames_after={graceful['frames_after_reset']}"
        )
        pts = graceful["video_pts"]
        print(
            "video pts         : "
            f"n={len(pts)} monotonic={all(b >= a for a, b in zip(pts, pts[1:]))} "
            f"first={pts[0] if pts else None} last={pts[-1] if pts else None}"
        )
        print(
            "blendshape        : "
            f"{graceful['blendshape_frames']} frames, max_epoch={graceful['max_epoch']}"
        )
        print(
            "channel snapshot  : "
            + json.dumps(
                [
                    {
                        "channel": item.get("channel"),
                        "kind": item.get("kind"),
                        "published_video": (item.get("video") or {}).get("published"),
                        "subscribers": item.get("subscribers"),
                    }
                    for item in channels.get("channels", [])
                ],
                default=str,
            )[:300]
        )
        print(
            "headless stats    : "
            + json.dumps(
                {
                    "rendered": headless_stats.get("rendered_frames"),
                    "idle_skips": headless_stats.get("idle_skips"),
                    "stale": headless_stats.get("stale_frames"),
                    "render_errors": headless_stats.get("render_errors"),
                    "audio_frames": headless_stats.get("audio_frames"),
                    "weight_updates": headless_stats.get("weight_updates"),
                },
                default=str,
            )
        )
        print(
            "renderer stats    : "
            + json.dumps(
                {
                    "backend": renderer_info.get("backend"),
                    "captures": renderer_info.get("captures"),
                    "errors": renderer_info.get("errors"),
                    "arkit_found": len((renderer_info.get("model") or {}).get("found") or []),
                    "load_ms": (renderer_info.get("model") or {}).get("loadMs"),
                },
                default=str,
            )
        )
        print(
            "metrics (run)     : "
            + json.dumps(
                {
                    key: metrics_running["counters"].get(key)
                    for key in (
                        "headless_video_frames_total",
                        "headless_audio_frames_total",
                        "headless_resets_total",
                        "ws_audio_connections_total",
                    )
                }
            )
        )
        print(
            "kill scenario     : "
            f"sessions={len(metrics_after.get('sessions', []))} "
            f"renderers_active={metrics_after.get('gauges', {}).get('headless_renderers_active')} "
            f"cleanup={cleanup_s}s"
        )
        print(f"zombie processes  : {zombie_count} (marker {marker})")
        print(f"server tree rss   : before={rss_before} MB after={rss_after} MB")

        pts_monotonic = all(b >= a for a, b in zip(pts, pts[1:]))
        fps = float(graceful["fps"])
        checks = {
            "started_headless": started.get("render_mode") == "headless",
            "model_has_52_arkit": len(started.get("morph_targets_found") or []) == 52,
            "subscriber_connected": graceful["subscriber_state"] == "connected",
            "video_received": graceful["video_frames"] > 0,
            "video_is_render": graceful["frame_std"] > 3.0
            and graceful["background_fraction"] > 0.01,
            "video_fps_reasonable": 20.0 <= fps <= 34.0,
            "audio_received": graceful["audio_frames"] > 0,
            "audio_not_silent": graceful["audio_peak"] > 100.0,
            "blendshape_stream": graceful["blendshape_frames"] > 0,
            "reset_acked": bool(graceful.get("reset_ack")),
            "frames_after_reset": graceful["frames_after_reset"] > 0,
            "video_pts_monotonic": pts_monotonic,
            "renderer_is_browser": backend == "mock"
            or renderer_info.get("backend") == "browser",
            "no_zombie_renderer": zombie_count == 0,
            "no_residual_session": not metrics_after.get("sessions")
            and float(
                metrics_after.get("gauges", {}).get("headless_renderers_active", 0.0)
            )
            == 0.0,
            # Server-side RSS cannot return to the exact baseline (CPython does not
            # release every arena), so assert bounded growth instead of equality.
            "memory_bounded": rss_after is None
            or rss_before is None
            or rss_after - rss_before <= 200.0,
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
