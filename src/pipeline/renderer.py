"""Pipeline 2 renderers: real 3D (headless Chromium) and a lightweight mock.

``BaseRenderer`` (``src/pipeline/base.py``) is the only contract the pipeline
depends on, so the acceptance path and the CI path are interchangeable:

* :class:`HeadlessBrowserRenderer` -- Playwright + Headless Chromium loads
  ``web/headless/`` which imports ``/shared/avatar.js``, the exact Three.js
  kernel ``/workbench`` uses. Real ``.glb`` geometry, real morph targets, and
  pixels that match the workbench preview.
* :class:`MockRenderer` -- Pillow schematic face for unit tests / CI where no
  Chromium is available. It never claims to parse glTF.

Threading model (``docs/ARCHITECTURE.md`` §6.1): Playwright owns its own event
loop inside a dedicated daemon thread, so browser I/O and PNG decoding never
touch the application event loop. Every public coroutine hops to that loop with
``run_coroutine_threadsafe``.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import threading
import uuid
from collections.abc import Mapping
from typing import Any, Final

from PIL import Image, ImageDraw

from configs.settings import Settings
from src.core.clock import now_s
from src.core.executor import MediaExecutor
from src.core.metrics import MetricsRegistry
from src.pipeline.base import BaseRenderer, RenderFrame

logger = logging.getLogger("a2f.pipeline.renderer")

HEADLESS_PAGE_PATH: Final = "/headless/"
_CAPTURE_TIMEOUT_GRACE_S: Final = 5.0
_SHUTDOWN_TIMEOUT_S: Final = 15.0
_THREAD_JOIN_TIMEOUT_S: Final = 5.0

# Combined "apply weights + render + encode" round trip: one CDP call per frame.
_CAPTURE_JS: Final = """
(payload) => {
  const api = window.__a2f;
  if (!api) throw new Error('headless page is not ready');
  api.applyWeights(payload.weights);
  return api.capture(payload.dt);
}
"""


class RendererError(RuntimeError):
    """A renderer could not produce a frame."""


class RendererUnavailable(RendererError):
    """The configured backend is not usable in this environment."""


def headless_page_url(base_url: str, settings: Settings) -> str:
    """Absolute URL of the headless render page for ``base_url``."""
    root = base_url.rstrip("/")
    return (
        f"{root}{HEADLESS_PAGE_PATH}"
        f"?width={settings.render_width}&height={settings.render_height}"
    )


# ---------------------------------------------------------------------------
# Mock renderer (tests / CI only)
# ---------------------------------------------------------------------------
_BACKGROUND = (243, 244, 246)
_FACE = (222, 226, 230)
_OUTLINE = (156, 163, 175)
_INK = (17, 24, 39)
_LABEL = (107, 114, 128)


def _weight(weights: Mapping[str, float], name: str) -> float:
    value = weights.get(name, 0.0)
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return 0.0


class MockRenderer(BaseRenderer):
    """Schematic 2D face driven by the same ARKit weights.

    Deliberately not a glTF renderer: it exists so ``pytest`` and CI can exercise
    the whole headless pipeline without Chromium. The acceptance path is
    :class:`HeadlessBrowserRenderer`.
    """

    backend_name = "mock"

    def __init__(
        self,
        settings: Settings,
        *,
        executor: MediaExecutor | None = None,
        model_url: str | None = None,
    ) -> None:
        super().__init__(settings)
        self._executor = executor
        self.model_url = model_url
        self.frames_rendered = 0
        self.render_errors = 0
        self.last_render_ms = 0.0

    @property
    def width(self) -> int:
        return self.settings.render_width

    @property
    def height(self) -> int:
        return self.settings.render_height

    @property
    def fps(self) -> int:
        return self.settings.render_fps

    async def render(
        self, weights: Mapping[str, float], pts_ms: float, epoch: int
    ) -> RenderFrame:
        started = now_s()
        payload = dict(weights)
        if self._executor is not None:
            frame = await self._executor.run(self._render_sync, payload, pts_ms, epoch)
        else:
            frame = await asyncio.to_thread(self._render_sync, payload, pts_ms, epoch)
        self.frames_rendered += 1
        self.last_render_ms = (now_s() - started) * 1000.0
        return frame

    def _render_sync(
        self, weights: Mapping[str, float], pts_ms: float, epoch: int
    ) -> RenderFrame:
        width, height = self.width, self.height
        image = Image.new("RGB", (width, height), _BACKGROUND)
        draw = ImageDraw.Draw(image)

        cx = width / 2.0
        cy = height * 0.46
        rx = width * 0.17
        ry = height * 0.26
        draw.ellipse(
            (cx - rx, cy - ry, cx + rx, cy + ry), fill=_FACE, outline=_OUTLINE, width=1
        )

        blink = max(
            _weight(weights, "eyeBlinkLeft"), _weight(weights, "eyeBlinkRight")
        )
        eye_y = cy - ry * 0.3
        eye_rx = max(2.0, width * 0.032)
        eye_ry = max(1.0, height * 0.02 * (1.0 - blink))
        for sign in (-1.0, 1.0):
            eye_x = cx + sign * rx * 0.42
            draw.ellipse(
                (eye_x - eye_rx, eye_y - eye_ry, eye_x + eye_rx, eye_y + eye_ry),
                fill=_INK,
            )

        jaw = _weight(weights, "jawOpen")
        smile = (_weight(weights, "mouthSmileLeft") + _weight(weights, "mouthSmileRight")) / 2.0
        mouth_y = cy + ry * 0.46 - smile * height * 0.02
        mouth_w = max(6.0, width * 0.05 + smile * width * 0.03)
        mouth_h = max(2.0, height * 0.012 + jaw * height * 0.075)
        draw.ellipse(
            (cx - mouth_w, mouth_y - mouth_h, cx + mouth_w, mouth_y + mouth_h),
            fill=_INK,
        )

        draw.text((10, height - 20), "MOCK RENDERER", fill=_LABEL)
        return RenderFrame(
            width=width,
            height=height,
            rgb=image.tobytes(),
            pts_ms=pts_ms,
            epoch=epoch,
        )

    async def aclose(self) -> None:
        return None

    def stats(self) -> dict[str, Any]:
        return {
            "backend": self.backend_name,
            "frames_rendered": self.frames_rendered,
            "render_errors": self.render_errors,
            "last_render_ms": round(self.last_render_ms, 3),
        }


# ---------------------------------------------------------------------------
# Headless Chromium renderer (acceptance path)
# ---------------------------------------------------------------------------
class HeadlessBrowserRenderer(BaseRenderer):
    """Playwright + Headless Chromium driving ``web/headless/``.

    ``playwright`` is imported lazily so ``import src.pipeline`` (and therefore
    ``pytest``) keeps working on machines without the browser installed.
    """

    backend_name = "browser"

    def __init__(
        self,
        settings: Settings,
        *,
        page_url: str,
        model_url: str | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        super().__init__(settings)
        if not page_url:
            raise RendererError("HeadlessBrowserRenderer requires page_url")
        self.page_url = page_url
        self.model_url = model_url
        self.metrics = metrics
        configured = settings.render_process_marker.strip()
        self.marker = configured or f"a2f-{uuid.uuid4().hex[:12]}"

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_ready = threading.Event()
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._start_lock = asyncio.Lock()
        self._started = False
        self._closed = False
        self._gauge_counted = False
        self._captures = 0
        self._errors = 0
        self._last_capture_ms = 0.0
        self._model_info: dict[str, Any] = {}

    # -- BaseRenderer -------------------------------------------------------
    @property
    def width(self) -> int:
        return self.settings.render_width

    @property
    def height(self) -> int:
        return self.settings.render_height

    @property
    def fps(self) -> int:
        return self.settings.render_fps

    async def warmup(self) -> None:
        """Start the browser and bind the model before the first frame."""
        await self._ensure_started()

    async def render(
        self, weights: Mapping[str, float], pts_ms: float, epoch: int
    ) -> RenderFrame:
        await self._ensure_started()
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RendererError("renderer thread is not running")
        future = asyncio.run_coroutine_threadsafe(
            self._capture(weights, pts_ms, epoch), loop
        )
        timeout = self.settings.render_capture_timeout_ms / 1000.0
        return await asyncio.wait_for(
            asyncio.wrap_future(future), timeout=timeout + _CAPTURE_TIMEOUT_GRACE_S
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        if loop is None or not loop.is_running():
            await self._join_thread(timeout=0.2)
            return
        future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
        try:
            await asyncio.wait_for(
                asyncio.wrap_future(future), timeout=_SHUTDOWN_TIMEOUT_S
            )
        except Exception as exc:  # pragma: no cover - browser already gone
            logger.warning("headless renderer shutdown failed: %s", exc)
        finally:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:  # pragma: no cover - loop already stopped
                pass
            await self._join_thread(timeout=_THREAD_JOIN_TIMEOUT_S)

    def stats(self) -> dict[str, Any]:
        return {
            "backend": self.backend_name,
            "marker": self.marker,
            "page_url": self.page_url,
            "started": self._started,
            "closed": self._closed,
            "captures": self._captures,
            "errors": self._errors,
            "last_capture_ms": round(self._last_capture_ms, 3),
            "model": dict(self._model_info),
        }

    # -- lifecycle ----------------------------------------------------------
    def _browser_args(self) -> list[str]:
        return [
            f"--a2f-renderer={self.marker}",
            "--hide-scrollbars",
            "--mute-audio",
            "--disable-dev-shm-usage",
            # Never throttle: the render loop is driven from Python, but the page
            # still runs timers/compositor work.
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-features=CalculateNativeWinOcclusion",
            "--force-color-profile=srgb",
            # Software WebGL fallback when the host has no usable GPU.
            "--enable-unsafe-swiftshader",
        ]

    async def _ensure_started(self) -> None:
        if self._started and not self._closed:
            return
        async with self._start_lock:
            if self._started and not self._closed:
                return
            if self._closed:
                raise RendererError("renderer is closed")
            self._thread = threading.Thread(
                target=self._run_loop,
                name=f"a2f-render-{self.marker}",
                daemon=True,
            )
            self._thread.start()
            ready = await asyncio.to_thread(self._loop_ready.wait, 10.0)
            loop = self._loop
            if not ready or loop is None:  # pragma: no cover - thread start failure
                raise RendererError("renderer thread did not start")
            future = asyncio.run_coroutine_threadsafe(self._boot(), loop)
            timeout = self.settings.render_warmup_timeout_ms / 1000.0
            try:
                await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
            except Exception as exc:
                await self._abort_start(exc)
                raise RendererError(f"headless renderer failed to start: {exc}") from exc
            self._started = True
            if self.metrics is not None:
                self.metrics.add_gauge("headless_renderers_active", 1.0)
                self._gauge_counted = True

    async def _abort_start(self, cause: object) -> None:
        """Tear everything down so a failed start cannot leak a browser."""
        self._closed = True
        loop = self._loop
        if loop is not None and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            try:
                await asyncio.wait_for(asyncio.wrap_future(future), timeout=5.0)
            except Exception:  # pragma: no cover - best effort
                logger.debug("abort cleanup failed: %s", cause)
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:  # pragma: no cover
                pass
        await self._join_thread(timeout=2.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # pragma: no cover - shutdown noise
                pass
            loop.close()

    async def _join_thread(self, timeout: float) -> None:
        thread = self._thread
        if thread is None:
            return
        await asyncio.to_thread(thread.join, timeout)
        if not thread.is_alive():
            self._thread = None

    async def _boot(self) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RendererUnavailable(
                "playwright is not installed: pip install playwright && "
                "python -m playwright install chromium"
            ) from exc

        self._playwright = await async_playwright().start()
        launch: dict[str, Any] = {"headless": True, "args": self._browser_args()}
        channel = self.settings.render_browser_channel.strip()
        if channel:
            launch["channel"] = channel
        try:
            self._browser = await self._playwright.chromium.launch(**launch)
        except Exception:
            if "channel" not in launch:
                # No channel fallback available: surface the real launch error.
                raise
            # Full Chromium build missing -> retry with the bundled headless shell.
            launch.pop("channel")
            self._browser = await self._playwright.chromium.launch(**launch)

        self._context = await self._browser.new_context(
            viewport={"width": self.width, "height": self.height},
            device_scale_factor=1,
            reduced_motion="reduce",
        )
        self._page = await self._context.new_page()
        timeout = float(self.settings.render_nav_timeout_ms)
        await self._page.goto(self.page_url, wait_until="load", timeout=timeout)
        await self._page.wait_for_function(
            "() => Boolean(window.__a2f && window.__a2f.ready)", timeout=timeout
        )
        if self.model_url:
            info = await self._page.evaluate(
                "(url) => window.__a2f.loadModel(url)", self.model_url
            )
            if isinstance(info, dict):
                self._model_info = {str(key): value for key, value in info.items()}
            logger.info(
                "headless model bound: %s arkit=%s/%s",
                self.model_url,
                len(self._model_info.get("found", []) or []),
                len(self._model_info.get("missing", []) or [])
                + len(self._model_info.get("found", []) or []),
            )

    async def _capture(
        self, weights: Mapping[str, float], pts_ms: float, epoch: int
    ) -> RenderFrame:
        page = self._page
        if page is None:
            raise RendererError("headless page is not available")
        started = now_s()
        payload = {"weights": {k: float(v) for k, v in weights.items()}, "dt": 1.0 / self.fps}
        try:
            data_url = await asyncio.wait_for(
                page.evaluate(_CAPTURE_JS, payload),
                timeout=self.settings.render_capture_timeout_ms / 1000.0,
            )
        except Exception as exc:
            self._errors += 1
            raise RendererError(f"headless capture failed: {exc}") from exc
        rgb = _decode_png_data_url(str(data_url), self.width, self.height)
        self._captures += 1
        self._last_capture_ms = (now_s() - started) * 1000.0
        return RenderFrame(
            width=self.width,
            height=self.height,
            rgb=rgb,
            pts_ms=pts_ms,
            epoch=epoch,
        )

    async def _shutdown(self) -> None:
        page, context, browser, playwright = (
            self._page,
            self._context,
            self._browser,
            self._playwright,
        )
        self._page = self._context = self._browser = self._playwright = None
        for closeable in (page, context, browser):
            if closeable is None:
                continue
            try:
                await closeable.close()
            except Exception as exc:  # pragma: no cover - browser already gone
                logger.debug("renderer child close failed: %s", exc)
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception as exc:  # pragma: no cover
                logger.debug("playwright stop failed: %s", exc)
        if self._gauge_counted and self.metrics is not None:
            self._gauge_counted = False
            self.metrics.add_gauge("headless_renderers_active", -1.0)


def _decode_png_data_url(data_url: str, width: int, height: int) -> bytes:
    """Decode a ``data:image/png;base64,...`` URL into packed RGB24 bytes."""
    marker = "base64,"
    index = data_url.find(marker)
    if not data_url.startswith("data:image/png") or index < 0:
        raise RendererError("headless page did not return a PNG data URL")
    try:
        raw = base64.b64decode(data_url[index + len(marker) :], validate=False)
        with Image.open(io.BytesIO(raw)) as image:
            rgb = image.convert("RGB")
            if rgb.size != (width, height):
                raise RendererError(
                    f"captured {rgb.size[0]}x{rgb.size[1]}, expected {width}x{height}"
                )
            return rgb.tobytes()
    except RendererError:
        raise
    except Exception as exc:
        raise RendererError(f"cannot decode captured frame: {exc}") from exc


# ---------------------------------------------------------------------------
# factory
# ---------------------------------------------------------------------------
def create_renderer(
    settings: Settings,
    *,
    page_url: str = "",
    model_url: str | None = None,
    executor: MediaExecutor | None = None,
    metrics: MetricsRegistry | None = None,
) -> BaseRenderer:
    """Build the renderer selected by ``RENDER_BACKEND``."""
    backend = settings.render_backend
    if backend == "mock":
        return MockRenderer(settings, executor=executor, model_url=model_url)
    if backend == "browser":
        if not page_url:
            raise RendererError("RENDER_BACKEND=browser requires a page URL")
        return HeadlessBrowserRenderer(
            settings, page_url=page_url, model_url=model_url, metrics=metrics
        )
    raise RendererUnavailable(
        f"RENDER_BACKEND={backend!r} is reserved for phase 5 (AutoDL EGL/OSMesa); "
        "use 'mock' or 'browser' locally"
    )


async def warmup_renderer(renderer: BaseRenderer) -> None:
    """Prepare backends that need a browser/page before the first frame."""
    warmup = getattr(renderer, "warmup", None)
    if callable(warmup):
        await warmup()
