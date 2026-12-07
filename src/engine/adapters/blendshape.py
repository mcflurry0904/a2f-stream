"""ARKit-52 blendshape solve for Audio2Face-3D v3.0 geometry output.

``network.onnx`` predicts *geometry* (a delta on the neutral mesh), not ARKit
weights.  The official SDK turns that geometry into the 52 ARKit morph weights
with a bounded least-squares solve (``blendshape_solver*.cpp``)::

    min_x  0.5 * x^T A x - b^T x      s.t. 0 <= x <= 1
    A = D^T D + L1^2 * 0.25 * s * 1 + L2 * 10 * s * I
              + T * 100 * s * I + S * 10 * s * (P^T P)
    b = D^T (target - neutral)

where ``D`` is the masked matrix of per-pose vertex deltas, ``P`` encodes the
symmetry pairs, ``s`` is the bounding-box scale factor and ``L1/L2/T/S`` come
from ``bs_skin_config_<identity>.json``.

This module re-implements that solve with NumPy (batched FISTA instead of the
SDK's BVLS).  It is ~2 ms for the 30 frames produced by one inference and keeps
the same features: frontal mask, inactive poses, symmetry/cancel pairs,
multipliers/offsets and temporal smoothing.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

import numpy as np

from configs.arkit import ARKIT_BLENDSHAPE_COUNT, ARKIT_BLENDSHAPE_NAMES

_SKIN_DIM = 72006
_DEFAULT_TEMPLATE_BB = 54.7
_FISTA_ITERATIONS = 160
_FISTA_TOLERANCE = 1e-5


class SolverError(RuntimeError):
    """The blendshape package is missing or inconsistent."""


class ArkitShapeSolver:
    """Maps one 30-frame geometry block to 30 ARKit-52 weight dictionaries."""

    def __init__(self, weights_dir: Path, identity: str) -> None:
        self._identity = identity
        skin_path = weights_dir / f"bs_skin_{identity}.npz"
        config_path = weights_dir / f"bs_skin_config_{identity}.json"
        if not skin_path.is_file() or not config_path.is_file():
            raise SolverError(
                f"missing blendshape package for identity {identity!r} in {weights_dir}"
            )
        with np.load(skin_path) as data:
            pose_names = tuple(
                name.decode("utf-8") if isinstance(name, bytes) else str(name)
                for name in np.asarray(data["poseNames"]).tolist()
            )
            neutral = np.asarray(data["neutral"], dtype=np.float32)
            if not pose_names or pose_names[0] != "neutral":
                raise SolverError(f"{skin_path}: first pose must be 'neutral'")
            names = pose_names[1:]
            if len(names) != ARKIT_BLENDSHAPE_COUNT or set(names) != set(
                ARKIT_BLENDSHAPE_NAMES
            ):
                raise SolverError(
                    f"{skin_path}: expected the 52 ARKit pose names, got {len(names)}"
                )
            deltas = np.stack(
                [np.asarray(data[name], dtype=np.float32).reshape(-1) for name in names],
                axis=1,
            )
            if deltas.shape[0] != _SKIN_DIM:
                raise SolverError(
                    f"{skin_path}: skin pose size {deltas.shape[0]} != {_SKIN_DIM}"
                )
            mask = (
                np.asarray(data["frontalMask"], dtype=np.int64)
                if "frontalMask" in data
                else np.arange(deltas.shape[0] // 3, dtype=np.int64)
            )
        config = json.loads(config_path.read_text(encoding="utf-8"))
        params: Mapping[str, Any] = config["blendshape_params"]

        rows = np.stack([3 * mask, 3 * mask + 1, 3 * mask + 2], axis=1).reshape(-1)
        active = np.asarray(params["bsSolveActivePoses"], dtype=np.int32) != 0
        if active.shape[0] != ARKIT_BLENDSHAPE_COUNT:
            raise SolverError(f"{config_path}: bsSolveActivePoses has the wrong size")
        active_index = np.flatnonzero(active)
        if active_index.size == 0:
            raise SolverError(f"{config_path}: no active blendshape pose")

        self._names = names
        self._active = active_index
        self._rows = rows
        self._delta = deltas[np.ix_(rows, active_index)].astype(np.float32)
        self._multipliers = np.asarray(
            params["bsWeightMultipliers"], dtype=np.float32
        )
        self._offsets = np.asarray(params["bsWeightOffsets"], dtype=np.float32)
        self._cancel_pairs = self._pairs(
            np.asarray(params["bsSolveCancelPoses"], dtype=np.int32), active
        )
        symmetry = self._pairs(
            np.asarray(params["bsSolveSymmetryPoses"], dtype=np.int32), active
        )
        sym_matrix = np.zeros((len(symmetry), active_index.size), dtype=np.float32)
        for row, (left, right) in enumerate(symmetry):
            sym_matrix[row, left] = 1.0
            sym_matrix[row, right] = -1.0

        neutral_matrix = neutral.reshape(-1, 3)
        bbox = float(
            np.linalg.norm(neutral_matrix.max(axis=0) - neutral_matrix.min(axis=0))
        )
        template = float(params.get("templateBBSize", _DEFAULT_TEMPLATE_BB))
        self._scale = (bbox / template) ** 2 if template > 0 else 1.0
        l1 = float(params["strengthL1regularization"])
        l2 = float(params["strengthL2regularization"])
        temporal = float(params["strengthTemporalSmoothing"])
        symmetry_reg = float(params["strengthSymmetry"])
        size = active_index.size
        grammar = self._delta.T @ self._delta
        self._amat = (
            grammar
            + (l1 * l1 * 0.25 * self._scale) * np.ones((size, size), dtype=np.float32)
            + (l2 * 10.0 * self._scale) * np.eye(size, dtype=np.float32)
            + (temporal * 100.0 * self._scale) * np.eye(size, dtype=np.float32)
            + (symmetry_reg * 10.0 * self._scale) * (sym_matrix.T @ sym_matrix)
        ).astype(np.float32)
        self._temporal_scale = temporal * self._scale
        self._lipschitz = max(float(np.linalg.eigvalsh(self._amat).max()), 1e-6)
        self._prev = np.zeros(size, dtype=np.float32)
        self._canonical = np.asarray(
            [names.index(name) for name in ARKIT_BLENDSHAPE_NAMES], dtype=np.int64
        )
        self._solver_info: Mapping[str, Any] = MappingProxyType(
            {
                "identity": identity,
                "vertices": int(mask.size),
                "active_poses": int(active_index.size),
                "scale": round(float(self._scale), 6),
                "temporal": temporal,
                "symmetry_pairs": len(symmetry),
                "cancel_pairs": len(self._cancel_pairs),
            }
        )

    @staticmethod
    def _pairs(ids: np.ndarray, active: np.ndarray) -> list[tuple[int, int]]:
        """Convert SDK pair ids (same id twice) to active-index pairs."""
        position = {int(index): slot for slot, index in enumerate(np.flatnonzero(active))}
        grouped: dict[int, list[int]] = {}
        for pose, pair_id in enumerate(ids.tolist()):
            if pair_id < 0:
                continue
            grouped.setdefault(int(pair_id), []).append(pose)
        pairs: list[tuple[int, int]] = []
        for members in grouped.values():
            if len(members) != 2:
                continue
            left, right = members
            if left in position and right in position:
                pairs.append((position[left], position[right]))
        return pairs

    # -- public API ---------------------------------------------------------
    @property
    def identity(self) -> str:
        return self._identity

    @property
    def solver_info(self) -> Mapping[str, Any]:
        return self._solver_info

    def reset(self) -> None:
        self._prev.fill(0.0)

    def solve_block(self, delta_frames: np.ndarray) -> list[dict[str, float]]:
        """Solve the 52 ARKit weights for every frame of ``delta_frames``.

        ``delta_frames`` is ``(N, >=72006)`` geometry deltas as produced by the
        network (skin vertices first).
        """
        frames = np.asarray(delta_frames, dtype=np.float32)[:, :_SKIN_DIM]
        columns = frames[:, self._rows].T  # (masked vertices, N)
        rhs = self._delta.T @ columns  # (active poses, N)
        if rhs.shape[1] > 0:
            rhs[:, 0] += self._temporal_scale * self._prev
        upper = np.ones_like(rhs)
        weights = self._fista(rhs, upper)
        if self._cancel_pairs:
            for left, right in self._cancel_pairs:
                left_wins = weights[left] >= weights[right]
                upper[right, left_wins] = 0.0
                upper[left, ~left_wins] = 0.0
            weights = self._fista(rhs, upper, weights)
        if weights.shape[1] > 0:
            self._prev = weights[:, -1].copy()
        full = np.zeros((ARKIT_BLENDSHAPE_COUNT, weights.shape[1]), dtype=np.float32)
        full[self._active] = weights
        full = full * self._multipliers[:, None] + self._offsets[:, None]
        ordered = full[self._canonical]
        return [
            {
                name: float(ordered[index, frame])
                for index, name in enumerate(ARKIT_BLENDSHAPE_NAMES)
            }
            for frame in range(ordered.shape[1])
        ]

    # -- solver -------------------------------------------------------------
    def _fista(
        self,
        rhs: np.ndarray,
        upper: np.ndarray,
        initial: np.ndarray | None = None,
    ) -> np.ndarray:
        """Bounded FISTA: ``min 0.5 x^T A x - b^T x`` with ``0 <= x <= upper``."""
        x = (
            np.zeros_like(rhs)
            if initial is None
            else np.clip(initial, 0.0, upper).astype(np.float32)
        )
        y = x.copy()
        momentum = 1.0
        step = 1.0 / self._lipschitz
        for _ in range(_FISTA_ITERATIONS):
            gradient = self._amat @ y - rhs
            candidate = np.clip(y - step * gradient, 0.0, upper)
            next_momentum = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * momentum * momentum))
            y = candidate + ((momentum - 1.0) / next_momentum) * (candidate - x)
            delta = float(np.max(np.abs(candidate - x)))
            x, momentum = candidate, next_momentum
            if delta < _FISTA_TOLERANCE:
                break
        return x
