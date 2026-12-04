"""RealA2FEngine unit tests (pure CPU: the NVIDIA SDK is never touched).

Everything the cloud path needs is verified here without a GPU:

* missing TensorRT / missing adapter module -> ``EngineUnavailableError`` with an
  actionable message (the SPEC phase 5 acceptance criterion),
* adapter data conversion (prefix mapping, clamping, NaN dropping),
* SM-architecture-specific TensorRT cache naming,
* ``nvidia-smi`` parsing used to discover the architecture,
* ``ENGINE_TYPE=mock`` never importing GPU modules or ``src.engine.real``.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pytest

from configs.arkit import ARKIT_BLENDSHAPE_NAMES
from configs.settings import Settings
from src.core.executor import MediaExecutor
from src.engine import real as real_mod
from src.engine.base import EngineStartRequest, EngineUnavailableError
from src.engine.factory import create_engine
from src.engine.real import (
    GpuInfo,
    RealA2FEngine,
    engine_cache_path,
    normalize_backend_weights,
    parse_nvidia_smi,
    query_gpu_info,
    sm_arch_from_capability,
    version_at_least,
)
from tests.unit.helpers import make_settings, tone_pcm


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class FakeBackend:
    """Stands in for the operator's Audio2Face adapter."""

    def __init__(self, capability: str = "8.9") -> None:
        self.config: Any = None
        self.capability = capability
        self.infer_calls = 0
        self.reset_calls = 0
        self.close_calls = 0
        self.last_samples: np.ndarray | None = None
        self.last_pts_ms = 0.0

    def infer(self, samples: np.ndarray, pts_ms: float) -> Mapping[str, Any]:
        self.infer_calls += 1
        self.last_samples = samples
        self.last_pts_ms = pts_ms
        return {
            "ARKit_jawOpen": 0.5,
            "blendShape1.MouthSmileLeft": 2.0,  # clamped to 1.0
            "eyeBlinkLeft": float("nan"),  # dropped
            "mouthFunnel": "not-a-number",  # dropped
            "totallyUnrelatedTarget": 0.9,  # ignored
        }

    def reset(self) -> None:
        self.reset_calls += 1

    def close(self) -> None:
        self.close_calls += 1

    @property
    def info(self) -> Mapping[str, Any]:
        return {"compute_capability": self.capability, "device": "fake-gpu"}


def install_adapter(
    monkeypatch: pytest.MonkeyPatch, module_name: str = "fake_a2f_adapter"
) -> FakeBackend:
    backend = FakeBackend()
    module = types.ModuleType(module_name)

    def create_backend(config: Any) -> FakeBackend:
        backend.config = config
        return backend

    module.create_backend = create_backend  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, module)
    return backend


def fake_tensorrt(monkeypatch: pytest.MonkeyPatch, version: str = "10.13.0.35") -> None:
    module = types.SimpleNamespace(__version__=version)
    monkeypatch.setattr(real_mod, "_import_tensorrt", lambda: module)


def real_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "engine_type": "real",
        "real_engine_module": "fake_a2f_adapter",
        "real_engine_factory": "create_backend",
        "real_engine_warmup_frames": 0,
        "real_engine_precision": "fp16",
    }
    values.update(overrides)
    return make_settings(tmp_path, **values)


def build_request(tmp_path: Path) -> EngineStartRequest:
    model = tmp_path / "models" / "a2f_v3.glb"
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"glTF")
    return EngineStartRequest(
        session_id="s-1",
        sample_rate=16000,
        channels=1,
        fps=60,
        model_id="a2f_v3.glb",
        model_path=model,
    )


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------
def test_version_comparison_handles_tensorrt_strings() -> None:
    assert version_at_least("10.13.0.35", "10.13")
    assert version_at_least("10.13", "10.13.0")
    assert not version_at_least("10.12.9", "10.13")
    assert not version_at_least("", "10.13")
    assert version_at_least("11.0.0", "10.13")


def test_sm_arch_from_capability() -> None:
    assert sm_arch_from_capability("8.9") == "sm89"
    assert sm_arch_from_capability("8.6") == "sm86"
    assert sm_arch_from_capability(" 8.0 ") == "sm80"
    assert sm_arch_from_capability("unknown") is None


def test_engine_cache_path_is_architecture_specific(tmp_path: Path) -> None:
    model = tmp_path / "a2f_v3.glb"
    sm86 = engine_cache_path(tmp_path, model, "sm86", "fp16")
    sm89 = engine_cache_path(tmp_path, model, "sm89", "fp16")
    assert sm86 is not None and sm89 is not None
    assert sm86.name == "a2f_v3_fp16_sm86.engine"
    assert sm89.name == "a2f_v3_fp16_sm89.engine"
    assert sm86 != sm89
    # Unknown architecture must not produce a mislabelled cache file.
    assert engine_cache_path(tmp_path, model, None, "fp16") is None
    # Model stems are sanitized (spaces/slashes never leak into a filename).
    weird = engine_cache_path(tmp_path, tmp_path / "my model (v2).glb", "sm90", "fp32")
    assert weird is not None and weird.name == "my_model_v2_fp32_sm90.engine"


def test_parse_nvidia_smi_reads_multiple_devices() -> None:
    output = (
        "8.6, NVIDIA GeForce RTX 3090, 24576\n"
        "8.9, NVIDIA GeForce RTX 4090D, 24564\n"
        ", broken line\n"
    )
    devices = parse_nvidia_smi(output)
    assert [device.sm_arch for device in devices] == ["sm86", "sm89"]
    assert devices[1].name == "NVIDIA GeForce RTX 4090D"
    assert devices[1].total_memory_mb == 24564


def test_query_gpu_info_uses_runner_and_handles_failures() -> None:
    good = query_gpu_info(0, runner=lambda args: "8.9, RTX 4090, 24564\n")
    assert good is not None and good.sm_arch == "sm89"

    def boom(args: object) -> str:
        raise RuntimeError("nvidia-smi missing")

    assert query_gpu_info(0, runner=boom) is None
    assert query_gpu_info(3, runner=lambda args: "8.9, RTX 4090, 24564\n") is None


def test_normalize_backend_weights() -> None:
    weights = normalize_backend_weights(
        {
            "ARKit_jawOpen": 0.4,
            "blendShape1.MouthSmileLeft": 1.7,
            "eyeBlinkLeft": -2.0,
            "noseSneerRight": float("inf"),
            "unknown": 0.5,
        }
    )
    assert set(weights) == set(ARKIT_BLENDSHAPE_NAMES)
    assert weights["jawOpen"] == pytest.approx(0.4)
    assert weights["mouthSmileLeft"] == 1.0
    assert weights["eyeBlinkLeft"] == 0.0
    assert weights["noseSneerRight"] == 0.0


# ---------------------------------------------------------------------------
# start-up degradation (SPEC phase 5 acceptance 1)
# ---------------------------------------------------------------------------
def test_missing_tensorrt_degrades_with_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_adapter(monkeypatch)

    def missing() -> Any:
        raise ImportError("No module named 'tensorrt'")

    monkeypatch.setattr(real_mod, "_import_tensorrt", missing)
    executor = MediaExecutor(1)
    engine = RealA2FEngine(real_settings(tmp_path), executor)
    try:
        with pytest.raises(EngineUnavailableError) as info:
            run(engine.start(build_request(tmp_path)))
        message = str(info.value)
        assert "TensorRT" in message and "requirements-autodl.txt" in message
    finally:
        run(engine.aclose())
        executor.shutdown(wait=False)


def test_missing_adapter_module_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_tensorrt(monkeypatch)
    settings = real_settings(tmp_path, real_engine_module="not_installed_adapter_xyz")
    executor = MediaExecutor(1)
    engine = RealA2FEngine(settings, executor)
    try:
        with pytest.raises(EngineUnavailableError) as info:
            run(engine.start(build_request(tmp_path)))
        assert "REAL_ENGINE_MODULE" in str(info.value)
    finally:
        run(engine.aclose())
        executor.shutdown(wait=False)


def test_old_tensorrt_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_adapter(monkeypatch)
    fake_tensorrt(monkeypatch, version="8.6.1.6")
    executor = MediaExecutor(1)
    engine = RealA2FEngine(real_settings(tmp_path), executor)
    try:
        with pytest.raises(EngineUnavailableError) as info:
            run(engine.start(build_request(tmp_path)))
        assert "older than the required" in str(info.value)
    finally:
        run(engine.aclose())
        executor.shutdown(wait=False)


def test_adapter_missing_methods_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_tensorrt(monkeypatch)
    module = types.ModuleType("bad_adapter")
    module.create_backend = lambda config: object()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bad_adapter", module)
    executor = MediaExecutor(1)
    engine = RealA2FEngine(
        real_settings(tmp_path, real_engine_module="bad_adapter"), executor
    )
    try:
        with pytest.raises(EngineUnavailableError) as info:
            run(engine.start(build_request(tmp_path)))
        assert "did not return a RealtimeA2FBackend" in str(info.value)
    finally:
        run(engine.aclose())
        executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# happy path with a fake adapter
# ---------------------------------------------------------------------------
def test_real_engine_streams_through_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = install_adapter(monkeypatch)
    fake_tensorrt(monkeypatch)
    monkeypatch.setattr(
        real_mod,
        "query_gpu_info",
        lambda device=0, runner=None: GpuInfo(
            index=0,
            name="fake 4090",
            sm_arch="sm89",
            compute_capability="8.9",
            total_memory_mb=24564,
        ),
    )
    executor = MediaExecutor(1)
    engine = RealA2FEngine(
        real_settings(tmp_path, real_engine_warmup_frames=3), executor
    )

    async def scenario() -> dict[str, float]:
        await engine.start(build_request(tmp_path))
        await engine.feed_audio(tone_pcm(0.2))
        frame = await engine.read_frame()
        assert frame is not None
        await engine.reset(4)
        await engine.aclose()
        return dict(frame.weights)

    try:
        weights = run(scenario())
    finally:
        executor.shutdown(wait=False)

    # 3 warmup frames + 1 real inference for the emitted frame.
    assert backend.infer_calls >= 4
    assert backend.reset_calls == 1
    assert backend.close_calls == 1
    assert weights["jawOpen"] == pytest.approx(0.5)
    assert weights["mouthSmileLeft"] == 1.0
    assert weights["eyeBlinkLeft"] == 0.0
    assert backend.last_samples is not None
    assert backend.last_samples.dtype == np.float32
    assert backend.last_samples.flags["C_CONTIGUOUS"]
    # One 60 FPS frame worth of 16 kHz audio.
    assert backend.last_samples.size == pytest.approx(266, abs=2)

    stats = engine.stats()
    assert stats["epoch"] == 4  # reset adopted the session's epoch
    real_stats = stats["real"]
    assert real_stats["tensorrt"] == "10.13.0.35"
    assert real_stats["precision"] == "fp16"
    assert real_stats["gpu"]["sm_arch"] == "sm89"
    assert str(real_stats["engine_cache"]).endswith("_fp16_sm89.engine")
    assert real_stats["infer_errors"] == 0
    assert backend.config.sm_arch == "sm89"


def test_sm_arch_override_wins_and_context_window_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = install_adapter(monkeypatch)
    fake_tensorrt(monkeypatch)
    monkeypatch.setattr(real_mod, "query_gpu_info", lambda device=0, runner=None: None)
    executor = MediaExecutor(1)
    settings = real_settings(
        tmp_path,
        real_engine_sm_arch="86",
        real_engine_context_ms=100.0,  # 1600 samples
        real_engine_model_path="",
    )
    engine = RealA2FEngine(settings, executor)

    async def scenario() -> tuple[int, int]:
        await engine.start(build_request(tmp_path))
        for _ in range(4):
            await engine.feed_audio(tone_pcm(0.05))
            frame = await engine.read_frame()
            assert frame is not None
        window = engine.stats()["real"]
        await engine.aclose()
        return int(window["context_window"]), int(window["context_samples"])

    try:
        context_window, context_samples = run(scenario())
    finally:
        executor.shutdown(wait=False)

    assert context_window == 1600
    assert context_samples <= context_window
    # Configured override reaches the adapter even without nvidia-smi.
    assert backend.config.sm_arch == "sm86"
    assert str(backend.config.engine_cache_path).endswith("_fp16_sm86.engine")


def test_create_engine_returns_the_real_engine(tmp_path: Path) -> None:
    executor = MediaExecutor(1)
    try:
        engine = create_engine(real_settings(tmp_path), executor)
        assert isinstance(engine, RealA2FEngine)
    finally:
        executor.shutdown(wait=False)


def test_real_engine_model_path_reaches_the_backend_and_cache_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``REAL_ENGINE_MODEL_PATH`` (A2F weights) drives BackendConfig + cache name.

    ``request.model_path`` is the 3D avatar ``.glb`` and must NOT leak into the
    neural-network weights path or the TensorRT cache file name.
    """
    backend = install_adapter(monkeypatch)
    fake_tensorrt(monkeypatch)
    monkeypatch.setattr(
        real_mod,
        "query_gpu_info",
        lambda device=0, runner=None: GpuInfo(
            index=0,
            name="fake 4090",
            sm_arch="sm89",
            compute_capability="8.9",
            total_memory_mb=24564,
        ),
    )
    weights = tmp_path / "a2f_weights" / "audio2face_v3.network"
    weights.parent.mkdir(parents=True, exist_ok=True)
    weights.write_bytes(b"network")
    executor = MediaExecutor(1)
    engine = RealA2FEngine(
        real_settings(tmp_path, real_engine_model_path=str(weights)), executor
    )

    async def scenario() -> dict[str, Any]:
        await engine.start(build_request(tmp_path))  # request.model_path = a2f_v3.glb
        stats = engine.stats()["real"]
        await engine.aclose()
        return stats

    try:
        stats = run(scenario())
    finally:
        executor.shutdown(wait=False)

    # The adapter receives the A2F weights path, not the character .glb.
    assert backend.config.model_path == str(weights)
    assert backend.config.model_path.endswith("audio2face_v3.network")
    # The TensorRT cache file is named after the weights, never the avatar mesh.
    assert backend.config.engine_cache_path is not None
    cache_name = Path(backend.config.engine_cache_path).name
    assert cache_name == "audio2face_v3_fp16_sm89.engine"
    assert "a2f_v3" not in cache_name
    assert stats["weights"] == str(weights)
    assert Path(str(stats["engine_cache"])).name == cache_name


def test_empty_real_engine_model_path_falls_back_to_adapter_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``REAL_ENGINE_MODEL_PATH`` neither path may come from the ``.glb``."""
    backend = install_adapter(monkeypatch)
    fake_tensorrt(monkeypatch)
    monkeypatch.setattr(
        real_mod,
        "query_gpu_info",
        lambda device=0, runner=None: GpuInfo(
            index=0,
            name="fake 4090",
            sm_arch="sm89",
            compute_capability="8.9",
            total_memory_mb=24564,
        ),
    )
    executor = MediaExecutor(1)
    engine = RealA2FEngine(
        real_settings(tmp_path, real_engine_model_path=""), executor
    )

    async def scenario() -> dict[str, Any]:
        await engine.start(build_request(tmp_path))
        stats = engine.stats()["real"]
        await engine.aclose()
        return stats

    try:
        stats = run(scenario())
    finally:
        executor.shutdown(wait=False)

    assert backend.config.model_path is None
    assert stats["weights"] is None
    assert Path(str(stats["engine_cache"])).name == "a2f_fp16_sm89.engine"


# ---------------------------------------------------------------------------
# mock isolation (AGENT.md red line)
# ---------------------------------------------------------------------------
def test_mock_engine_never_imports_gpu_modules_or_real_engine() -> None:
    """``ENGINE_TYPE=mock`` must not touch tensorrt/torch/cuda or src.engine.real."""
    script = """
import sys
from configs.settings import Settings
from src.core.executor import MediaExecutor
from src.engine.factory import create_engine
executor = MediaExecutor(1)
engine = create_engine(Settings(_env_file=None, engine_type="mock"), executor)
executor.shutdown(wait=False)
gpu = [name for name in ("tensorrt", "torch", "cuda", "pycuda", "onnxruntime")
       if name in sys.modules]
print(type(engine).__name__)
print(",".join(gpu))
print("src.engine.real" in sys.modules)
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    assert completed.returncode == 0, completed.stderr
    lines = completed.stdout.strip().splitlines()
    assert lines[0] == "MockA2FEngine"
    assert lines[1] == "", f"mock path imported GPU modules: {lines[1]}"
    assert lines[2] == "False", "mock path imported src.engine.real"
