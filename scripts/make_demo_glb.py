#!/usr/bin/env python
"""Generate ``assets/models/arkit_demo.glb`` — a head mesh with 52 ARKit targets.

The asset is synthetic (a deformed ellipsoid), but it is a *real* glTF 2.0 binary
with:

* one indexed triangle mesh with normals and a PBR material,
* exactly the 52 canonical ARKit morph targets, named in ``mesh.extras.targetNames``,
* spatially localised deltas (jaw drops, eyelids close, brows lift, ...), so the
  workbench and the future headless renderer show visible motion.

Usage::

    python scripts/make_demo_glb.py [--out assets/models/arkit_demo.glb]
"""

from __future__ import annotations

import argparse
import json
import math
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from configs.arkit import ARKIT_BLENDSHAPE_NAMES  # noqa: E402

RINGS = 28
SEGMENTS = 36
HEAD_SCALE = (0.36, 0.47, 0.35)
DEFAULT_OUTPUT = ROOT / "assets" / "models" / "arkit_demo.glb"


# ---------------------------------------------------------------------------
# geometry
# ---------------------------------------------------------------------------
def build_sphere() -> tuple[list[float], list[float], list[int]]:
    positions: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for ring in range(RINGS + 1):
        theta = (ring / RINGS) * math.pi
        sin_theta, cos_theta = math.sin(theta), math.cos(theta)
        for segment in range(SEGMENTS + 1):
            phi = (segment / SEGMENTS) * 2.0 * math.pi
            nx = math.sin(phi) * sin_theta
            ny = cos_theta
            nz = math.cos(phi) * sin_theta
            # Synthetic face: add a small nose ridge at the front, flatten the back.
            nose = 0.05 * math.exp(-((nx * nx) / 0.02 + ((ny + 0.02) ** 2) / 0.02))
            back = -0.06 if nz < -0.4 else 0.0
            positions.extend(
                [
                    (nx * HEAD_SCALE[0]) * (1.0 + nose),
                    (ny * HEAD_SCALE[1]) * (1.0 + nose),
                    (nz * HEAD_SCALE[2]) * (1.0 + nose) + back,
                ]
            )
            normals.extend([nx, ny, nz])
    stride = SEGMENTS + 1
    for ring in range(RINGS):
        for segment in range(SEGMENTS):
            a = ring * stride + segment
            b = a + stride
            indices.extend([a, b, a + 1, a + 1, b, b + 1])
    return positions, normals, indices


def _gauss(nx: float, ny: float, nz: float, cx: float, cy: float, cz: float, spread: float) -> float:
    dx, dy, dz = nx - cx, ny - cy, nz - cz
    return math.exp(-(dx * dx + dy * dy + dz * dz) / (2.0 * spread * spread))


def _eye_region(nx: float, ny: float, nz: float, side: float) -> float:
    return _gauss(nx, ny, nz, 0.40 * side, 0.16, 0.88, 0.20)


def _brow_region(nx: float, ny: float, nz: float, side: float) -> float:
    return _gauss(nx, ny, nz, 0.36 * side, 0.42, 0.82, 0.20)


def _mouth_region(nx: float, ny: float, nz: float) -> float:
    return _gauss(nx, ny, nz, 0.0, -0.36, 0.90, 0.22)


def _lower_face(nx: float, ny: float, nz: float) -> float:
    """Weight for the jaw: strong below the mouth, fading out at the back."""
    vertical = min(1.0, max(0.0, (-ny - 0.10) / 0.85))
    frontal = min(1.0, max(0.0, (nz + 0.35) / 1.2))
    return vertical * vertical * frontal


def build_deltas(
    normals: list[float], names: tuple[str, ...]
) -> list[list[float]]:
    """Per-blendshape POSITION deltas, localised in the mesh's normal space."""
    targets: list[list[float]] = []
    vertex_count = len(normals) // 3
    for name in names:
        delta: list[float] = []
        lower = name.lower()
        for vertex in range(vertex_count):
            nx = normals[vertex * 3]
            ny = normals[vertex * 3 + 1]
            nz = normals[vertex * 3 + 2]
            dx = dy = dz = 0.0

            if lower.startswith(("eyeblink", "eyesquint", "eyewide", "eyelook")):
                side = 1.0 if "left" in lower else -1.0
                f = _eye_region(nx, ny, nz, side)
                if "blink" in lower or "squint" in lower:
                    dy = -0.030 * f
                    dz = -0.010 * f
                elif "wide" in lower:
                    dy = 0.012 * f
                    dz = 0.006 * f
                elif "down" in lower:
                    dy = -0.014 * f
                elif "up" in lower:
                    dy = 0.014 * f
                elif "in" in lower:
                    dx = -0.012 * side * f
                elif "out" in lower:
                    dx = 0.012 * side * f
            elif lower.startswith("brow"):
                side = 1.0 if "left" in lower else -1.0
                if "inner" in lower:
                    f = _gauss(nx, ny, nz, 0.0, 0.52, 0.82, 0.20)
                else:
                    f = _brow_region(nx, ny, nz, side)
                if "down" in lower:
                    dy = -0.022 * f
                else:
                    dy = 0.026 * f
                    dz = 0.006 * f
            elif lower.startswith(("jaw", "mouth", "tongue")):
                mouth = _mouth_region(nx, ny, nz)
                jaw = _lower_face(nx, ny, nz)
                if lower == "jawopen":
                    dy = -0.115 * jaw
                    dz = 0.010 * jaw
                elif lower == "jawforward":
                    dz = 0.030 * jaw
                elif lower == "jawleft":
                    dx = -0.045 * jaw
                elif lower == "jawright":
                    dx = 0.045 * jaw
                elif lower == "mouthclose":
                    dy = 0.020 * jaw
                elif lower == "mouthfunnel":
                    dz = 0.022 * mouth
                    dx = -0.010 * mouth * (1 if nx > 0 else -1)
                elif lower == "mouthpucker":
                    dz = 0.026 * mouth
                    dx = -0.016 * mouth * (1 if nx > 0 else -1)
                elif lower in ("mouthleft", "mouthright"):
                    dx = (0.022 if lower.endswith("right") else -0.022) * mouth
                elif lower.startswith("mouthsmile"):
                    dy = 0.020 * mouth
                    dz = 0.008 * mouth
                elif lower.startswith("mouthfrown"):
                    dy = -0.018 * mouth
                elif lower.startswith("mouthdimple"):
                    dy = 0.010 * mouth
                    dz = -0.008 * mouth
                elif lower.startswith("mouthstretch"):
                    dx = 0.018 * mouth * (1 if nx > 0 else -1)
                elif lower in ("mouthrolllower", "mouthrollupper"):
                    dy = 0.012 * mouth * (1 if "upper" in lower else -1)
                elif lower.startswith("mouthshrug"):
                    dy = 0.010 * mouth * (1 if "upper" in lower else -1)
                elif lower.startswith("mouthpress"):
                    dy = -0.008 * mouth
                elif lower.startswith("mouthlowerdown"):
                    dy = -0.022 * mouth
                elif lower.startswith("mouthupperup"):
                    dy = 0.020 * mouth
                elif lower == "tongueout":
                    dz = 0.060 * mouth
                    dy = -0.020 * mouth
            elif lower.startswith("cheek"):
                side = 1.0 if "left" in lower else -1.0
                f = _gauss(nx, ny, nz, 0.45 * side, -0.05, 0.82, 0.22)
                if "puff" in lower:
                    dz = 0.030 * f
                else:
                    dx = -0.014 * side * f
                    dy = 0.016 * f
            elif lower.startswith("nose"):
                side = 1.0 if "left" in lower else -1.0
                f = _gauss(nx, ny, nz, 0.10 * side, -0.02, 0.96, 0.14)
                dx = -0.010 * side * f
                dz = 0.008 * f

            delta.extend([dx, dy, dz])
        # Guarantee a non-degenerate accessor for every canonical target.
        if not any(delta):
            delta[1] = 0.0005
        targets.append(delta)
    return targets


# ---------------------------------------------------------------------------
# GLB container
# ---------------------------------------------------------------------------
def _min_max(values: list[float], components: int) -> tuple[list[float], list[float]]:
    minimum = [min(values[i::components]) for i in range(components)]
    maximum = [max(values[i::components]) for i in range(components)]
    return minimum, maximum


def build_glb() -> bytes:
    positions, normals, indices = build_sphere()
    targets = build_deltas(normals, ARKIT_BLENDSHAPE_NAMES)
    vertex_count = len(positions) // 3

    binary = bytearray()
    buffer_views: list[dict[str, object]] = []
    accessors: list[dict[str, object]] = []

    def add_view(data: bytes, target: int | None = None) -> int:
        while len(binary) % 4:
            binary.append(0)
        offset = len(binary)
        binary.extend(data)
        view: dict[str, object] = {"buffer": 0, "byteOffset": offset, "byteLength": len(data)}
        if target is not None:
            view["target"] = target
        buffer_views.append(view)
        return len(buffer_views) - 1

    position_bytes = struct.pack(f"<{len(positions)}f", *positions)
    position_view = add_view(position_bytes, target=34962)
    pmin, pmax = _min_max(positions, 3)
    accessors.append(
        {
            "bufferView": position_view,
            "componentType": 5126,
            "count": vertex_count,
            "type": "VEC3",
            "min": pmin,
            "max": pmax,
        }
    )

    normal_bytes = struct.pack(f"<{len(normals)}f", *normals)
    normal_view = add_view(normal_bytes, target=34962)
    accessors.append(
        {
            "bufferView": normal_view,
            "componentType": 5126,
            "count": vertex_count,
            "type": "VEC3",
        }
    )

    index_bytes = struct.pack(f"<{len(indices)}H", *indices)
    index_view = add_view(index_bytes, target=34963)
    accessors.append(
        {
            "bufferView": index_view,
            "componentType": 5123,
            "count": len(indices),
            "type": "SCALAR",
            "min": [min(indices)],
            "max": [max(indices)],
        }
    )

    morph_targets: list[dict[str, int]] = []
    for delta in targets:
        delta_bytes = struct.pack(f"<{len(delta)}f", *delta)
        view = add_view(delta_bytes, target=34962)
        dmin, dmax = _min_max(delta, 3)
        accessors.append(
            {
                "bufferView": view,
                "componentType": 5126,
                "count": vertex_count,
                "type": "VEC3",
                "min": dmin,
                "max": dmax,
            }
        )
        morph_targets.append({"POSITION": len(accessors) - 1})

    while len(binary) % 4:
        binary.append(0)

    document: dict[str, object] = {
        "asset": {"version": "2.0", "generator": "a2f-stream demo asset generator"},
        "scene": 0,
        "scenes": [{"name": "demo", "nodes": [0]}],
        "nodes": [{"name": "Head", "mesh": 0}],
        "materials": [
            {
                "name": "Skin",
                "pbrMetallicRoughness": {
                    "baseColorFactor": [0.86, 0.70, 0.62, 1.0],
                    "metallicFactor": 0.0,
                    "roughnessFactor": 0.68,
                },
                "doubleSided": False,
            }
        ],
        "meshes": [
            {
                "name": "Head",
                "primitives": [
                    {
                        "attributes": {"POSITION": 0, "NORMAL": 1},
                        "indices": 2,
                        "material": 0,
                        "targets": morph_targets,
                    }
                ],
                "weights": [0.0] * len(morph_targets),
                "extras": {"targetNames": list(ARKIT_BLENDSHAPE_NAMES)},
            }
        ],
        "buffers": [{"byteLength": len(binary)}],
        "bufferViews": buffer_views,
        "accessors": accessors,
    }

    json_bytes = json.dumps(document, separators=(",", ":")).encode("utf-8")
    while len(json_bytes) % 4:
        json_bytes += b" "
    binary_chunk = bytes(binary)
    total = 12 + 8 + len(json_bytes) + 8 + len(binary_chunk)

    glb = bytearray()
    glb.extend(struct.pack("<4sII", b"glTF", 2, total))
    glb.extend(struct.pack("<II", len(json_bytes), 0x4E4F534A))
    glb.extend(json_bytes)
    glb.extend(struct.pack("<II", len(binary_chunk), 0x004E4942))
    glb.extend(binary_chunk)
    return bytes(glb)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(build_glb())

    from src.core.models import inspect_glb

    info = inspect_glb(args.out)
    print(f"wrote {args.out} ({args.out.stat().st_size} bytes)")
    print(
        f"vertices={info.target_names and len(info.target_names)} targets={len(info.target_names)} "
        f"arkit_found={len(info.arkit_found)} arkit_missing={len(info.arkit_missing)}"
    )
    if len(info.arkit_found) != 52:
        print("ERROR: demo asset is missing ARKit targets")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
