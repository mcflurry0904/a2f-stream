"""WebSocket protocol tests for ``/ws/audio`` (mock engine closed loop)."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from configs.arkit import ARKIT_BLENDSHAPE_NAMES, ARKIT_BLENDSHAPE_SET
from src.schemas.protocol import BlendshapeFrame
from tests.unit.helpers import tone_pcm


def _start(ws, session_id: str = "ws-1", **extra: object) -> dict[str, object]:
    ws.send_json({"type": "start", "session_id": session_id, **extra})
    started = ws.receive_json()
    assert started["type"] == "started", started
    return started


def _next_frame(ws, limit: int = 200) -> dict[str, object]:
    for _ in range(limit):
        message = ws.receive_json()
        if message["type"] == "blendshape":
            return message
    raise AssertionError("no blendshape frame received")


def test_started_frame_describes_session(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        started = _start(ws, "meta-1")
        assert started["session_id"] == "meta-1"
        assert started["channel"] == "meta-1"
        assert started["fps"] == 60
        assert started["sample_rate"] == 16000
        assert started["channels"] == 1
        assert started["render_mode"] == "none"
        assert started["engine_type"] == "mock"
        assert started["arkit_count"] == 52
        assert started["protocol_version"] == 1
        assert started["morph_targets_found"] == []
        assert started["morph_targets_missing"] == []
        ws.send_json({"type": "end"})
        _drain_until_end(ws)


def _drain_until_end(ws, limit: int = 400) -> dict[str, object]:
    for _ in range(limit):
        message = ws.receive_json()
        if message["type"] == "end":
            return message
    raise AssertionError("stream did not end")


def test_blendshape_frames_follow_the_contract(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "frames-1")
        ws.send_bytes(tone_pcm(0.2))
        frames = [_next_frame(ws) for _ in range(6)]
        for index, frame in enumerate(frames):
            assert frame["seq"] == index
            assert frame["pts_ms"] == pytest.approx(index * 1000.0 / 60.0, abs=1e-6)
            assert frame["fps"] == 60
            assert frame["epoch"] == 0
            assert frame["is_final"] is False
            assert frame["encoding"] == "json"
            assert set(frame["weights"]) == ARKIT_BLENDSHAPE_SET
            BlendshapeFrame.model_validate(frame)
        assert max(frame["weights"]["jawOpen"] for frame in frames) > 0.3
        ws.send_json({"type": "end"})
        _drain_until_end(ws)


def test_reset_resets_sequence_and_epoch(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "reset-1")
        ws.send_bytes(tone_pcm(0.2))
        for _ in range(4):
            _next_frame(ws)

        ws.send_json({"type": "reset"})
        ack: dict[str, object] | None = None
        for _ in range(400):
            message = ws.receive_json()
            if message["type"] == "reset_ack":
                ack = message
                break
        assert ack is not None
        assert ack["epoch"] == 1
        assert ack["session_id"] == "reset-1"

        first_after = _next_frame(ws)
        assert first_after["seq"] == 0
        assert first_after["epoch"] == 1
        assert first_after["pts_ms"] == 0.0

        ws.send_json({"type": "end"})
        _drain_until_end(ws)


def test_reset_drops_partial_audio_packet(client: TestClient) -> None:
    """A half-filled chunk must not leak into the new epoch (barge-in hygiene)."""
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "carry-1")
        ws.send_bytes(b"\x01\x02" * 100)  # 200 bytes, below the 640-byte chunk
        ws.send_json({"type": "reset"})
        for _ in range(400):
            message = ws.receive_json()
            if message["type"] == "reset_ack":
                break
        else:  # pragma: no cover - diagnostic
            raise AssertionError("no reset_ack")
        first_after = _next_frame(ws)
        assert first_after["seq"] == 0
        assert first_after["epoch"] == 1
        ws.send_json({"type": "end"})
        _drain_until_end(ws)

    counters = client.get("/metrics").json()["counters"]
    assert counters["ws_audio_reset_carry_dropped_bytes_total"] == 200


def test_end_flushes_final_frame_then_end_message(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "end-1")
        ws.send_bytes(tone_pcm(0.1))
        ws.send_json({"type": "end"})

        final_frame: dict[str, object] | None = None
        end_message: dict[str, object] | None = None
        for _ in range(400):
            message = ws.receive_json()
            if message["type"] == "blendshape":
                final_frame = message
            elif message["type"] == "end":
                end_message = message
                break
        assert final_frame is not None and final_frame["is_final"] is True
        assert end_message is not None
        assert end_message["frames"] >= 1
        assert end_message["reason"] == "client_end"


def test_invalid_start_is_rejected_with_error_frame(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        ws.send_json({"type": "start", "session_id": "bad-1", "sample_rate": 12345})
        error = ws.receive_json()
        assert error["type"] == "error"
        assert error["code"] == "bad_start"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_headless_render_mode_requires_a_model(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        ws.send_json(
            {
                "type": "start",
                "session_id": "headless-1",
                "render_mode": "headless",
            }
        )
        error = ws.receive_json()
        assert error["type"] == "error"
        assert error["code"] == "model_required"


def test_headless_render_mode_starts_a_pipeline(client: TestClient) -> None:
    """RENDER_BACKEND=mock keeps this browser-free: the pipeline really runs."""
    with client.websocket_connect("/ws/audio") as ws:
        ws.send_json(
            {
                "type": "start",
                "session_id": "headless-2",
                "render_mode": "headless",
                "model_id": "arkit_demo.glb",
                "publish_channel": "headless-2-ch",
            }
        )
        started = ws.receive_json()
        assert started["type"] == "started"
        assert started["render_mode"] == "headless"
        assert started["channel"] == "headless-2-ch"
        ws.send_json({"type": "end"})
        while True:
            message = ws.receive_json()
            if message["type"] == "end":
                break


def test_missing_model_is_reported(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        ws.send_json(
            {"type": "start", "session_id": "model-1", "model_id": "missing.glb"}
        )
        error = ws.receive_json()
        assert error["type"] == "error"
        assert error["code"] in {"model_not_found", "model_error"}


def test_duplicate_session_id_is_rejected(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as first:
        _start(first, "duplicate-1")
        with client.websocket_connect("/ws/audio") as second:
            second.send_json({"type": "start", "session_id": "duplicate-1"})
            error = second.receive_json()
            assert error["type"] == "error"
            assert error["code"] == "session_rejected"
        first.send_json({"type": "end"})
        _drain_until_end(first)


def test_unknown_control_and_repeated_start_are_rejected(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "ctl-1")
        ws.send_json({"type": "bogus"})
        error = ws.receive_json()
        while error["type"] == "blendshape":
            error = ws.receive_json()
        assert error["code"] == "bad_message"

    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "ctl-2")
        ws.send_json({"type": "start", "session_id": "ctl-2"})
        error = ws.receive_json()
        while error["type"] == "blendshape":
            error = ws.receive_json()
        assert error["code"] == "already_started"


def test_non_json_control_frame_is_rejected(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "json-1")
        ws.send_text("not-json")
        error = ws.receive_json()
        while error["type"] == "blendshape":
            error = ws.receive_json()
        assert error["code"] == "bad_message"


def test_oversized_binary_frame_is_rejected(settings) -> None:
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from tests.unit.helpers import make_settings

    tiny = make_settings(settings.data_dir, ws_max_message_bytes=1024)
    with TestClient(create_app(tiny)) as limited:
        with limited.websocket_connect("/ws/audio") as ws:
            _start(ws, "big-1")
            ws.send_bytes(b"\x00\x00" * 4096)
            error = ws.receive_json()
            while error["type"] == "blendshape":
                error = ws.receive_json()
            assert error["code"] == "frame_too_large"


def test_model_inspection_is_reported_in_started_frame(settings) -> None:
    from fastapi.testclient import TestClient

    from configs.arkit import ARKIT_BLENDSHAPE_NAMES
    from src.api.app import create_app
    from tests.unit.helpers import write_glb

    write_glb(settings.data_dir / "models" / "demo.glb")
    with TestClient(create_app(settings)) as client_with_model:
        with client_with_model.websocket_connect("/ws/audio") as ws:
            started = _start(ws, "model-ok-1", model_id="demo.glb")
            assert len(started["morph_targets_found"]) == 52
            assert started["morph_targets_missing"] == []
            assert started["model_path"].endswith("demo.glb")
            assert set(started["morph_targets_found"]) == set(ARKIT_BLENDSHAPE_NAMES)
            ws.send_json({"type": "end"})
            _drain_until_end(ws)


def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
    from src.core.clock import now_s

    deadline = now_s() + timeout
    while now_s() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False

def test_metrics_are_recorded_after_a_stream(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "metrics-1")
        ws.send_bytes(tone_pcm(0.1))
        _next_frame(ws)
        ws.send_json({"type": "reset"})
        ws.send_json({"type": "end"})
        _drain_until_end(ws)

    def _snapshot() -> dict:
        return client.get("/metrics").json()

    assert _wait_for(lambda: _snapshot()["gauges"]["ws_audio_active"] == 0)
    payload = _snapshot()
    counters = payload["counters"]
    assert counters["ws_audio_connections_total"] >= 1
    assert counters["blendshape_frames_total"] >= 1
    assert counters["reset_commands_total"] >= 1
    assert counters["end_commands_total"] >= 1
    assert payload["timings"]["ws_ttff_ms"]["count"] >= 1
    assert payload["timings"]["reset_latency_ms"]["count"] >= 1
    assert payload["gauges"]["sessions_active"] == 0


def test_no_session_leaks_after_disconnect(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        _start(ws, "leak-1")
        ws.send_bytes(tone_pcm(0.05))
        _next_frame(ws)

    def _sessions() -> list:
        return client.get("/api/sessions").json()["sessions"]

    assert _wait_for(lambda: _sessions() == [])
    assert client.get("/metrics").json()["gauges"]["sessions_active"] == 0
