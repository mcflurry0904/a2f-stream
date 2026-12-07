"""glTF/GLB model discovery, path sandboxing and morph-target inspection.

Model ids are always relative identifiers resolved inside ``Settings.model_roots``
(``assets/models``, ``DATA_DIR/models`` and ``MODEL_SEARCH_PATHS``). Absolute
paths are rejected at the protocol layer *and* re-validated here.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from urllib.parse import quote

from configs.arkit import (
    ARKIT_BLENDSHAPE_NAMES,
    match_arkit_target,
    normalize_target_name,
)
from configs.settings import Settings

_GLB_MAGIC = b"glTF"
_GLB_VERSION = 2
_CHUNK_JSON = 0x4E4F534A
_MAX_HEADER_BYTES = 12


class ModelError(RuntimeError):
    """Base class for model resolution / inspection failures."""


class ModelPathError(ModelError):
    """The requested model id escapes the configured model roots."""


class ModelNotFoundError(ModelError):
    """No such model exists inside the model roots."""


class ModelFormatError(ModelError):
    """The file is not a readable GLB container."""


@dataclass(frozen=True)
class GlbInfo:
    path: Path
    size_bytes: int
    valid: bool
    mesh_count: int = 0
    primitive_count: int = 0
    target_names: tuple[str, ...] = ()
    arkit_found: tuple[str, ...] = ()
    arkit_missing: tuple[str, ...] = (ARKIT_BLENDSHAPE_NAMES)
    extra_targets: tuple[str, ...] = ()
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "name": self.path.name,
            "size_bytes": self.size_bytes,
            "valid": self.valid,
            "mesh_count": self.mesh_count,
            "primitive_count": self.primitive_count,
            "target_count": len(self.target_names),
            "target_names": list(self.target_names),
            "arkit_found": list(self.arkit_found),
            "arkit_missing": list(self.arkit_missing),
            "extra_targets": list(self.extra_targets),
            "error": self.error,
        }


def _validate_model_id(model_id: str) -> Path:
    """Reject anything that is not a plain relative ``.glb`` identifier.

    Both POSIX and Windows semantics are checked so that ids such as
    ``C:/windows/evil.glb`` are rejected on Linux too, where ``Path`` does not
    recognise a drive at all.
    """
    normalized = model_id.replace("\\", "/")
    windows = PureWindowsPath(normalized)
    if windows.drive or windows.root or windows.is_absolute():
        raise ModelPathError("model_id must be relative to a configured model root")
    if ":" in normalized:
        # Windows ADS / drive-relative forms like ``C:evil.glb``.
        raise ModelPathError("model_id must not contain a drive or stream separator")
    raw = Path(normalized)
    if raw.is_absolute() or raw.drive or raw.root:
        raise ModelPathError("model_id must be relative to a configured model root")
    if any(part in ("..", "") for part in raw.parts):
        raise ModelPathError("model_id must not contain parent traversal")
    if raw.suffix.lower() != ".glb":
        raise ModelPathError("only .glb models are supported")
    return raw


def resolve_model_path(model_id: str | None, settings: Settings) -> Path | None:
    """Resolve a sandboxed model id to an existing ``.glb`` file."""
    if not model_id:
        return None
    raw = _validate_model_id(model_id)
    for root in settings.model_roots:
        candidate = (root / raw).resolve()
        if not candidate.is_relative_to(root.resolve()):
            continue
        if candidate.is_file():
            return candidate
    raise ModelNotFoundError(f"model not found: {model_id}")


def model_url_for_path(path: Path, settings: Settings) -> str:
    """Same-origin HTTP URL that serves ``path`` (used by the headless page).

    Any configured model root is addressable, so a model placed in
    ``DATA_DIR/models`` renders exactly like one shipped in ``assets/models``.
    """
    resolved = path.resolve()
    for root in settings.model_roots:
        root_resolved = root.resolve()
        if resolved.is_relative_to(root_resolved) and resolved.is_file():
            relative = resolved.relative_to(root_resolved).as_posix()
            return f"/api/models/file/{quote(relative)}"
    raise ModelPathError(f"model is outside the configured model roots: {path}")


def read_glb_json(path: Path) -> dict[str, object]:
    """Extract the JSON chunk from a binary glTF container."""
    try:
        with path.open("rb") as handle:
            header = handle.read(_MAX_HEADER_BYTES)
            if len(header) < _MAX_HEADER_BYTES:
                raise ModelFormatError("truncated GLB header")
            magic, version, total_length = struct.unpack("<4sII", header)
            if magic != _GLB_MAGIC:
                raise ModelFormatError("not a GLB file")
            if version != _GLB_VERSION:
                raise ModelFormatError(f"unsupported GLB version: {version}")
            while handle.tell() < total_length:
                chunk_header = handle.read(8)
                if len(chunk_header) < 8:
                    break
                chunk_length, chunk_type = struct.unpack("<II", chunk_header)
                payload = handle.read(chunk_length)
                if len(payload) < chunk_length:
                    raise ModelFormatError("truncated GLB chunk")
                if chunk_type == _CHUNK_JSON:
                    try:
                        document = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise ModelFormatError(f"invalid GLB JSON chunk: {exc}") from exc
                    if not isinstance(document, dict):
                        raise ModelFormatError("GLB JSON chunk must be an object")
                    return {str(key): value for key, value in document.items()}
    except OSError as exc:
        raise ModelFormatError(f"cannot read model: {exc}") from exc
    raise ModelFormatError("GLB has no JSON chunk")


def _collect_target_names(document: dict[str, object]) -> tuple[int, int, list[str]]:
    meshes = document.get("meshes") or []
    if not isinstance(meshes, list):
        raise ModelFormatError("GLB 'meshes' must be a list")
    mesh_count = len(meshes)
    primitive_count = 0
    names: list[str] = []
    seen: set[str] = set()
    for mesh in meshes:
        if not isinstance(mesh, dict):
            continue
        primitives = mesh.get("primitives") or []
        primitive_count += len(primitives) if isinstance(primitives, list) else 0
        extras = mesh.get("extras") or {}
        mesh_names: list[str] = []
        if isinstance(extras, dict) and isinstance(extras.get("targetNames"), list):
            mesh_names = [str(item) for item in extras["targetNames"]]
        if not mesh_names and isinstance(primitives, list):
            target_count = 0
            for primitive in primitives:
                if isinstance(primitive, dict):
                    targets = primitive.get("targets") or []
                    if isinstance(targets, list):
                        target_count = max(target_count, len(targets))
            mesh_names = [f"target_{index}" for index in range(target_count)]
        for name in mesh_names:
            if name not in seen:
                seen.add(name)
                names.append(name)
    return mesh_count, primitive_count, names


def inspect_glb(path: Path) -> GlbInfo:
    """Inspect a GLB file and report which ARKit targets it provides."""
    try:
        document = read_glb_json(path)
    except ModelFormatError as exc:
        return GlbInfo(
            path=path,
            size_bytes=path.stat().st_size if path.exists() else 0,
            valid=False,
            error=str(exc),
        )
    mesh_count, primitive_count, names = _collect_target_names(document)
    normalized: dict[str, str] = {}
    for name in names:
        canonical = match_arkit_target(name)
        if canonical is not None:
            normalized[name] = canonical
    found = set(normalized.values())
    return GlbInfo(
        path=path,
        size_bytes=path.stat().st_size,
        valid=True,
        mesh_count=mesh_count,
        primitive_count=primitive_count,
        target_names=tuple(names),
        arkit_found=tuple(name for name in ARKIT_BLENDSHAPE_NAMES if name in found),
        arkit_missing=tuple(name for name in ARKIT_BLENDSHAPE_NAMES if name not in found),
        extra_targets=tuple(name for name in names if name not in normalized),
    )


def list_models(settings: Settings) -> list[dict[str, object]]:
    """Enumerate ``.glb`` files across every configured model root."""
    entries: list[dict[str, object]] = []
    seen: set[Path] = set()
    for root in settings.model_roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.glb")):
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            entries.append(
                {
                    "model_id": path.relative_to(root).as_posix(),
                    "name": path.name,
                    "root": str(root),
                    "size_bytes": path.stat().st_size,
                }
            )
    return entries


def arkit_missing_for_path(path: Path | None) -> list[str]:
    if path is None:
        return list(ARKIT_BLENDSHAPE_NAMES)
    try:
        return list(inspect_glb(path).arkit_missing)
    except OSError:  # pragma: no cover - defensive
        return list(ARKIT_BLENDSHAPE_NAMES)
