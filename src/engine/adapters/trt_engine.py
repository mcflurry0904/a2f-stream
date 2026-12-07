"""Minimal TensorRT 10 runtime for the Audio2Face-3D v3.0 ``network.onnx``.

NVIDIA ships the v3.0 network as ONNX and expects the C++ SDK to produce
``network.trt``.  This module builds/loads the plan with the TensorRT Python API
instead, so the service does not need the SDK toolchain:

* build (one-off, ~75 s on an RTX 4090 D) is cached as
  ``<stem>_<precision>_sm<arch>.engine`` (see ``src.engine.real``),
* a plan that fails to deserialize (another TensorRT version / corrupt file) is
  transparently rebuilt,
* device buffers are managed through the ``cuda-python`` runtime bindings.

The network signature (verified against the shipped ``network.onnx`` and
``trt_info.json``) is::

    window         (B, 16000)          float32  16 kHz mono in [-1, 1]
    identity       (B, 3)              one-hot actor id (Claire/James/Mark)
    emotion        (B, 30, 10)         per-frame explicit emotion
    input_latents  (2, 2, B, 256)      GRU/diffusion state (zero at start)
    noise          (B, 3, 60, 88831)   N(0, 1) diffusion noise
    prediction     (B, 60, 88831)      geometry delta: skin|tongue|jaw|eyes
    output_latents (2, 2, B, 256)      state for the next window

Only ``prediction``'s centre 30 frames are used (the SDK truncates 15 frames on
each side), see ``a2f_trt._A2FRealtimeBackend``.
"""

from __future__ import annotations

import importlib
import logging
import time
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger("a2f.engine.adapters.trt")

#: Input/output tensor names of the v3.0 diffusion network.
INPUT_TENSORS: tuple[str, ...] = (
    "window",
    "identity",
    "emotion",
    "input_latents",
    "noise",
)
OUTPUT_TENSORS: tuple[str, ...] = ("prediction", "output_latents")


class TrtError(RuntimeError):
    """Anything the TensorRT/CUDA runtime refused to do."""


def _cuda_ok(result: Any, what: str) -> Any:
    """Unwrap a ``cuda-python`` return tuple and raise on a non-success code."""
    error = result[0]
    if int(error) != 0:
        raise TrtError(f"{what} failed: {error}")
    return result[1] if len(result) > 1 else None


class TrtAudio2FaceEngine:
    """Owns the TensorRT plan, the CUDA stream and all device buffers."""

    def __init__(
        self,
        onnx_path: Path,
        engine_path: Path,
        precision: str = "fp16",
        device: int = 0,
    ) -> None:
        self._onnx_path = onnx_path
        self._engine_path = engine_path
        self._precision = precision
        self._device = device
        self._trt: Any = importlib.import_module("tensorrt")
        self._cudart: Any = importlib.import_module("cuda.bindings.runtime")
        self._runtime: Any = None
        self._engine: Any = None
        self._context: Any = None
        self._stream: Any = None
        self._pointers: dict[str, int] = {}
        self._bytes: dict[str, int] = {}
        self._host: dict[str, np.ndarray] = {}
        self._closed = False
        self._load()
        self._allocate()

    # -- lifecycle ----------------------------------------------------------
    def _load(self) -> None:
        trt_logger = self._trt.Logger(self._trt.Logger.WARNING)
        self._runtime = self._trt.Runtime(trt_logger)
        data: bytes | None = None
        if self._engine_path.is_file():
            try:
                data = self._engine_path.read_bytes()
                self._engine = self._runtime.deserialize_cuda_engine(data)
            except Exception as exc:  # pragma: no cover - corrupt/foreign plan
                logger.warning("TensorRT plan %s unreadable: %s", self._engine_path, exc)
                self._engine = None
        if self._engine is None:
            data = self._build(trt_logger)
            self._engine_path.parent.mkdir(parents=True, exist_ok=True)
            self._engine_path.write_bytes(data)
            self._engine = self._runtime.deserialize_cuda_engine(data)
        if self._engine is None:
            raise TrtError(
                f"TensorRT could not deserialize {self._engine_path} after building"
            )
        self._context = self._engine.create_execution_context()
        if self._context is None:
            raise TrtError("TensorRT could not create an execution context")
        version = getattr(self._trt, "__version__", "unknown")
        logger.info(
            "Audio2Face-3D plan ready: %s (TensorRT %s, %s, %d tensors)",
            self._engine_path,
            version,
            self._precision,
            self._engine.num_io_tensors,
        )

    def _build(self, trt_logger: Any) -> bytes:
        if not self._onnx_path.is_file():
            raise TrtError(
                f"missing {self._onnx_path}; point REAL_ENGINE_MODEL_PATH at the "
                "Audio2Face-3D v3.0 directory (or network.onnx)"
            )
        logger.info("building TensorRT plan from %s (one-off, ~1-2 min)", self._onnx_path)
        started = time.perf_counter()
        builder = self._trt.Builder(trt_logger)
        network = builder.create_network(
            1 << int(self._trt.NetworkDefinitionCreationFlag.EXPLICIT_BATCH)
        )
        parser = self._trt.OnnxParser(network, trt_logger)
        if not parser.parse_from_file(str(self._onnx_path)):
            errors = [str(parser.get_error(i)) for i in range(parser.num_errors)]
            raise TrtError("ONNX parse failed: " + "; ".join(errors))
        config = builder.create_builder_config()
        config.set_memory_pool_limit(self._trt.MemoryPoolType.WORKSPACE, 8 << 30)
        if self._precision == "fp16":
            config.set_flag(self._trt.BuilderFlag.FP16)
        elif self._precision == "bf16":
            config.set_flag(self._trt.BuilderFlag.BF16)
        profile = builder.create_optimization_profile()
        for index in range(network.num_inputs):
            tensor = network.get_input(index)
            concrete = [1 if int(dim) < 0 else int(dim) for dim in tensor.shape]
            profile.set_shape(tensor.name, concrete, concrete, concrete)
        config.add_optimization_profile(profile)
        serialized = builder.build_serialized_network(network, config)
        if serialized is None:
            raise TrtError("TensorRT build failed (see TensorRT log output)")
        elapsed = time.perf_counter() - started
        logger.info(
            "built TensorRT plan in %.1fs (%d bytes)",
            elapsed,
            len(serialized),
        )
        return bytes(serialized)

    def _allocate(self) -> None:
        _cuda_ok(self._cudart.cudaSetDevice(self._device), "cudaSetDevice")
        self._stream = _cuda_ok(self._cudart.cudaStreamCreate(), "cudaStreamCreate")
        for index in range(self._engine.num_io_tensors):
            name = self._engine.get_tensor_name(index)
            shape = tuple(int(dim) for dim in self._engine.get_tensor_shape(name))
            if any(dim <= 0 for dim in shape):
                raise TrtError(f"tensor {name} still has a dynamic shape {shape}")
            host = np.zeros(shape, dtype=np.float32)
            nbytes = int(host.size * host.itemsize)
            pointer = int(_cuda_ok(self._cudart.cudaMalloc(nbytes), f"cudaMalloc({name})"))
            self._context.set_tensor_address(name, pointer)
            self._host[name] = host
            self._pointers[name] = pointer
            self._bytes[name] = nbytes

    # -- inference ----------------------------------------------------------
    def configure_static_inputs(
        self, identity: np.ndarray, emotion: np.ndarray
    ) -> None:
        """Upload the one-hot identity and the (constant) emotion track once."""
        self._host["identity"][...] = identity
        self._host["emotion"][...] = emotion
        for name in ("identity", "emotion"):
            self._upload(name)

    def run(
        self,
        window: np.ndarray,
        latents: np.ndarray,
        noise: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Run one diffusion inference and return ``(prediction, latents)``."""
        if self._closed:
            raise TrtError("engine is closed")
        self._host["window"][...] = window
        self._host["input_latents"][...] = latents
        self._host["noise"][...] = noise
        for name in ("window", "input_latents", "noise"):
            self._upload(name)
        if not self._context.execute_async_v3(int(self._stream)):
            raise TrtError("execute_async_v3 failed")
        _cuda_ok(self._cudart.cudaStreamSynchronize(self._stream), "cudaStreamSynchronize")
        for name in OUTPUT_TENSORS:
            self._download(name)
        return (
            self._host["prediction"].copy(),
            self._host["output_latents"].copy(),
        )

    def _upload(self, name: str) -> None:
        host = self._host[name]
        _cuda_ok(
            self._cudart.cudaMemcpy(
                self._pointers[name],
                int(host.ctypes.data),
                self._bytes[name],
                self._cudart.cudaMemcpyKind.cudaMemcpyHostToDevice,
            ),
            f"cudaMemcpy H2D {name}",
        )

    def _download(self, name: str) -> None:
        host = self._host[name]
        _cuda_ok(
            self._cudart.cudaMemcpy(
                int(host.ctypes.data),
                self._pointers[name],
                self._bytes[name],
                self._cudart.cudaMemcpyKind.cudaMemcpyDeviceToHost,
            ),
            f"cudaMemcpy D2H {name}",
        )

    # -- introspection ------------------------------------------------------
    @property
    def engine_path(self) -> Path:
        return self._engine_path

    @property
    def tensorrt_version(self) -> str:
        return str(getattr(self._trt, "__version__", "unknown"))

    def tensor_shape(self, name: str) -> tuple[int, ...]:
        return tuple(int(dim) for dim in self._host[name].shape)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            for pointer in self._pointers.values():
                self._cudart.cudaFree(pointer)
            self._pointers.clear()
            if self._stream is not None:
                self._cudart.cudaStreamDestroy(self._stream)
                self._stream = None
        finally:
            self._context = None
            self._engine = None
            self._runtime = None
