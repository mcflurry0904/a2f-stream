"""Thin ``RealtimeA2FBackend`` adapter for nvidia/Audio2Face-3D-v3.0.

``src.engine.real`` owns the 60 FPS pacing, the 16 kHz ring and epoch handling;
this module only implements ``infer`` / ``reset`` / ``close`` / ``info``:

* **streaming window** -- the diffusion network consumes a 1 s window and emits
  60 frames of geometry; the SDK keeps the centre 30 frames (offset 15) and
  advances the window by 8000 samples.  ``infer`` therefore runs the GPU model
  twice per second and serves the pre-computed ARKit frames one by one.
* **neutral emotion** -- ``emotion`` is all zeros (Audio2Emotion is not
  installed); ``emotion_params["identity"]`` selects the actor (default 0).
* **ARKit 52** -- :class:`ArkitShapeSolver` converts the geometry delta into the
  52 canonical morph weights (see ``blendshape.py``).
* **procedural blink** -- the diffusion model predicts no eyelid motion (the SDK
  animator injects blinks), so a small blink overlay is added.

Enable it with::

    ENGINE_TYPE=real
    REAL_ENGINE_MODULE=src.engine.adapters.a2f_trt
    REAL_ENGINE_FACTORY=create_backend
    REAL_ENGINE_MODEL_PATH=/root/autodl-tmp/a2f-stream/models/a2f-3d-v3.0/network.onnx

The first start builds/caches ``network_fp16_sm89.engine`` (see
``scripts/build_a2f_trt.py`` for a standalone build).
"""

from __future__ import annotations

import json
import logging
import math
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from configs.arkit import empty_weights
from src.engine.adapters.blendshape import ArkitShapeSolver
from src.engine.adapters.trt_engine import TrtAudio2FaceEngine

logger = logging.getLogger("a2f.engine.adapters.a2f_trt")

# Window math copied from the SDK (``executor_diffusion_core.cpp`` /
# ``audio_accumulator.cpp``): 1 s window, 60 frames, centre 30 kept, 0.5 s stride.
_SAMPLE_RATE = 16000
_WINDOW_SAMPLES = 16000
_FRAMES_PER_WINDOW = 60
_GOOD_FRAME_OFFSET = 15
_GOOD_FRAMES = 30
_WINDOW_STRIDE = 8000
_PRE_PADDING = 16000
_SKIN_DIM = 72006

#: Never buffer more than this many solved frames (bounded memory).
_MAX_QUEUED_FRAMES = 120
#: Catch-up cap when the producer is faster than real time (e.g. file upload).
_MAX_INFERENCES_PER_CALL = 2
#: Number of pre-generated N(0,1) noise tensors (regenerated in the background).
_NOISE_BUFFERS = 2


def _read_identity_names(weights_dir: Path) -> list[str]:
    path = weights_dir / "network_info.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        names = payload["params"]["identities"]
        if isinstance(names, list) and names:
            return [str(name) for name in names]
    except Exception as exc:  # pragma: no cover - malformed bundle
        logger.warning("cannot read identities from %s: %s", path, exc)
    return ["Claire", "James", "Mark"]


def _compute_capability(sm_arch: str | None) -> str | None:
    if sm_arch and sm_arch.lower().startswith("sm") and len(sm_arch) == 4:
        return f"{sm_arch[2]}.{sm_arch[3]}"
    try:
        output = subprocess.run(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
    except Exception:  # pragma: no cover - host without nvidia-smi
        return None
    line = output.splitlines()[0].strip() if output.splitlines() else ""
    return line or None


class _NoisePool:
    """Two N(0, 1) buffers, regenerating the used one on a worker thread.

    One ``standard_normal`` call for the 64 MB noise tensor takes ~290 ms
    (numpy), which would stall the 60 FPS pacing every inference.  With two
    buffers the main thread always finds a ready tensor while the other is
    refreshed off the critical path.
    """

    def __init__(self, shape: tuple[int, ...]) -> None:
        self._shape = shape
        self._rng = np.random.default_rng()
        self._buffers = [np.empty(shape, dtype=np.float32) for _ in range(_NOISE_BUFFERS)]
        for buffer in self._buffers:
            self._rng.standard_normal(out=buffer, dtype=np.float32)
        self._index = 0
        self._pending: int | None = None
        self._thread: threading.Thread | None = None
        self._closed = False

    def next(self) -> np.ndarray:
        slot = self._index
        self._index = (slot + 1) % len(self._buffers)
        # The previous regeneration targets the buffer returned *two* calls ago,
        # which has already been copied to the device; wait only for that one.
        self._join()
        if self._pending is not None:
            thread = threading.Thread(
                target=self._regenerate, args=(self._pending,), name="a2f-noise", daemon=True
            )
            self._thread = thread
            thread.start()
        self._pending = slot
        return self._buffers[slot]

    def _regenerate(self, slot: int) -> None:
        if not self._closed:
            self._rng.standard_normal(out=self._buffers[slot], dtype=np.float32)

    def _join(self) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join()

    def close(self) -> None:
        self._closed = True
        self._join()
        self._thread = None


class A2FRealtimeBackend:
    """``RealtimeA2FBackend`` implementation backed by TensorRT + NumPy."""

    def __init__(self, config: Any) -> None:
        model_path = getattr(config, "model_path", None)
        if not model_path:
            raise ValueError(
                "REAL_ENGINE_MODEL_PATH must point at the Audio2Face-3D v3.0 "
                "directory or its network.onnx (not the avatar .glb)"
            )
        raw = Path(str(model_path)).expanduser()
        suffix = raw.suffix.lower()
        if suffix in {".engine", ".trt"}:
            weights_dir = raw.parent
            onnx_path = weights_dir / "network.onnx"
            engine_path = raw
        else:
            weights_dir = raw if raw.is_dir() else raw.parent
            onnx_path = raw if suffix == ".onnx" else weights_dir / "network.onnx"
            engine_path = self._engine_path(config, weights_dir)
        precision = str(getattr(config, "precision", "fp16"))
        device = int(getattr(config, "device", 0))
        emotion_params: Mapping[str, float] = getattr(config, "emotion_params", {}) or {}

        identities = _read_identity_names(weights_dir)
        identity_index = int(emotion_params.get("identity", 0))
        identity_index = min(max(identity_index, 0), len(identities) - 1)
        identity = identities[identity_index]
        self._blink_interval_s = float(emotion_params.get("blink_interval_s", 4.0))

        self._lock = threading.RLock()
        self._closed = False
        self._engine = TrtAudio2FaceEngine(onnx_path, engine_path, precision, device)
        self._capability = _compute_capability(
            str(getattr(config, "sm_arch", "") or "") or self._engine_path_sm(engine_path)
        )
        self._solver = ArkitShapeSolver(weights_dir, identity)
        self._latents = np.zeros(self._engine.tensor_shape("input_latents"), np.float32)
        identity_tensor = np.zeros(self._engine.tensor_shape("identity"), np.float32)
        identity_tensor[0, identity_index] = 1.0
        emotion_tensor = np.zeros(self._engine.tensor_shape("emotion"), np.float32)
        self._engine.configure_static_inputs(identity_tensor, emotion_tensor)
        noise_shape = self._engine.tensor_shape("noise")[1:]
        self._noise = _NoisePool(noise_shape)

        # Streaming state.
        self._buffer = np.zeros(_PRE_PADDING, dtype=np.float32)
        self._buffer_start = -_PRE_PADDING
        self._received = 0
        self._next_window = 2
        self._queue: deque[dict[str, float]] = deque()

        # Introspection.
        self._inferences = 0
        self._frames_served = 0
        self._last_infer_ms = 0.0
        self._last_solve_ms = 0.0
        self._errors = 0
        self._warmup_s = self._warmup()
        logger.info(
            "A2F adapter ready: identity=%s plan=%s infer=%.1fms solve=%.1fms",
            identity,
            self._engine.engine_path,
            self._last_infer_ms,
            self._last_solve_ms,
        )

    @staticmethod
    def _engine_path(config: Any, weights_dir: Path) -> Path:
        explicit = getattr(config, "engine_cache_path", None)
        if explicit:
            return Path(str(explicit))
        precision = str(getattr(config, "precision", "fp16"))
        sm_arch = getattr(config, "sm_arch", None) or "sm89"
        cache_dir = Path(str(getattr(config, "engine_cache_dir", "") or weights_dir))
        return cache_dir / f"network_{precision}_{sm_arch}.engine"

    # -- RealtimeA2FBackend -------------------------------------------------
    def infer(self, samples: np.ndarray, pts_ms: float) -> Mapping[str, Any]:
        with self._lock:
            if self._closed:
                raise RuntimeError("A2F backend is closed")
            self._append(samples)
            runs = 0
            while (
                runs < _MAX_INFERENCES_PER_CALL
                and self._received >= _WINDOW_STRIDE * self._next_window
                and len(self._queue) < _MAX_QUEUED_FRAMES
            ):
                self._run_window(self._next_window)
                self._next_window += 1
                runs += 1
            if self._queue:
                weights = dict(self._queue.popleft())
            else:
                weights = empty_weights()
            self._apply_blink(weights, pts_ms)
            self._frames_served += 1
            return weights

    def reset(self) -> None:
        with self._lock:
            self._buffer = np.zeros(_PRE_PADDING, dtype=np.float32)
            self._buffer_start = -_PRE_PADDING
            self._received = 0
            self._next_window = 2
            self._queue.clear()
            self._latents.fill(0.0)
            self._solver.reset()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._noise.close()
            self._engine.close()
            self._queue.clear()

    @property
    def info(self) -> Mapping[str, Any]:
        with self._lock:
            return {
                "backend": "a2f_trt",
                "tensorrt": self._engine.tensorrt_version,
                "engine": str(self._engine.engine_path),
                "identity": self._solver.identity,
                "compute_capability": self._capability,
                "window_ms": 1000.0,
                "frames_per_inference": _GOOD_FRAMES,
                # The last kept frame sits 4267 samples (267 ms) before the
                # window end, i.e. the model needs 267 ms of future audio.
                "lookahead_ms": round(
                    (
                        _WINDOW_SAMPLES
                        - (_GOOD_FRAME_OFFSET + _GOOD_FRAMES - 1)
                        * _WINDOW_SAMPLES
                        / _FRAMES_PER_WINDOW
                    )
                    / _SAMPLE_RATE
                    * 1000.0,
                    1,
                ),
                "inferences": self._inferences,
                "frames_served": self._frames_served,
                "queued_frames": len(self._queue),
                "last_infer_ms": round(self._last_infer_ms, 3),
                "last_solve_ms": round(self._last_solve_ms, 3),
                "errors": self._errors,
                "warmup_ms": round(self._warmup_s * 1000.0, 1),
                "solver": dict(self._solver.solver_info),
            }

    # -- streaming ----------------------------------------------------------
    def _append(self, samples: np.ndarray) -> None:
        array = np.asarray(samples, dtype=np.float32).reshape(-1)
        if array.size == 0:
            return
        array = np.nan_to_num(array, nan=0.0, posinf=0.0, neginf=0.0)
        self._buffer = np.concatenate([self._buffer, array])
        self._received += int(array.size)

    def _run_window(self, window_index: int) -> None:
        start = window_index * _WINDOW_STRIDE - _PRE_PADDING
        offset = start - self._buffer_start
        if offset < 0:
            raise RuntimeError(
                f"window {window_index} starts at {start} but buffer begins at "
                f"{self._buffer_start}"
            )
        window = self._buffer[offset : offset + _WINDOW_SAMPLES]
        if window.size < _WINDOW_SAMPLES:
            window = np.concatenate(
                [window, np.zeros(_WINDOW_SAMPLES - window.size, dtype=np.float32)]
            )
        noise = self._noise.next()
        started = time.perf_counter()
        prediction, latents = self._engine.run(window, self._latents, noise)
        infer_ms = (time.perf_counter() - started) * 1000.0
        self._latents = latents
        good = prediction[0, _GOOD_FRAME_OFFSET : _GOOD_FRAME_OFFSET + _GOOD_FRAMES]
        started = time.perf_counter()
        frames = self._solver.solve_block(good)
        solve_ms = (time.perf_counter() - started) * 1000.0
        self._queue.extend(frames[: _MAX_QUEUED_FRAMES - len(self._queue)])
        self._inferences += 1
        self._last_infer_ms = infer_ms
        self._last_solve_ms = solve_ms
        self._trim(window_index + 1)

    def _trim(self, next_window: int) -> None:
        keep_from = next_window * _WINDOW_STRIDE - _PRE_PADDING
        drop = keep_from - self._buffer_start
        if drop > 0:
            self._buffer = self._buffer[drop:].copy()
            self._buffer_start = keep_from

    def _apply_blink(self, weights: dict[str, float], pts_ms: float) -> None:
        interval = self._blink_interval_s
        if interval <= 0.0:
            return
        duration = 0.14
        phase = (pts_ms / 1000.0) % interval
        if phase >= duration:
            return
        blink = 0.85 * math.sin(math.pi * phase / duration) ** 1.5
        weights["eyeBlinkLeft"] = max(weights.get("eyeBlinkLeft", 0.0), blink)
        weights["eyeBlinkRight"] = max(weights.get("eyeBlinkRight", 0.0), blink)

    def _warmup(self) -> float:
        """Compile TRT kernels and the solver once, then restore zero state."""
        started = time.perf_counter()
        try:
            window = np.zeros(_WINDOW_SAMPLES, dtype=np.float32)
            prediction, _ = self._engine.run(window, self._latents, self._noise.next())
            good = prediction[0, _GOOD_FRAME_OFFSET : _GOOD_FRAME_OFFSET + _GOOD_FRAMES]
            self._solver.solve_block(good)
            self._last_infer_ms = (time.perf_counter() - started) * 1000.0
        except Exception as exc:  # pragma: no cover - warmup is best effort
            self._errors += 1
            logger.warning("A2F warmup failed: %s", exc)
        finally:
            self._latents.fill(0.0)
            self._solver.reset()
        return time.perf_counter() - started

    @staticmethod
    def _engine_path_sm(engine_path: Path) -> str | None:
        for part in engine_path.stem.split("_"):
            if part.startswith("sm") and part[2:].isdigit():
                return part
        return None


def create_backend(config: Any) -> A2FRealtimeBackend:
    """Factory used by ``REAL_ENGINE_FACTORY``."""
    return A2FRealtimeBackend(config)
