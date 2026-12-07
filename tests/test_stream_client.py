#!/usr/bin/env python
"""Phase 2 acceptance client: pushes real-time PCM and measures the stream.

Usage (self-contained, spawns its own server)::

    python tests/test_stream_client.py

Against an already running server::

    python tests/test_stream_client.py --url ws://127.0.0.1:6006/ws/audio

Reports TTFT, steady-state FPS, reset latency/sequence reset, PTS correctness and
the ``/health`` + ``/metrics`` payloads, then exits non-zero unless every
threshold from SPEC phase 2 is met (58-62 FPS, reset <= 100 ms).
"""

from __future__ import annotations

import argparse
import asyncio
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

import numpy as np

try:  # websockets >= 13 exposes the asyncio client at the top level
    import websockets
except ImportError:  # pragma: no cover - dependency guard
    print("websockets is required: pip install -r requirements-base.txt")
    raise

ROOT = Path(__file__).resolve().parents[1]
FPS_TARGET = 60.0
FPS_RANGE = (58.0, 62.0)
TTFT_BUDGET_MS = 200.0
# ENGINE_TYPE=real also pays for the one-off TensorRT plan load + kernel warmup
# inside `start` (the mock budget is a pure event-loop scheduling check).
TTFT_BUDGET_REAL_MS = 8000.0
RESET_BUDGET_MS = 100.0
SAMPLE_RATE = 16000
CHUNK_MS = 20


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


def spawn_server(port: int, engine_type: str = "mock") -> subprocess.Popen[bytes]:
    data_dir = Path(tempfile.mkdtemp(prefix="a2f-bench-"))
    env = os.environ.copy()
    overrides = {
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "ENGINE_TYPE": engine_type,
        "ENGINE_FPS": "60",
        "MOCK_INFER_LATENCY_MS": "2",
        "MOCK_TAIL_PADDING_MS": "300",
        "LOG_LEVEL": "warning",
        "PYTHONPATH": str(ROOT),
    }
    if engine_type == "mock":
        # Isolate the mock run from the operator's DATA_DIR (keeps caches clean).
        overrides["DATA_DIR"] = str(data_dir)
    else:
        # Real engine: keep .env DATA_DIR / .engine cache / model path intact.
        overrides.setdefault("REAL_ENGINE_WARMUP_FRAMES", "0")
    env.update(overrides)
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
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            process.kill()
    if process.stdout is not None:
        try:
            output = process.stdout.read().decode("utf-8", "replace")
        finally:
            process.stdout.close()
    return output


# ---------------------------------------------------------------------------
# media producer
# ---------------------------------------------------------------------------
async def push_audio(ws: Any, stop: asyncio.Event) -> int:
    """Push 20 ms speech-like chunks in real time; returns chunks sent.

    A voiced carrier (180 Hz + two formants) gated by a syllable envelope gives
    Audio2Face-3D real speech cues (a pure sine is treated as silence by the
    diffusion model), while staying deterministic for regression runs.
    """
    chunk_samples = SAMPLE_RATE * CHUNK_MS // 1000
    sample_cursor = 0
    deadline = time.perf_counter()
    sent = 0
    while not stop.is_set():
        indices = np.arange(chunk_samples) + sample_cursor
        t = indices / SAMPLE_RATE
        phase = t % 0.5
        envelope = np.where(phase < 0.4, 1.0, 0.0)
        carrier = (
            0.55 * np.sin(2 * np.pi * 180.0 * t)
            + 0.28 * np.sin(2 * np.pi * 620.0 * t)
            + 0.17 * np.sin(2 * np.pi * 1450.0 * t)
        )
        chunk = (carrier * envelope * 0.55 * 32767.0).astype("<i2")
        try:
            await ws.send(chunk.tobytes())
        except Exception:
            return sent
        sent += 1
        sample_cursor += chunk_samples
        deadline += CHUNK_MS / 1000.0
        delay = deadline - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        elif delay < -0.5:  # event loop stalled: resynchronise instead of bursting
            deadline = time.perf_counter()
    return sent


# ---------------------------------------------------------------------------
# measurement
# ---------------------------------------------------------------------------
async def measure(url: str, args: argparse.Namespace) -> dict[str, Any]:
    result: dict[str, Any] = {"checks": {}, "errors": []}
    async with websockets.connect(url, max_size=8 * 1024 * 1024) as ws:
        session_id = f"bench-{int(time.time() * 1000) % 1000000}"
        start_sent = time.perf_counter()
        await ws.send(
            json.dumps(
                {
                    "type": "start",
                    "session_id": session_id,
                    "sample_rate": SAMPLE_RATE,
                    "channels": 1,
                    "render_mode": "none",
                }
            )
        )
        started_raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
        started = json.loads(started_raw)
        if started.get("type") != "started":
            result["errors"].append(f"expected started frame, got {started!r}")
            return result
        result["started"] = started
        result["start_latency_ms"] = (time.perf_counter() - start_sent) * 1000.0
        result["start_sent"] = start_sent

        stop = asyncio.Event()
        producer = asyncio.create_task(push_audio(ws, stop))

        frames: list[dict[str, Any]] = []
        reset_acks: list[dict[str, Any]] = []
        end_message: dict[str, Any] | None = None
        reset_sent_at: float | None = None
        end_sent = False
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                except asyncio.TimeoutError:
                    result["errors"].append("no frame received for 15 s")
                    break
                now = time.perf_counter()
                message = json.loads(raw)
                kind = message.get("type")
                if kind == "blendshape":
                    frames.append(
                        {
                            "t": now,
                            "seq": message["seq"],
                            "epoch": message["epoch"],
                            "pts_ms": message["pts_ms"],
                            "is_final": message["is_final"],
                            "jaw": message["weights"]["jawOpen"],
                        }
                    )
                    elapsed = now - start_sent
                    if reset_sent_at is None and elapsed >= args.reset_after:
                        reset_sent_at = now
                        await ws.send(json.dumps({"type": "reset"}))
                    elif not end_sent and elapsed >= args.duration:
                        end_sent = True
                        stop.set()
                        await ws.send(json.dumps({"type": "end"}))
                elif kind == "reset_ack":
                    reset_acks.append(
                        {"t": now, "epoch": message["epoch"], "sent_at": reset_sent_at}
                    )
                elif kind == "end":
                    end_message = message
                    break
                elif kind == "error":
                    result["errors"].append(f"server error: {message}")
                    break
        finally:
            stop.set()
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

        result["chunks_sent"] = producer.result() if producer.done() and not producer.cancelled() else None
        result["frames"] = frames
        result["reset_acks"] = reset_acks
        result["end_message"] = end_message
        result["session_id"] = session_id
    return result


def evaluate(result: dict[str, Any], engine_type: str = "mock") -> dict[str, Any]:
    checks: dict[str, bool] = {}
    errors: list[str] = result["errors"]
    started = result.get("started") or {}
    frames: list[dict[str, Any]] = result.get("frames") or []
    reset_acks: list[dict[str, Any]] = result.get("reset_acks") or []
    end_message = result.get("end_message")

    checks["started_frame"] = (
        started.get("type") == "started"
        and started.get("fps") == 60
        and started.get("arkit_count") == 52
        and started.get("engine_type") == engine_type
    )
    if not frames:
        checks["frames_received"] = False
        return {"checks": checks, "errors": errors + ["no blendshape frames received"]}
    checks["frames_received"] = True

    ttft_ms = (frames[0]["t"] - result["start_sent"]) * 1000.0
    result["ttft_ms"] = ttft_ms
    result["ttft_budget_ms"] = (
        TTFT_BUDGET_REAL_MS if engine_type == "real" else TTFT_BUDGET_MS
    )
    checks["ttft_within_budget"] = ttft_ms <= result["ttft_budget_ms"]

    reset_ok = True
    reset_latency_ms: float | None = None
    if not reset_acks:
        reset_ok = False
        reset_latency_ms = None
    else:
        ack = reset_acks[0]
        if ack["sent_at"] is None:
            reset_ok = False
        else:
            reset_latency_ms = (ack["t"] - ack["sent_at"]) * 1000.0
        epoch = ack["epoch"]
        following = [frame for frame in frames if frame["t"] > ack["t"]]
        first = following[0] if following else None
        reset_ok = (
            reset_ok
            and first is not None
            and first["seq"] == 0
            and first["epoch"] == epoch
            and all(frame["epoch"] >= epoch for frame in following)
        )
        result["reset_epoch"] = epoch
        result["reset_first_frame"] = first
    result["reset_latency_ms"] = reset_latency_ms
    checks["reset_sequence"] = reset_ok
    checks["reset_within_budget"] = (
        reset_latency_ms is not None and reset_latency_ms <= RESET_BUDGET_MS
    )

    last_epoch = max(frame["epoch"] for frame in frames)
    last_reset_t = reset_acks[0]["t"] if reset_acks else frames[0]["t"]
    steady = [
        frame
        for frame in frames
        if frame["epoch"] == last_epoch and frame["t"] >= last_reset_t + 0.5
    ]
    if len(steady) >= 10:
        span = steady[-1]["t"] - steady[0]["t"]
        fps = (len(steady) - 1) / span if span > 0 else 0.0
        intervals = sorted(
            (steady[index + 1]["t"] - steady[index]["t"]) * 1000.0
            for index in range(len(steady) - 1)
        )
        result["interval_p50_ms"] = intervals[len(intervals) // 2]
        result["interval_p90_ms"] = intervals[int(len(intervals) * 0.9)]
        result["interval_max_ms"] = intervals[-1]
    else:
        fps = 0.0
    result["fps"] = fps
    result["steady_frames"] = len(steady)
    checks["fps_in_range"] = FPS_RANGE[0] <= fps <= FPS_RANGE[1]
    result["max_jaw"] = max((frame["jaw"] for frame in frames), default=0.0)
    if engine_type == "real":
        # Proves the GPU model actually produced speech-driven weights (the
        # mock engine is also checked by its own unit tests).
        checks["blendshapes_move"] = result["max_jaw"] > 0.05

    max_pts_error = max(
        abs(frame["pts_ms"] - frame["seq"] * 1000.0 / FPS_TARGET) for frame in steady
    ) if steady else float("inf")
    result["max_pts_error_ms"] = max_pts_error
    checks["pts_formula"] = max_pts_error < 0.01

    checks["final_frame"] = bool(frames[-1]["is_final"])
    checks["end_message"] = bool(end_message and end_message.get("type") == "end")
    checks["no_server_errors"] = not errors
    result["checks"] = checks
    return result


def http_report(base_url: str) -> dict[str, Any]:
    report: dict[str, Any] = {}
    try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=3.0) as response:
            report["health"] = json.loads(response.read())
    except Exception as exc:  # pragma: no cover - diagnostics only
        report["health"] = f"error: {exc}"
    try:
        with urllib.request.urlopen(f"{base_url}/metrics", timeout=3.0) as response:
            metrics = json.loads(response.read())
        report["metrics"] = {
            "gauges": metrics.get("gauges", {}),
            "counters": {
                key: metrics.get("counters", {}).get(key)
                for key in (
                    "ws_audio_connections_total",
                    "blendshape_frames_total",
                    "audio_bytes_in_total",
                    "reset_commands_total",
                    "end_commands_total",
                )
            },
            "timings": metrics.get("timings", {}),
        }
    except Exception as exc:  # pragma: no cover - diagnostics only
        report["metrics"] = f"error: {exc}"
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=None, help="existing ws://.../ws/audio")
    parser.add_argument(
        "--engine",
        choices=("mock", "real"),
        default="mock",
        help="ENGINE_TYPE for the spawned server (real = NVIDIA Audio2Face-3D)",
    )
    parser.add_argument("--duration", type=float, default=6.0, help="stream seconds")
    parser.add_argument("--reset-after", type=float, default=2.0, help="reset at N s")
    parser.add_argument("--keep-server", action="store_true")
    parser.add_argument("--server-log", action="store_true", help="print server output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    process: subprocess.Popen[bytes] | None = None
    try:
        if args.url:
            base_url = args.url.replace("ws://", "http://").replace("wss://", "https://")
            base_url = base_url.split("/ws/")[0]
            ws_url = args.url
            server_label = "reused"
        else:
            port = free_port()
            process = spawn_server(port, args.engine)
            base_url = f"http://127.0.0.1:{port}"
            ws_url = f"ws://127.0.0.1:{port}/ws/audio"
            if not wait_health(base_url):
                output = stop_server(process)
                print("server failed to become healthy")
                print(output)
                return 1
            server_label = f"spawned pid={process.pid} engine={args.engine}"

        result = asyncio.run(measure(ws_url, args))
        result = evaluate(result, args.engine)
        report = http_report(base_url)

        print("=== a2f-stream phase 2 stream client ===")
        print(f"server              : {server_label}  {base_url}")
        print(f"session             : {result.get('session_id')}")
        started = result.get("started") or {}
        print(
            "started             : fps={fps} arkit={arkit_count} engine={engine_type} "
            "channel={channel}".format(**started)
        )
        chunks = result.get("chunks_sent")
        audio_seconds = (chunks or 0) * CHUNK_MS / 1000.0
        print(f"audio pushed        : {audio_seconds:.2f} s ({chunks} chunks of {CHUNK_MS} ms)")
        print(f"frames received     : {len(result.get('frames') or [])}")
        print(f"TTFT                : {result.get('ttft_ms', float('nan')):.2f} ms "
              f"(budget {result.get('ttft_budget_ms', TTFT_BUDGET_MS):.0f} ms)")
        print(
            "steady FPS          : {fps:.2f}  (frames={n}, window>=0.5 s after reset)".format(
                fps=result.get("fps", 0.0), n=result.get("steady_frames", 0)
            )
        )
        print(
            "frame interval      : p50={:.2f} ms  p90={:.2f} ms  max={:.2f} ms".format(
                result.get("interval_p50_ms", float("nan")),
                result.get("interval_p90_ms", float("nan")),
                result.get("interval_max_ms", float("nan")),
            )
        )
        reset_latency = result.get("reset_latency_ms")
        print(
            "reset latency       : {}".format(
                "n/a" if reset_latency is None else f"{reset_latency:.2f} ms"
            )
        )
        first = result.get("reset_first_frame")
        if first is not None:
            print(
                "reset first frame   : seq={seq} epoch={epoch} pts_ms={pts_ms}".format(**first)
            )
        print(f"max PTS error       : {result.get('max_pts_error_ms', float('nan')):.6f} ms")
        print(f"max jawOpen         : {result.get('max_jaw', 0.0):.3f}")
        end = result.get("end_message") or {}
        print(f"end message         : frames={end.get('frames')} reason={end.get('reason')}")
        if report.get("health") and isinstance(report["health"], dict):
            health = report["health"]
            print(
                "health              : status={status} engine={engine_type} "
                "sessions_active={sessions_active} data_dir_writable={data_dir_writable}".format(
                    **health
                )
            )
        if report.get("metrics") and isinstance(report["metrics"], dict):
            print(f"metrics gauges      : {json.dumps(report['metrics']['gauges'], sort_keys=True)}")
            print(f"metrics counters    : {json.dumps(report['metrics']['counters'], sort_keys=True)}")
            print(f"metrics timings     : {json.dumps(report['metrics']['timings'], sort_keys=True)}")

        failed = [name for name, ok in result["checks"].items() if not ok]
        for error in result["errors"]:
            print(f"error               : {error}")
        print("-" * 60)
        for name, ok in result["checks"].items():
            print(f"[{'PASS' if ok else 'FAIL'}] {name}")
        print(f"RESULT: {'PASS' if not failed else 'FAIL'}")

        if args.server_log and process is not None:
            print("--- server output ---")
            print(stop_server(process))
            process = None
        return 0 if not failed else 1
    finally:
        if process is not None and not args.keep_server:
            stop_server(process)


if __name__ == "__main__":
    raise SystemExit(main())
