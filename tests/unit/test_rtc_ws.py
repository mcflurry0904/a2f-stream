"""Protocol tests for ``/ws/rtc`` (role/channel validation, signaling errors)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def _recv_until(ws, kind: str, limit: int = 20) -> dict:
    for _ in range(limit):
        message = ws.receive_json()
        if message.get("type") == kind:
            return message
    raise AssertionError(f"no {kind} frame received")


def test_rejects_unknown_role(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=producer&channel=c1") as ws:
        error = ws.receive_json()
        assert error["type"] == "error"
        assert error["code"] == "bad_request"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


@pytest.mark.parametrize("channel", ["", "bad channel!", "x" * 65])
def test_rejects_invalid_channel(client: TestClient, channel: str) -> None:
    with client.websocket_connect(f"/ws/rtc?role=subscriber&channel={channel}") as ws:
        error = ws.receive_json()
        assert error["type"] == "error"
        assert error["code"] == "bad_request"


def test_sends_welcome_for_valid_connection(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=subscriber&channel=tv-1") as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["role"] == "subscriber"
        assert welcome["channel"] == "tv-1"
        assert welcome["protocol_version"] == 1
        ws.send_json({"type": "bye"})


def test_hello_mismatch_is_reported(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=subscriber&channel=tv-2") as ws:
        ws.receive_json()
        ws.send_json({"type": "hello", "role": "publisher", "channel": "tv-2"})
        error = ws.receive_json()
        assert error["code"] == "channel_mismatch"
        ws.send_json({"type": "bye"})


def test_offer_role_mismatch_is_reported(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=subscriber&channel=tv-3") as ws:
        ws.receive_json()
        ws.send_json({"type": "offer", "sdp": "v=0", "role": "publisher", "channel": "tv-3"})
        error = ws.receive_json()
        assert error["code"] == "role_mismatch"
        ws.send_json({"type": "bye"})


def test_malformed_signaling_message_is_rejected(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=subscriber&channel=tv-4") as ws:
        ws.receive_json()
        ws.send_text("not-json")
        error = ws.receive_json()
        assert error["code"] == "bad_signaling"
        ws.send_json({"type": "bye"})


def test_empty_offer_sdp_is_rejected_by_schema(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=subscriber&channel=tv-5") as ws:
        ws.receive_json()
        ws.send_json({"type": "offer", "sdp": "", "role": "subscriber"})
        error = ws.receive_json()
        assert error["type"] == "error"
        assert error["code"] == "bad_signaling"
        ws.send_json({"type": "bye"})


def test_bye_closes_the_socket_and_releases_the_peer(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=subscriber&channel=tv-6") as ws:
        ws.receive_json()
        ws.send_json({"type": "bye"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    metrics = client.get("/metrics").json()
    assert metrics["gauges"]["rtc_peers_active"] == 0


def test_rtc_snapshot_endpoint_lists_peers(client: TestClient) -> None:
    with client.websocket_connect("/ws/rtc?role=publisher&channel=tv-7") as ws:
        ws.receive_json()
        peers = client.get("/api/rtc").json()["peers"]
        assert any(peer["channel"] == "tv-7" for peer in peers)
        entry = next(peer for peer in peers if peer["channel"] == "tv-7")
        assert entry["role"] == "publisher"
        assert entry["state"] in {"new", "connecting", "connected"}
        ws.send_json({"type": "bye"})
    assert client.get("/api/rtc").json()["peers"] == []


def test_channel_endpoint_reflects_created_channels(client: TestClient) -> None:
    with client.websocket_connect("/ws/audio") as ws:
        ws.send_json({"type": "start", "session_id": "chan-1", "publish_channel": "chan-1"})
        assert ws.receive_json()["type"] == "started"
        channels = client.get("/api/channels").json()["channels"]
        assert any(channel["channel"] == "chan-1" for channel in channels)
        assert client.get("/api/channels").json()["queue_limits"]["video"] >= 1
        ws.send_json({"type": "end"})


def test_static_frontends_are_served(client: TestClient) -> None:
    workbench = client.get("/workbench/")
    assert workbench.status_code == 200
    assert "实验台" in workbench.text
    assert "/shared/avatar.js" in workbench.text or "app.js" in workbench.text

    tv = client.get("/tv/")
    assert tv.status_code == 200
    assert "电视机" in tv.text

    shared = client.get("/shared/arkit.js")
    assert shared.status_code == 200
    assert "ARKIT_52" in shared.text

    root = client.get("/", follow_redirects=False)
    assert root.status_code in (302, 307)
    assert root.headers["location"] == "/workbench/"


def test_demo_model_is_listed_and_inspectable(client: TestClient) -> None:
    models = client.get("/api/models").json()["models"]
    demo = next((m for m in models if str(m["model_id"]).endswith("arkit_demo.glb")), None)
    assert demo is not None, f"demo asset missing: {models}"
    inspect = client.get(
        "/api/models/inspect", params={"model_id": str(demo["model_id"])}
    ).json()
    assert inspect["valid"] is True
    assert len(inspect["arkit_found"]) == 52
    assert inspect["arkit_missing"] == []
