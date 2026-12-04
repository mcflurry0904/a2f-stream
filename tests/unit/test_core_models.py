"""Unit tests for GLB inspection and sandboxed model resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from configs.arkit import ARKIT_BLENDSHAPE_NAMES
from src.core.models import (
    ModelFormatError,
    ModelNotFoundError,
    ModelPathError,
    inspect_glb,
    list_models,
    read_glb_json,
    resolve_model_path,
)
from tests.unit.helpers import make_settings, write_glb

FULL_SET = list(ARKIT_BLENDSHAPE_NAMES)


def test_inspect_full_arkit_model(tmp_path: Path) -> None:
    path = write_glb(tmp_path / "models" / "arkit_demo.glb", FULL_SET)
    info = inspect_glb(path)
    assert info.valid is True
    assert info.mesh_count == 1
    assert info.primitive_count == 1
    assert len(info.target_names) == 52
    assert list(info.arkit_found) == FULL_SET
    assert info.arkit_missing == ()
    assert info.extra_targets == ()
    payload = info.as_dict()
    assert payload["target_count"] == 52
    assert payload["name"] == "arkit_demo.glb"


def test_inspect_partial_and_prefixed_targets(tmp_path: Path) -> None:
    names = [f"ARKit_{name}" for name in FULL_SET[:30]] + ["customTarget"]
    path = write_glb(tmp_path / "partial.glb", names)
    info = inspect_glb(path)
    assert info.valid is True
    assert len(info.arkit_found) == 30
    assert len(info.arkit_missing) == 22
    assert info.extra_targets == ("customTarget",)


def test_inspect_rejects_non_glb_payload(tmp_path: Path) -> None:
    path = tmp_path / "broken.glb"
    path.write_bytes(b"not a glb at all")
    info = inspect_glb(path)
    assert info.valid is False
    assert info.error is not None
    with pytest.raises(ModelFormatError):
        read_glb_json(path)


def test_resolve_model_path_is_sandboxed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    write_glb(tmp_path / "models" / "avatar" / "head.glb")
    resolved = resolve_model_path("avatar/head.glb", settings)
    assert resolved is not None
    assert resolved.is_file()
    assert resolved.is_relative_to(tmp_path.resolve())

    assert resolve_model_path(None, settings) is None


@pytest.mark.parametrize(
    "model_id",
    [
        "../escape.glb",
        "avatar/../../escape.glb",
        "C:/windows/evil.glb",
        "/etc/passwd.glb",
        "avatar/head.ply",
    ],
)
def test_resolve_rejects_unsafe_ids(tmp_path: Path, model_id: str) -> None:
    settings = make_settings(tmp_path)
    with pytest.raises(ModelPathError):
        resolve_model_path(model_id, settings)


def test_resolve_missing_model(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with pytest.raises(ModelNotFoundError):
        resolve_model_path("nope.glb", settings)


def test_list_models_finds_glb_files(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    write_glb(tmp_path / "models" / "a.glb")
    write_glb(tmp_path / "models" / "nested" / "b.glb")
    entries = list_models(settings)
    ids = {str(entry["model_id"]) for entry in entries}
    assert {"a.glb", "nested/b.glb"}.issubset(ids)
    assert all(str(entry["model_id"]).endswith(".glb") for entry in entries)
