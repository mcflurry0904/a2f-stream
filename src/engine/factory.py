"""Engine factory selected by ``ENGINE_TYPE``.

``src.engine.real`` is imported **inside** the ``real`` branch on purpose: the
mock path must never touch ``tensorrt`` / CUDA modules (AGENT.md, enforced by
``scripts/check_phase1.py``'s *mock engine isolation* check).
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
        from src.engine.real import RealA2FEngine  # noqa: PLC0415 - lazy GPU path

        return RealA2FEngine(settings, executor)
    raise EngineUnavailableError(f"unknown ENGINE_TYPE: {settings.engine_type!r}")
