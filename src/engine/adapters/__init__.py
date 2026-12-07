"""Audio2Face-3D runtime adapters (cloud / GPU only).

Modules here are **never imported by the mock path**: ``src.engine.factory``
imports them lazily through ``REAL_ENGINE_MODULE`` + ``REAL_ENGINE_FACTORY``.
They therefore may import ``tensorrt`` / ``cuda.bindings`` at construction time
without breaking ``ENGINE_TYPE=mock`` or ``scripts/check_phase1.py``'s GPU
isolation check.
"""

from __future__ import annotations
