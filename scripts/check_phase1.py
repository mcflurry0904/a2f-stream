"""Phase 1 self-check: imports, layering, cycles, ABCs and type annotations.

Run from the repository root::

    python scripts/check_phase1.py

Exit code 0 means every acceptance item that can be checked statically for
phase 1 is satisfied. Runtime behaviour is covered in phase 2.
"""

from __future__ import annotations

import ast
import codecs
import importlib
import inspect
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, get_type_hints

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Directories that never contain phase 1 text deliverables.
EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".local_data",
        "logs",
        "node_modules",
        "build",
        "dist",
    }
)
TEXT_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py",
        ".md",
        ".toml",
        ".txt",
        ".cfg",
        ".ini",
        ".yml",
        ".yaml",
        ".sh",
        ".js",
        ".css",
        ".html",
        ".json",
        ".example",
        ".gitkeep",
    }
)
TEXT_NAMES: frozenset[str] = frozenset({".gitignore", ".gitattributes", ".env.example"})

CONTRACT_MODULES: tuple[str, ...] = (
    "configs",
    "configs.arkit",
    "configs.settings",
    "src",
    "src.schemas",
    "src.schemas.protocol",
    "src.core",
    "src.core.audio",
    "src.core.clock",
    "src.core.execution",
    "src.core.executor",
    "src.core.media",
    "src.core.metrics",
    "src.core.models",
    "src.core.queues",
    "src.core.session",
    "src.core.session_manager",
    "src.engine",
    "src.engine.base",
    "src.engine.factory",
    "src.engine.mock",
    "src.engine.streaming",
    "src.pipeline",
    "src.pipeline.base",
    "src.rtc",
    "src.rtc.base",
    "src.rtc.channel",
    "src.rtc.hub",
    "src.rtc.relay",
    "src.rtc.tracks",
    "src.api",
    "src.api.app",
    "src.api.audio_ws",
    "src.api.ops",
    "src.api.rtc_ws",
    "src.main",
)

# module prefix -> prefixes that are forbidden at runtime for that layer
FORBIDDEN_RUNTIME: dict[str, tuple[str, ...]] = {
    "src.core": ("src.engine", "src.pipeline", "src.rtc", "src.api"),
    "src.schemas": ("src.core", "src.engine", "src.pipeline", "src.rtc", "src.api"),
    "configs": ("src.",),
    "src.engine": ("src.pipeline", "src.rtc", "src.api"),
    "src.rtc": ("src.engine", "src.pipeline", "src.api"),
    "src.pipeline": ("src.api",),
}


@dataclass(frozen=True, slots=True)
class ImportEdge:
    source: str
    target: str
    type_only: bool
    lineno: int

    def describe(self) -> str:
        kind = "type-only" if self.type_only else "runtime"
        return f"{self.source}:{self.lineno} -> {self.target} ({kind})"


def discover_modules() -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for base in ("configs", "src"):
        for path in sorted((ROOT / base).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT).with_suffix("")
            parts = list(relative.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if parts:
                modules[".".join(parts)] = path
    return modules


class _ImportVisitor(ast.NodeVisitor):
    def __init__(self, module: str, modules: dict[str, Path]) -> None:
        self.module = module
        self.modules = modules
        self.edges: list[ImportEdge] = []
        self.type_only_names: set[str] = set()
        self._type_only = False

    def _add(self, targets: Iterable[str], lineno: int) -> None:
        for target in targets:
            if target in self.modules and target != self.module:
                edge = ImportEdge(self.module, target, self._type_only, lineno)
                if edge not in self.edges:
                    self.edges.append(edge)

    def visit_If(self, node: ast.If) -> None:
        is_type_checking = (
            isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
            or isinstance(node.test, ast.Attribute)
            and node.test.attr == "TYPE_CHECKING"
        )
        previous = self._type_only
        if is_type_checking:
            self._type_only = True
        for child in node.body:
            self.visit(child)
        self._type_only = previous
        for child in node.orelse:
            self.visit(child)

    def visit_Import(self, node: ast.Import) -> None:
        self._add((alias.name for alias in node.names), node.lineno)
        if self._type_only:
            for alias in node.names:
                self.type_only_names.add(alias.asname or alias.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            package = self.module.split(".")
            if not self.modules.get(self.module, Path("x.py")).name == "__init__.py":
                package = package[:-1]
            package = package[: len(package) - (node.level - 1)]
            base = ".".join(filter(None, [*package, node.module or ""]))
        else:
            base = node.module or ""
        if not base:
            return
        targets = [base]
        targets.extend(f"{base}.{alias.name}" for alias in node.names)
        self._add(targets, node.lineno)
        if self._type_only:
            for alias in node.names:
                self.type_only_names.add(alias.asname or alias.name)


def collect_edges(modules: dict[str, Path]) -> list[ImportEdge]:
    edges: list[ImportEdge] = []
    for module, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = _ImportVisitor(module, modules)
        visitor.visit(tree)
        edges.extend(visitor.edges)
    return edges


def collect_type_only_names(modules: dict[str, Path]) -> dict[str, set[str]]:
    names: dict[str, set[str]] = {}
    for module, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = _ImportVisitor(module, modules)
        visitor.visit(tree)
        if visitor.type_only_names:
            names[module] = visitor.type_only_names
    return names


def find_cycles(edges: list[ImportEdge]) -> list[list[str]]:
    graph: dict[str, set[str]] = {}
    for edge in edges:
        graph.setdefault(edge.source, set()).add(edge.target)
        graph.setdefault(edge.target, set())
    cycles: list[list[str]] = []
    visiting: list[str] = []
    done: set[str] = set()

    def visit(node: str) -> None:
        if node in done:
            return
        if node in visiting:
            start = visiting.index(node)
            cycle = [*visiting[start:], node]
            if cycle not in cycles:
                cycles.append(cycle)
            return
        visiting.append(node)
        for neighbour in sorted(graph.get(node, ())):
            visit(neighbour)
        visiting.pop()
        done.add(node)

    for node in sorted(graph):
        visit(node)
    return cycles


def check_layering(edges: list[ImportEdge]) -> list[str]:
    violations: list[str] = []
    for edge in edges:
        if edge.type_only:
            continue
        for prefix, forbidden in FORBIDDEN_RUNTIME.items():
            if edge.source == prefix or edge.source.startswith(prefix + "."):
                for target_prefix in forbidden:
                    if edge.target == target_prefix.rstrip(".") or edge.target.startswith(target_prefix):
                        violations.append(edge.describe())
    return violations


def check_imports() -> tuple[int, list[str]]:
    errors: list[str] = []
    for module in CONTRACT_MODULES:
        try:
            importlib.import_module(module)
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(f"{module}: {exc.__class__.__name__}: {exc}")
    return len(CONTRACT_MODULES), errors


def _expected_abstract() -> dict[type[Any], set[str]]:
    from src.engine.base import BaseA2FEngine
    from src.pipeline.base import BaseRenderer, BaseStreamPublisher
    from src.rtc.base import MediaChannel

    return {
        BaseA2FEngine: {
            "fps",
            "analysis_sample_rate",
            "start",
            "feed_audio",
            "end_stream",
            "read_frame",
            "reset",
            "aclose",
            "stats",
        },
        BaseRenderer: {"width", "height", "fps", "render", "aclose", "stats"},
        BaseStreamPublisher: {
            "has_subscribers",
            "start",
            "push_video",
            "push_audio",
            "aclose",
            "stats",
        },
        MediaChannel: {
            "channel_id",
            "publish_kind",
            "publisher_id",
            "publisher_online",
            "subscriber_count",
            "video_ready",
            "audio_ready",
            "video",
            "audio",
            "elapsed_ms",
            "subscribe",
            "unsubscribe",
            "set_publisher",
            "clear_publisher",
            "reset_media",
            "touch",
            "close",
            "stats",
        },
    }


def check_abcs() -> tuple[int, list[str]]:
    errors: list[str] = []
    expected = _expected_abstract()
    methods = 0
    for cls, names in expected.items():
        if not inspect.isabstract(cls):
            errors.append(f"{cls.__name__} is not abstract")
        missing = names.difference(cls.__abstractmethods__)
        extra = set(cls.__abstractmethods__).difference(names)
        if missing:
            errors.append(f"{cls.__name__} missing abstract members: {sorted(missing)}")
        if extra:
            errors.append(f"{cls.__name__} unexpected abstract members: {sorted(extra)}")
        methods += len(cls.__abstractmethods__)
    return methods, errors


def _iter_public_callables() -> Iterable[tuple[str, Any]]:
    from src import core, engine, pipeline, rtc
    from src.core import media, metrics, queues, session
    from src.engine import base as engine_base
    from src.pipeline import base as pipeline_base
    from src.rtc import base as rtc_base

    modules = [core, engine, pipeline, rtc, media, metrics, queues, session, engine_base, pipeline_base, rtc_base]
    seen: set[tuple[str, str]] = set()
    for module in modules:
        for name, member in inspect.getmembers(module, inspect.isfunction):
            if name.startswith("_") or member.__module__ != module.__name__:
                continue
            key = (module.__name__, name)
            if key not in seen:
                seen.add(key)
                yield f"{module.__name__}.{name}", member
        for name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__:
                continue
            for method_name, method in inspect.getmembers(cls, inspect.isfunction):
                if method_name.startswith("__") and method_name not in ("__init__", "__call__"):
                    continue
                if not method.__qualname__.startswith(cls.__name__):
                    continue
                yield f"{cls.__name__}.{method_name}", method


def check_annotations(
    type_only_names: dict[str, set[str]] | None = None,
) -> tuple[int, list[str]]:
    errors: list[str] = []
    count = 0
    type_only_names = type_only_names or {}
    for label, function in _iter_public_callables():
        count += 1
        module = inspect.getmodule(function)
        globalns = dict(vars(module)) if module is not None else {}
        for name in type_only_names.get(module.__name__ if module else "", ()):
            globalns.setdefault(name, object)
        try:
            hints = get_type_hints(function, globalns=globalns)
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(f"{label}: unresolved annotations ({exc})")
            continue
        signature = inspect.signature(function)
        for parameter in signature.parameters.values():
            if parameter.name in ("self", "cls"):
                continue
            if parameter.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue
            if parameter.name not in hints and parameter.annotation is inspect.Parameter.empty:
                errors.append(f"{label}: parameter {parameter.name!r} has no type hint")
        if "return" not in hints and signature.return_annotation is inspect.Signature.empty:
            errors.append(f"{label}: missing return type hint")
    return count, errors


def check_contracts() -> list[str]:
    from configs.arkit import ARKIT_BLENDSHAPE_COUNT, ARKIT_BLENDSHAPE_NAMES, ARKIT_BLENDSHAPE_SET
    from configs.settings import Settings
    from src.core.media import AudioPacket, VideoPacket
    from src.core.session import MediaResetter, SessionContext
    from src.engine.base import BaseA2FEngine, EngineFrame
    from src.pipeline.base import HeadlessMediaPipeline, RenderFrame
    from src.rtc.base import MediaChannel
    from src.schemas.protocol import (
        BlendshapeFrame,
        ChannelState,
        SignalingAnswer,
        SignalingOffer,
        StartCommand,
    )

    errors: list[str] = []
    if ARKIT_BLENDSHAPE_COUNT != 52:
        errors.append(f"expected 52 ARKit names, got {ARKIT_BLENDSHAPE_COUNT}")
    if len(ARKIT_BLENDSHAPE_SET) != len(ARKIT_BLENDSHAPE_NAMES):
        errors.append("ARKit names are not unique")
    weights = {name: 0.0 for name in ARKIT_BLENDSHAPE_NAMES}
    frame = BlendshapeFrame(session_id="s1", seq=0, pts_ms=0.0, fps=60, weights=weights)
    if len(frame.weights) != 52:
        errors.append("BlendshapeFrame did not round-trip 52 weights")
    try:
        BlendshapeFrame(session_id="s1", seq=0, pts_ms=0.0, fps=60, weights={"jawOpen": 1.0})
    except Exception:
        pass
    else:
        errors.append("BlendshapeFrame accepted an incomplete weight set")
    start = StartCommand.model_validate(
        {
            "type": "start",
            "session_id": "demo-1",
            "sample_rate": 16000,
            "channels": 1,
            "render_mode": "headless",
            "model_id": "demo/arkit_demo.glb",
        }
    )
    if start.render_mode != "headless":
        errors.append("StartCommand render_mode not preserved")
    for bad_model_id in ("../../etc/passwd", "/abs/model.glb", "C:\\m\\a.glb", "x.bin"):
        try:
            StartCommand.model_validate(
                {"type": "start", "session_id": "x", "model_id": bad_model_id}
            )
        except Exception:
            continue
        errors.append(f"StartCommand accepted an unsafe model_id: {bad_model_id!r}")
    SignalingOffer.model_validate({"type": "offer", "sdp": "v=0", "role": "publisher", "channel": "c1"})
    SignalingAnswer.model_validate({"type": "answer", "sdp": "v=0", "role": "publisher", "channel": "c1"})
    ChannelState(
        channel="c1",
        publisher_online=True,
        subscribers=1,
        video_ready=True,
        audio_ready=True,
        kind="workbench",
    )

    # --- epoch contract (invariant I1) -----------------------------------
    if "epoch" not in VideoPacket.__dataclass_fields__:
        errors.append("VideoPacket is missing the epoch field")
    if "epoch" not in AudioPacket.__dataclass_fields__:
        errors.append("AudioPacket is missing the epoch field")
    if "epoch" not in RenderFrame.__dataclass_fields__:
        errors.append("RenderFrame is missing the epoch field")
    if "epoch" not in EngineFrame.__dataclass_fields__:
        errors.append("EngineFrame is missing the epoch field")
    if "epoch" not in inspect.signature(BaseA2FEngine.reset).parameters:
        errors.append("BaseA2FEngine.reset() must accept an explicit epoch")
    if "epoch" not in inspect.signature(HeadlessMediaPipeline.reset).parameters:
        errors.append("HeadlessMediaPipeline.reset() must accept an explicit epoch")
    if "epoch" not in inspect.signature(HeadlessMediaPipeline.update_weights).parameters:
        errors.append("HeadlessMediaPipeline.update_weights() must accept an explicit epoch")
    if "epoch" not in inspect.signature(MediaChannel.reset_media).parameters:
        errors.append("MediaChannel.reset_media() must accept an explicit epoch")
    if "media_channel" not in SessionContext.__dataclass_fields__:
        errors.append("SessionContext is missing the media_channel reset hook")
    if not issubclass(MediaChannel, MediaResetter):
        errors.append("MediaChannel does not satisfy the core MediaResetter protocol")

    # --- phase 3 media bus wiring ----------------------------------------
    from src.rtc.channel import InMemoryMediaChannel
    from src.rtc.hub import RtcHub, SignalingPeer

    if not issubclass(InMemoryMediaChannel, MediaResetter):
        errors.append("InMemoryMediaChannel does not satisfy MediaResetter")
    for member in ("handle_offer", "add_remote_ice", "close"):
        if not callable(getattr(SignalingPeer, member, None)):
            errors.append(f"SignalingPeer is missing {member}()")
    if not callable(getattr(RtcHub, "create_peer", None)):
        errors.append("RtcHub is missing create_peer()")

    # --- removed conflicting setting -------------------------------------
    if hasattr(Settings, "allow_absolute_model_paths"):
        errors.append("allow_absolute_model_paths must not exist (model ids are sandboxed)")
    return errors


def check_text_encoding() -> tuple[int, list[str]]:
    """Every text deliverable must be UTF-8 without BOM and LF-only."""
    checked = 0
    errors: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if filename not in TEXT_NAMES and path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            checked += 1
            relative = path.relative_to(ROOT).as_posix()
            data = path.read_bytes()
            if data.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                errors.append(f"{relative}: contains a byte-order mark")
                continue
            if b"\x00" in data:
                errors.append(f"{relative}: contains NUL bytes (UTF-16/binary)")
                continue
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                errors.append(f"{relative}: not valid UTF-8 ({exc.reason} at {exc.start})")
                continue
            if b"\r\n" in data:
                errors.append(f"{relative}: contains CRLF line endings (expected LF)")
    return checked, errors


def check_engine_isolation() -> list[str]:
    """``ENGINE_TYPE=mock`` must never import GPU runtimes (SPEC phase 5 / AGENT.md)."""
    import sys

    from configs.settings import Settings
    from src.core.executor import MediaExecutor
    from src.engine.factory import create_engine
    from src.engine.mock import MockA2FEngine

    errors: list[str] = []
    executor = MediaExecutor(1)
    try:
        engine = create_engine(Settings(_env_file=None, engine_type="mock"), executor)
    finally:
        executor.shutdown(wait=False)
    if not isinstance(engine, MockA2FEngine):
        errors.append(f"ENGINE_TYPE=mock produced {type(engine).__name__}")
    for forbidden in ("tensorrt", "torch", "cuda", "pycuda", "tensorflow", "onnxruntime"):
        if forbidden in sys.modules:
            errors.append(f"mock engine path imported GPU module {forbidden!r}")
    return errors


def normalize_text_files() -> list[str]:
    """Rewrite text files as UTF-8 (no BOM) with LF endings."""
    changed: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if filename not in TEXT_NAMES and path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            relative = path.relative_to(ROOT).as_posix()
            data = path.read_bytes()
            try:
                if data.startswith(codecs.BOM_UTF8):
                    text = data.decode("utf-8-sig")
                elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                    text = data.decode("utf-16")
                else:
                    text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            normalized = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
            if normalized != data:
                path.write_bytes(normalized)
                changed.append(relative)
    return changed


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--fix" in arguments:
        fixed = normalize_text_files()
        for relative in fixed:
            print(f"[FIX ] {relative} -> UTF-8 (no BOM), LF")
        if fixed:
            print(f"[FIX ] normalized {len(fixed)} file(s)")

    modules = discover_modules()
    edges = collect_edges(modules)
    type_only = collect_type_only_names(modules)
    runtime_edges = sum(1 for edge in edges if not edge.type_only)

    imported, import_errors = check_imports()
    cycles = find_cycles(edges)
    layering = check_layering(edges)
    abstract_methods, abc_errors = check_abcs()
    annotated, annotation_errors = check_annotations(type_only)
    contract_errors = check_contracts()
    encoded, encoding_errors = check_text_encoding()
    engine_errors = check_engine_isolation()

    checks: list[tuple[str, list[str]]] = [
        (f"imports ({imported} modules)", import_errors),
        (f"acyclic imports ({len(edges)} edges, {runtime_edges} runtime)", [str(cycle) for cycle in cycles]),
        (f"layering rules ({runtime_edges} runtime edges)", layering),
        (f"abstract contracts ({abstract_methods} abstract members)", abc_errors),
        (f"type annotations ({annotated} callables)", annotation_errors),
        ("data contracts (52 ARKit names, epoch, ws/rtc models)", contract_errors),
        (f"text encoding ({encoded} files: UTF-8, no BOM, LF)", encoding_errors),
        ("mock engine isolation (no CUDA/TensorRT imports)", engine_errors),
    ]
    failed = False
    for label, errors in checks:
        if errors:
            failed = True
            print(f"[FAIL] {label}")
            for error in errors[:20]:
                print(f"       - {error}")
        else:
            print(f"[PASS] {label}")
    print("PHASE 1 CHECKS " + ("FAILED" if failed else "PASSED"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
