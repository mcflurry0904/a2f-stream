"""Operational endpoint tests: /health, /metrics and introspection routes."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.unit.helpers import write_glb


def test_health_reports_runtime_state(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["app"] == "a2f-stream"
    assert payload["phase"] == 4
    assert payload["engine_type"] == "mock"
    assert payload["engine_fps"] == 60
    assert payload["sample_rate"] == 16000
    assert payload["channels"] == 1
    assert payload["data_dir_writable"] is True
    assert payload["sessions_active"] == 0
    assert payload["max_sessions"] >= 1
    assert payload["uptime_s"] >= 0.0
    assert payload["server_time_ms"] > 0


def test_metrics_returns_counters_gauges_and_timings(client: TestClient) -> None:
    response = client.get("/metrics")
    assert response.status_code == 200
    payload = response.json()
    for key in ("timestamp", "uptime_s", "counters", "gauges", "timings", "runtime", "sessions"):
        assert key in payload
    assert payload["gauges"]["sessions_active"] == 0
    assert payload["gauges"]["ws_audio_active"] == 0
    assert payload["runtime"]["engine_type"] == "mock"
    assert payload["runtime"]["pid"] > 0
    assert payload["sessions"] == []


def test_prometheus_endpoint(client: TestClient) -> None:
    response = client.get("/metrics/prometheus")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "a2f_sessions_active" in body
    assert body.endswith("\n")


def test_arkit_catalog(client: TestClient) -> None:
    payload = client.get("/api/arkit").json()
    assert payload["count"] == 52
    assert len(payload["names"]) == 52
    assert "jawOpen" in payload["names"]


def test_info_endpoint_exposes_client_defaults(client: TestClient) -> None:
    payload = client.get("/api/info").json()
    assert payload["phase"] == 4
    assert payload["engine_fps"] == 60
    assert payload["arkit_count"] == 52
    assert payload["chunk_ms"] == 20
    assert payload["render_backend"] == "mock"
    assert payload["relay"]["max_width"] == 640
    assert payload["relay"]["max_fps"] == 30
    assert payload["ice_servers"] == []


def test_model_listing_and_inspection(client: TestClient, settings) -> None:
    write_glb(settings.data_dir / "models" / "demo.glb")
    listing = client.get("/api/models").json()
    ids = {entry["model_id"] for entry in listing["models"]}
    assert "demo.glb" in ids
    assert any(str(root) for root in listing["roots"])

    inspect = client.get("/api/models/inspect", params={"model_id": "demo.glb"})
    assert inspect.status_code == 200
    payload = inspect.json()
    assert payload["valid"] is True
    assert payload["target_count"] == 52
    assert payload["arkit_missing"] == []
    assert payload["model_id"] == "demo.glb"

    missing = client.get("/api/models/inspect", params={"model_id": "nope.glb"})
    assert missing.status_code == 404

    traversal = client.get("/api/models/inspect", params={"model_id": "../secret.glb"})
    assert traversal.status_code >= 400


def test_sessions_endpoint_is_empty_without_clients(client: TestClient) -> None:
    assert client.get("/api/sessions").json() == {"sessions": []}


def test_channels_endpoint_starts_empty(client: TestClient) -> None:
    payload = client.get("/api/channels").json()
    assert payload["channels"] == []
    assert payload["queue_limits"]["video"] >= 1


def test_rtc_endpoint_starts_empty(client: TestClient) -> None:
    assert client.get("/api/rtc").json() == {"peers": []}


def test_root_redirects_to_workbench(client: TestClient) -> None:
    response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert response.headers["location"] == "/workbench/"
