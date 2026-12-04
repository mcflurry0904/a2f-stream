"""Blendshape engine package.

Only the CPU-safe pieces are re-exported here. ``RealA2FEngine`` lives in
:mod:`src.engine.real` and is imported lazily by
:func:`src.engine.factory.create_engine` for ``ENGINE_TYPE=real``, so a
CPU-only process never loads the GPU path (it is also the module that would
import ``tensorrt`` inside its methods).
"""

from src.engine.base import (
    BaseA2FEngine,
    EngineError,
    EngineFrame,
    EngineStartRequest,
    EngineStateError,
    EngineUnavailableError,
)
from src.engine.factory import create_engine
from src.engine.mock import MockA2FEngine

__all__ = [
    "BaseA2FEngine",
    "EngineError",
    "EngineFrame",
    "EngineStartRequest",
    "EngineStateError",
    "EngineUnavailableError",
    "MockA2FEngine",
    "create_engine",
]
