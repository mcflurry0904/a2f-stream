"""NVIDIA Audio2Face-3D engine (AutoDL / GPU hosts).

Design rules from ``AGENT.md``:

* **Never invent a third-party signature.** The NVIDIA Audio2Face-3D runtime is
  reached only through a thin adapter that the operator wires with
  ``REAL_ENGINE_MODULE`` / ``REAL_ENGINE_FACTORY``. Every unknown (module name,
  tensor layout, streaming API, output ordering) is marked
  ``TODO(VERIFY_ON_CLOUD)`` -- the adapter contract is ours, the SDK binding is
  not guessed.
* **Lazy GPU imports.** ``tensorrt`` / CUDA are imported inside
  :func:`_import_tensorrt`, so ``ENGINE_TYPE=mock`` never triggers an
  ``ImportError`` (enforced by ``scripts/check_phase1.py``).
* **Streaming scaffolding is reused.** :class:`StreamingA2FEngine` already owns
  the 16 kHz ring, 60 FPS pacing, tail flush and epoch adoption; this class only
  performs backend loading and one inference call per frame.

TensorRT engine caches are keyed by GPU SM architecture (``sm86``/``sm89``/...):
a plan built for one architecture must never be loaded on another.
"""

from __future__ import annotations

import importlib
import logging
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

import numpy as np

from configs.arkit import empty_weights, match_arkit_target
from configs.settings import Settings
from src.core.executor import MediaExecutor
from src.engine.base import EngineStartRequest, EngineUnavailableError
from src.engine.streaming import ANALYSIS_SAMPLE_RATE, StreamingA2FEngine

logger = logging.getLogger("a2f.engine.real")

_NVIDIA_SMI_QUERY = (
    "nvidia-smi",
    "--query-gpu=compute_cap,name,memory.total",
    "--format=csv,noheader,nounits",
)


# ---------------------------------------------------------------------------
# adapter contract (ours, not the SDK's)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class GpuInfo:
    """What we can learn about the target GPU without the SDK."""

    index: int
    name: str
    sm_arch: str  # "sm89" -- drives the TensorRT cache file name
    compute_capability: str  # "8.9" as reported by nvidia-smi
    total_memory_mb: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "sm_arch": self.sm_arch,
            "compute_capability": self.compute_capability,
            "total_memory_mb": self.total_memory_mb,
        }


@dataclass(frozen=True, slots=True)
class BackendConfig:
    """Everything an Audio2Face adapter needs to build its runtime.

    # TODO(VERIFY_ON_CLOUD): confirm which of these fields the real SDK needs
    # (network weights directory layout, execution-context/stream options,
    #  precision flags) and drop the ones it does not.
    """

    session_id: str
    sample_rate: int
    fps: int
    device: int
    precision: str
    model_path: str | None
    engine_cache_dir: str
    engine_cache_path: str | None
    sm_arch: str | None
    emotion_params: Mapping[str, float] = field(default_factory=dict)


class RealtimeA2FBackend(Protocol):
    """Adapter surface implemented by the cloud-side Audio2Face-3D binding.

    The adapter is the *only* place that touches the NVIDIA runtime. It is
    loaded lazily from ``REAL_ENGINE_MODULE`` and must expose:

    * ``infer(samples, pts_ms) -> mapping`` returning ARKit blendshape weights
      for one 60 FPS frame (names may carry ``ARKit_`` / ``blendShape1.`` prefixes;
      unknown names are ignored, values are clamped to ``[0, 1]``),
    * ``reset()`` for barge-in,
    * ``close()`` for shutdown,
    * ``info`` -- a mapping that SHOULD include ``compute_capability`` (e.g.
      ``"8.9"``) so the engine can name the TensorRT cache correctly.

    # TODO(VERIFY_ON_CLOUD): the exact SDK call sequence behind ``infer``
    # (input tensor layout/dtype, streaming state handle, output blend-shape
    #  ordering and units) is unverified by design -- see REVIEW_NOTES.md §13.
    """

    def infer(self, samples: np.ndarray, pts_ms: float) -> Mapping[str, Any]: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...

    @property
    def info(self) -> Mapping[str, Any]: ...


# ---------------------------------------------------------------------------
# helpers (pure, unit tested)
# ---------------------------------------------------------------------------
def parse_version(text: str) -> tuple[int, ...]:
    """``"10.13.0.35"`` -> ``(10, 13, 0, 35)``; unparsable -> ``()``."""
    parts = re.findall(r"\d+", str(text))
    return tuple(int(part) for part in parts)


def version_at_least(actual: str, minimum: str) -> bool:
    """Compare dotted versions component-wise (missing parts count as 0)."""
    left = parse_version(actual)
    right = parse_version(minimum)
    if not left or not right:
        return False
    width = max(len(left), len(right))
    padded_left = left + (0,) * (width - len(left))
    padded_right = right + (0,) * (width - len(right))
    return padded_left >= padded_right


def sm_arch_from_capability(capability: str) -> str | None:
    """``"8.9"`` -> ``"sm89"``; anything unparsable -> ``None``."""
    match = re.match(r"^\s*(\d+)\.(\d+)\s*$", str(capability))
    if match is None:
        return None
    return f"sm{match.group(1)}{match.group(2)}"


def engine_cache_path(
    cache_dir: Path,
    model_path: Path | None,
    sm_arch: str | None,
    precision: str,
) -> Path | None:
    """SM-specific TensorRT plan path, or ``None`` when the arch is unknown.

    A plan compiled for ``sm86`` must never be loaded on ``sm89``: the file name
    therefore always embeds the architecture, and an unknown architecture
    disables caching instead of producing a mislabelled file.
    """
    if not sm_arch:
        return None
    stem = (model_path.stem if model_path is not None else "a2f") or "a2f"
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem).strip("._-") or "a2f"
    return cache_dir / f"{safe_stem}_{precision}_{sm_arch}.engine"


def parse_nvidia_smi(output: str) -> list[GpuInfo]:
    """Parse ``--query-gpu=compute_cap,name,memory.total`` CSV output."""
    devices: list[GpuInfo] = []
    for index, line in enumerate(output.splitlines()):
        line = line.strip()
        if not line:
            continue
        fields = [field.strip() for field in line.split(",")]
        if len(fields) < 3:
            continue
        capability, name, memory = fields[0], fields[1], fields[2]
        sm_arch = sm_arch_from_capability(capability)
        if sm_arch is None:
            continue
        try:
            memory_mb = int(float(memory))
        except ValueError:
            memory_mb = 0
        devices.append(
            GpuInfo(
                index=index,
                name=name,
                sm_arch=sm_arch,
                compute_capability=capability,
                total_memory_mb=memory_mb,
            )
        )
    return devices


def query_gpu_info(
    device: int = 0,
    runner: Callable[[Sequence[str]], str] | None = None,
) -> GpuInfo | None:
    """Inspect the GPU through ``nvidia-smi`` (no Python GPU dependency)."""
    run = runner or _run_command
    try:
        output = run(_NVIDIA_SMI_QUERY)
    except Exception as exc:  # pragma: no cover - depends on the host
        logger.debug("nvidia-smi unavailable: %s", exc)
        return None
    devices = parse_nvidia_smi(output)
    if not devices:
        return None
    if device >= len(devices):
        return None
    return devices[device]


def _run_command(args: Sequence[str]) -> str:
    completed = subprocess.run(
        list(args), capture_output=True, text=True, timeout=30, check=False
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"{args[0]} failed")
    return completed.stdout


def normalize_backend_weights(raw: Mapping[str, Any]) -> dict[str, float]:
    """Map an adapter's output onto the canonical 52 ARKit names.

    Accepts prefixed names (``ARKit_jawOpen``, ``blendShape1.JawOpen``), ignores
    unknown targets, drops NaN/inf and clamps to ``[0, 1]`` so a misbehaving
    backend can never corrupt the downstream renderer.
    """
    weights = empty_weights()
    for name, value in raw.items():
        canonical = match_arkit_target(str(name))
        if canonical is None:
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(numeric):
            continue
        weights[canonical] = min(1.0, max(0.0, numeric))
    return weights


def _import_tensorrt() -> Any:
    """Lazy TensorRT import (the only place that touches the GPU runtime).

    ``importlib`` keeps the import dynamic: ``tensorrt`` is not installed on
    CPU-only machines and must never be a static (module-level) dependency.
    """
    return importlib.import_module("tensorrt")


# ---------------------------------------------------------------------------
# engine
# ---------------------------------------------------------------------------
class RealA2FEngine(StreamingA2FEngine):
    """Streams 16 kHz PCM through an Audio2Face-3D adapter at 60 FPS."""

    def __init__(self, settings: Settings, executor: MediaExecutor) -> None:
        super().__init__(settings, executor)
        # Real inference reports its own latency; the mock latency knob must not
        # double-count it.
        self._latency_s = 0.0
        self._backend: RealtimeA2FBackend | None = None
        self._gpu: GpuInfo | None = None
        self._weights_path: Path | None = None
        self._cache_path: Path | None = None
        self._tensorrt_version = ""
        self._backend_info: dict[str, Any] = {}
        self._context = np.zeros(0, dtype=np.float32)
        self._context_len = 0
        self._infer_calls = 0
        self._infer_errors = 0
        self._last_error: str | None = None

    # -- lifecycle hooks ----------------------------------------------------
    async def _on_start(self, request: EngineStartRequest) -> None:
        self._context = np.zeros(0, dtype=np.float32)
        self._context_len = max(
            0, int(self.settings.real_engine_context_ms * ANALYSIS_SAMPLE_RATE / 1000.0)
        )
        self._infer_calls = 0
        self._infer_errors = 0
        self._last_error = None
        await self.executor.run(self._load_backend, request)

    async def _on_reset(self) -> None:
        self._context = np.zeros(0, dtype=np.float32)
        backend = self._backend
        if backend is None:
            return
        try:
            await self.executor.run(backend.reset)
        except Exception as exc:  # pragma: no cover - adapter failure
            self._last_error = f"backend reset failed: {exc}"
            logger.warning("A2F backend reset failed: %s", exc)

    async def _on_close(self) -> None:
        backend = self._backend
        self._backend = None
        self._context = np.zeros(0, dtype=np.float32)
        if backend is None:
            return
        try:
            await self.executor.run(backend.close)
        except Exception as exc:  # pragma: no cover - adapter failure
            logger.warning("A2F backend close failed: %s", exc)

    # -- backend loading (blocking, runs in a worker thread) ----------------
    def _load_backend(self, request: EngineStartRequest) -> None:
        tensorrt = self._check_runtime()
        self._tensorrt_version = str(getattr(tensorrt, "__version__", "")) or "unknown"

        cache_dir = self.settings.trt_cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        self._gpu = query_gpu_info(self.settings.real_engine_device)
        sm_arch = self._resolve_sm_arch(self._gpu)
        self._weights_path = self._a2f_weights_path()
        if self._weights_path is None:
            logger.warning(
                "REAL_ENGINE_MODEL_PATH is empty: the adapter must resolve the "
                "Audio2Face-3D network weights itself, and the TensorRT cache name "
                "falls back to 'a2f'."
            )
        self._cache_path = engine_cache_path(
            cache_dir,
            self._weights_path,
            sm_arch,
            self.settings.real_engine_precision,
        )
        if self._cache_path is None:
            logger.warning(
                "GPU SM architecture unknown (nvidia-smi/compute_cap unavailable); "
                "TensorRT caching is disabled. Set REAL_ENGINE_SM_ARCH to enable it."
            )

        backend = self._instantiate_backend(request, sm_arch, self._weights_path)
        self._backend_info = dict(backend.info)
        declared = self._resolve_sm_arch(None, self._backend_info.get("compute_capability"))
        if declared and self._cache_path is None:
            # The adapter knows the architecture even though nvidia-smi did not.
            self._cache_path = engine_cache_path(
                cache_dir,
                self._weights_path,
                declared,
                self.settings.real_engine_precision,
            )
            sm_arch = declared
        self._backend = backend
        logger.info(
            "Audio2Face backend ready: module=%s device=%s precision=%s sm=%s weights=%s cache=%s",
            self.settings.real_engine_module,
            self.settings.real_engine_device,
            self.settings.real_engine_precision,
            sm_arch or "unknown",
            self._weights_path or "<adapter default>",
            self._cache_path.name if self._cache_path else "disabled",
        )
        self._warmup()

    def _a2f_weights_path(self) -> Path | None:
        """Audio2Face-3D network weights directory/file from ``REAL_ENGINE_MODEL_PATH``.

        ``request.model_path`` is the *3D character* ``.glb`` consumed by the
        renderer (and is ``None`` in workbench mode), so it must never be used
        here: the A2F neural network weights and the avatar mesh are two
        different assets.
        """
        raw = self.settings.real_engine_model_path.strip()
        if not raw:
            return None
        return Path(os.path.expanduser(raw))

    def _check_runtime(self) -> Any:
        """Fail fast with an actionable message when the GPU stack is missing."""
        # TODO(VERIFY_ON_CLOUD): confirm the wheel that matches the image's CUDA
        # runtime (tensorrt cu12x) and whether `import tensorrt` also needs the
        # CUDA runtime libraries on LD_LIBRARY_PATH in that image.
        try:
            tensorrt = _import_tensorrt()
        except ImportError as exc:
            raise EngineUnavailableError(
                "TensorRT is not available: ENGINE_TYPE=real requires an NVIDIA GPU "
                "host with tensorrt installed (see requirements-autodl.txt). "
                f"Original error: {exc}"
            ) from exc
        version = str(getattr(tensorrt, "__version__", ""))
        minimum = self.settings.real_engine_min_tensorrt
        if version and not version_at_least(version, minimum):
            raise EngineUnavailableError(
                f"TensorRT {version} is older than the required {minimum}; "
                "upgrade the wheel before enabling ENGINE_TYPE=real"
            )
        return tensorrt

    def _instantiate_backend(
        self,
        request: EngineStartRequest,
        sm_arch: str | None,
        weights_path: Path | None,
    ) -> RealtimeA2FBackend:
        module_name = self.settings.real_engine_module.strip()
        factory_name = self.settings.real_engine_factory.strip()
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            raise EngineUnavailableError(
                "cannot import the Audio2Face-3D adapter module "
                f"{module_name!r}: point REAL_ENGINE_MODULE at the adapter that "
                "wraps the NVIDIA SDK (see REVIEW_NOTES.md §13). "
                f"Original error: {exc}"
            ) from exc
        factory = getattr(module, factory_name, None)
        if not callable(factory):
            raise EngineUnavailableError(
                f"{module_name}.{factory_name} is not callable; "
                "REAL_ENGINE_FACTORY must be a factory returning an adapter"
            )
        config = BackendConfig(
            session_id=request.session_id,
            sample_rate=ANALYSIS_SAMPLE_RATE,
            fps=request.fps,
            device=self.settings.real_engine_device,
            precision=self.settings.real_engine_precision,
            model_path=str(weights_path) if weights_path is not None else None,
            engine_cache_dir=str(self.settings.trt_cache_dir),
            engine_cache_path=str(self._cache_path) if self._cache_path else None,
            sm_arch=sm_arch,
            emotion_params=dict(request.emotion_params),
        )
        # TODO(VERIFY_ON_CLOUD): the adapter must deserialize
        # `config.engine_cache_path` with
        # `trt.Runtime.deserialize_cuda_engine`, and re-build (then persist) the
        # plan when the file is missing or was built by another TensorRT version.
        try:
            backend = factory(config)
        except Exception as exc:
            raise EngineUnavailableError(
                f"Audio2Face adapter {module_name}.{factory_name} failed to start: {exc}"
            ) from exc
        missing = [
            name
            for name in ("infer", "reset", "close")
            if not callable(getattr(backend, name, None))
        ]
        if missing or not hasattr(backend, "info"):
            raise EngineUnavailableError(
                f"{module_name}.{factory_name} did not return a RealtimeA2FBackend: "
                f"missing {', '.join(missing) or 'info'}"
            )
        return cast(RealtimeA2FBackend, backend)

    def _resolve_sm_arch(
        self, gpu: GpuInfo | None, capability: object = None
    ) -> str | None:
        override = self.settings.real_engine_sm_arch.strip()
        if override:
            return override if override.startswith("sm") else f"sm{override}"
        if gpu is not None:
            return gpu.sm_arch
        if isinstance(capability, str):
            return sm_arch_from_capability(capability)
        return None

    def _warmup(self) -> None:
        backend = self._backend
        frames = self.settings.real_engine_warmup_frames
        if backend is None or frames <= 0:
            return
        # TODO(VERIFY_ON_CLOUD): measure how many warmup frames the A2F-3D plan
        # needs for stable latency on the target GPU (TRT lazy kernel selection).
        samples = np.zeros(
            max(1, ANALYSIS_SAMPLE_RATE // max(1, self.fps)), dtype=np.float32
        )
        for index in range(frames):
            try:
                backend.infer(samples, index * 1000.0 / max(1, self.fps))
            except Exception as exc:  # pragma: no cover - adapter failure
                self._last_error = f"warmup failed: {exc}"
                logger.warning("A2F warmup frame %s failed: %s", index, exc)
                return

    # -- inference ----------------------------------------------------------
    def _infer(self, samples: np.ndarray, pts_ms: float) -> Mapping[str, float]:
        backend = self._backend
        if backend is None:
            raise EngineUnavailableError("Audio2Face backend is not loaded")
        prepared = self._prepare_input(samples)
        self._infer_calls += 1
        # TODO(VERIFY_ON_CLOUD): confirm the A2F-3D streaming contract --
        # whether `prepared` must be shaped (1, N) / (N, 1), whether the model
        # expects 16 kHz float32 in [-1, 1] or int16, how the streaming state
        # advances between frames, and whether `pts_ms` participates at all.
        try:
            raw = backend.infer(prepared, pts_ms)
        except Exception as exc:
            self._infer_errors += 1
            self._last_error = f"inference failed: {exc}"
            raise EngineUnavailableError(f"A2F inference failed: {exc}") from exc
        if not isinstance(raw, Mapping):
            self._infer_errors += 1
            self._last_error = "adapter returned a non-mapping payload"
            raise EngineUnavailableError("A2F adapter must return a mapping of weights")
        return normalize_backend_weights(raw)

    def _prepare_input(self, samples: np.ndarray) -> np.ndarray:
        """Clip to [-1, 1], keep float32 C-contiguous, prepend optional context."""
        frame = np.ascontiguousarray(
            np.clip(np.asarray(samples, dtype=np.float32).reshape(-1), -1.0, 1.0),
            dtype=np.float32,
        )
        if self._context_len <= 0:
            return frame
        if self._context.size:
            window = np.concatenate([self._context, frame])
        else:
            window = frame
        # Keep only what the next frame needs: bounded, never grows.
        self._context = window[-self._context_len :].copy()
        return np.ascontiguousarray(window, dtype=np.float32)

    # -- introspection ------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        payload = super().stats()
        backend_info = dict(self._backend_info)
        payload["real"] = {
            "backend_module": self.settings.real_engine_module,
            "backend_factory": self.settings.real_engine_factory,
            "tensorrt": self._tensorrt_version,
            "min_tensorrt": self.settings.real_engine_min_tensorrt,
            "precision": self.settings.real_engine_precision,
            "device": self.settings.real_engine_device,
            "gpu": self._gpu.as_dict() if self._gpu is not None else None,
            "engine_cache": str(self._cache_path) if self._cache_path else None,
            "weights": str(self._weights_path) if self._weights_path else None,
            "context_window": self._context_len,
            "context_samples": int(self._context.size),
            "infer_calls": self._infer_calls,
            "infer_errors": self._infer_errors,
            "last_error": self._last_error,
            "backend": {
                key: value
                for key, value in backend_info.items()
                if isinstance(value, (str, int, float, bool))
            },
        }
        return payload
