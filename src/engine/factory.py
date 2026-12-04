"""Engine factory selected by ``ENGINE_TYPE``.

Phase 2 ships the mock engine only; the NVIDIA Audio2Face-3D backend arrives in
phase 5 and must stay behind a lazy import so that ``ENGINE_TYPE=mock`` never
touches CUDA/TensorRT modules.
"""

from __future__ import annotations

from configs.settings import Settings
from src.core.executor import MediaExecutor
from src.engine.base import BaseA2FEngine, EngineUnavailableError
from src.engine.mock import MockA2FEngine


def create_engine(settings: Settings, executor: MediaExecutor) -> BaseA2FEngine:
    if settings.engine_type == "mock":
        return MockA2FEngine(settings, executor)
    if settings.engine_type == "real":
        raise EngineUnavailableError(
            "ENGINE_TYPE=real is delivered in phase 5 (RealA2FEngine); "
            "use ENGINE_TYPE=mock on CPU-only development machines"
        )
    raise ValueError(f"unknown ENGINE_TYPE: {settings.engine_type!r}")
