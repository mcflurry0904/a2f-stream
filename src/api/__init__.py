"""API package.

Implemented in phase 2:

* ``src/api/app.py``  -- ``create_app(settings)`` with lifespan and wiring
* ``src/api/audio_ws.py`` -- ``WS /ws/audio`` (start/reset/end + binary PCM)
* ``src/api/ops.py`` -- ``GET /health``, ``/metrics``, ``/metrics/prometheus``,
  ``/api/arkit``, ``/api/info``, ``/api/models[/inspect]``, ``/api/sessions``

Planned for phase 3: ``src/api/rtc_ws.py`` (``WS /ws/rtc`` publisher/subscriber
signaling) plus static hosting for ``/workbench``, ``/tv`` and ``/assets``.
"""
