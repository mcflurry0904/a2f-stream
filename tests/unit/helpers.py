"""Test helpers shared by the phase 2 unit tests."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from configs.arkit import ARKIT_BLENDSHAPE_NAMES
from configs.settings import Settings


def build_glb_bytes(target_names: list[str]) -> bytes:
    """Minimal valid GLB container carrying ``extras.targetNames``."""
    document = {
        "asset": {"version": "2.0", "generator": "a2f-stream tests"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "Head", "mesh": 0}],
        "meshes": [
            {
                "name": "Head",
                "primitives": [{"attributes": {}, "targets": [{} for _ in target_names]}],
                "extras": {"targetNames": list(target_names)},
            }
        ],
        "buffers": [{"byteLength": 0}],
    }
    json_bytes = json.dumps(document, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * ((-len(json_bytes)) % 4)
    total_length = 12 + 8 + len(json_bytes)
    header = struct.pack("<4sII", b"glTF", 2, total_length)
    chunk_header = struct.pack("<II", len(json_bytes), 0x4E4F534A)
    return header + chunk_header + json_bytes


def write_glb(path: Path, target_names: list[str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build_glb_bytes(target_names or list(ARKIT_BLENDSHAPE_NAMES)))
    return path


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "data_dir": tmp_path,
        "engine_type": "mock",
        "engine_fps": 60,
        "mock_infer_latency_ms": 0.0,
        "mock_tail_padding_ms": 60,
        "ws_end_flush_timeout_s": 2.0,
        "log_level": "warning",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def tone_pcm(
    duration_s: float = 0.2, rate: int = 16000, amplitude: float = 0.6
) -> bytes:
    """Deterministic s16le mono tone used as fake microphone input."""
    import numpy as np

    t = np.arange(int(duration_s * rate)) / rate
    samples = (np.sin(2 * np.pi * 220.0 * t) * amplitude * 32767).astype("<i2")
    return samples.tobytes()
