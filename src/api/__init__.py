"""API layer (phase 3+).

Planned modules and routes (contracts only in phase 1):

``src/api/app.py``
    ``create_app(settings) -> FastAPI``; mounts static dirs, wires lifespan.

``src/api/audio_ws.py``
    ``WS /ws/audio`` -- ``start`` / ``reset`` / ``end`` control plus binary PCM.

``src/api/rtc_ws.py``
    ``WS /ws/rtc?role=publisher|subscriber&channel=...`` -- offer/answer/ICE.

``src/api/ops.py``
    ``GET /health``, ``GET /metrics``, ``GET /metrics/prometheus``,
    ``GET /api/arkit``, ``GET /api/info``, ``GET /api/models[/inspect]``,
    ``GET /api/sessions``, ``GET /api/channels``, ``GET /api/rtc``.

Static hosting: ``/workbench``, ``/tv``, ``/shared``, ``/assets``.
"""
