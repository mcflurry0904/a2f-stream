#!/usr/bin/env python
"""AutoDL (or any NVIDIA GPU host) environment self-check.

Verifies everything SPEC.md phase 5 depends on before starting the service with
``ENGINE_TYPE=real``:

* NVIDIA driver / CUDA version (``>= AUTODL_MIN_DRIVER``, default 12.8),
* TensorRT import + version (``>= REAL_ENGINE_MIN_TENSORRT``, default 10.13),
* GPU model, SM compute capability and VRAM,
* ``DATA_DIR`` existence and free space (``>= AUTODL_MIN_FREE_GB``),
* Playwright Chromium availability for pipeline 2,
* the Audio2Face-3D adapter module configured by ``REAL_ENGINE_MODULE``.

Every check is defensive: on a CPU-only laptop this script prints a readable
table and exits non-zero instead of raising. Nothing here imports CUDA at module
level, so it is safe to run anywhere.

Usage::

    python scripts/check_autodl_env.py
    python scripts/check_autodl_env.py --json
    python scripts/check_autodl_env.py --skip playwright
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from configs.settings import Settings, get_settings  # noqa: E402 - path set above
from src.engine.real import (  # noqa: E402 - path set above
    GpuInfo,
    parse_nvidia_smi,
    version_at_least,
)

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    status: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"check": self.name, "status": self.status, "detail": self.detail}


def _run(args: Sequence[str]) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            list(args), capture_output=True, text=True, timeout=60, check=False
        )
    except Exception as exc:  # pragma: no cover - depends on the host
        return 127, str(exc)
    return completed.returncode, (completed.stdout or completed.stderr).strip()


def check_driver(minimum: str) -> CheckResult:
    code, output = _run(
        ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"]
    )
    if code != 0 or not output:
        return CheckResult(
            "nvidia driver", FAIL, f"nvidia-smi unavailable ({output or 'not found'})"
        )
    versions = sorted({line.strip() for line in output.splitlines() if line.strip()})
    driver = versions[0] if versions else "unknown"
    return CheckResult("nvidia driver", PASS, f"{driver} (CUDA >= {minimum} required)")


_CUDA_VERSION = re.compile(r"CUDA[^:\n]*Version:\s*([0-9]+(?:\.[0-9]+)*)")


def check_cuda(minimum: str) -> CheckResult:
    """Compare the CUDA version reported by the driver (not the driver number).

    Driver numbering differs per platform (Windows 6xx vs Linux 5xx), so the
    only portable check is the CUDA runtime version nvidia-smi advertises
    (``CUDA Version`` on Linux, ``CUDA UMD Version`` on newer Windows builds).
    """
    code, output = _run(["nvidia-smi"])
    if code != 0:
        return CheckResult("cuda version", FAIL, "nvidia-smi unavailable")
    match = _CUDA_VERSION.search(output)
    if match is None:
        return CheckResult("cuda version", WARN, "nvidia-smi did not report a CUDA version")
    version = match.group(1)
    if not version_at_least(version, minimum):
        return CheckResult("cuda version", FAIL, f"{version} < required {minimum}")
    return CheckResult("cuda version", PASS, f"{version} (required >= {minimum})")


def check_tensorrt(minimum: str) -> CheckResult:
    try:
        module = importlib.import_module("tensorrt")
    except ImportError as exc:
        return CheckResult(
            "tensorrt", FAIL, f"not installed ({exc}); pip install -r requirements-autodl.txt"
        )
    version = str(getattr(module, "__version__", "")) or "unknown"
    if version == "unknown":
        return CheckResult("tensorrt", WARN, "imported but __version__ is missing")
    if not version_at_least(version, minimum):
        return CheckResult("tensorrt", FAIL, f"{version} < required {minimum}")
    return CheckResult("tensorrt", PASS, f"{version} (required >= {minimum})")


def check_gpus(settings: Settings) -> tuple[CheckResult, GpuInfo | None]:
    code, output = _run(
        [
            "nvidia-smi",
            "--query-gpu=compute_cap,name,memory.total",
            "--format=csv,noheader,nounits",
        ]
    )
    if code != 0:
        return CheckResult("gpu", FAIL, "nvidia-smi could not list devices"), None
    devices = parse_nvidia_smi(output)
    if not devices:
        return CheckResult("gpu", FAIL, f"no GPU with a readable compute_cap ({output[:80]})"), None
    selected = None
    for device in devices:
        if device.index == settings.real_engine_device:
            selected = device
    if selected is None:
        return (
            CheckResult(
                "gpu",
                FAIL,
                f"REAL_ENGINE_DEVICE={settings.real_engine_device} but only "
                f"{len(devices)} device(s) visible",
            ),
            None,
        )
    detail = (
        f"{selected.name} sm={selected.sm_arch} "
        f"({selected.compute_capability}) vram={selected.total_memory_mb} MB"
    )
    status = PASS if selected.total_memory_mb >= 8000 else WARN
    return CheckResult("gpu", status, detail), selected


def check_data_dir(settings: Settings) -> CheckResult:
    directory = settings.data_dir
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return CheckResult("data dir", FAIL, f"cannot create {directory}: {exc}")
    usage = shutil.disk_usage(directory)
    free_gb = usage.free / (1024**3)
    detail = f"{directory} free={free_gb:.1f} GB (required >= {settings.autodl_min_free_gb} GB)"
    if free_gb < settings.autodl_min_free_gb:
        return CheckResult("data dir", FAIL, detail)
    if Path("/root/autodl-tmp").is_dir() and directory.is_relative_to("/root/autodl-tmp"):
        return CheckResult("data dir", PASS, detail + " [autodl data disk]")
    if not Path("/root/autodl-tmp").is_dir():
        return CheckResult(
            "data dir", WARN, detail + " (no /root/autodl-tmp data disk on this host)"
        )
    return CheckResult("data dir", WARN, detail + " (not on the /root/autodl-tmp data disk)")


def _playwright_cache_dir() -> Path:
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        return Path(local) / "ms-playwright" if local else Path.home() / "AppData/Local/ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def check_playwright() -> CheckResult:
    try:
        import playwright  # noqa: F401,PLC0415 - optional dependency probe
    except ImportError:
        return CheckResult("playwright", FAIL, "python package missing; pip install playwright")
    cache = _playwright_cache_dir()
    if not cache.is_dir():
        return CheckResult(
            "playwright", WARN, f"no browser cache at {cache}; run 'python -m playwright install chromium'"
        )
    entries = {entry.name.split("-")[0] for entry in cache.iterdir() if entry.is_dir()}
    if "chromium" not in entries and "chromium_headless_shell" not in entries:
        return CheckResult(
            "playwright", WARN, f"no chromium build in {cache}; run 'python -m playwright install chromium'"
        )
    return CheckResult("playwright", PASS, f"chromium available in {cache}")


def check_adapter(settings: Settings) -> CheckResult:
    module_name = settings.real_engine_module.strip()
    if module_name.startswith("TODO_VERIFY_ON_CLOUD"):
        return CheckResult(
            "a2f adapter",
            WARN,
            f"REAL_ENGINE_MODULE={module_name!r} is a placeholder; point it at the "
            "NVIDIA Audio2Face-3D adapter before ENGINE_TYPE=real can work",
        )
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        return CheckResult("a2f adapter", FAIL, f"cannot import {module_name!r}: {exc}")
    if not callable(getattr(module, settings.real_engine_factory, None)):
        return CheckResult(
            "a2f adapter",
            FAIL,
            f"{module_name}.{settings.real_engine_factory} is missing or not callable",
        )
    return CheckResult(
        "a2f adapter", PASS, f"{module_name}.{settings.real_engine_factory}"
    )


def run_checks(settings: Settings, skip: Iterable[str] = ()) -> list[CheckResult]:
    skipped = {item.strip().lower() for item in skip}
    results: list[CheckResult] = [
        CheckResult(
            "platform",
            PASS,
            f"{platform.system()} {platform.release()} / Python {platform.python_version()}",
        )
    ]
    if "driver" not in skipped:
        results.append(check_driver(settings.autodl_min_cuda))
    if "cuda" not in skipped:
        results.append(check_cuda(settings.autodl_min_cuda))
    if "tensorrt" not in skipped:
        results.append(check_tensorrt(settings.real_engine_min_tensorrt))
    if "gpu" not in skipped:
        gpu_result, _gpu = check_gpus(settings)
        results.append(gpu_result)
    if "data" not in skipped:
        results.append(check_data_dir(settings))
    if "playwright" not in skipped:
        results.append(check_playwright())
    if "adapter" not in skipped:
        results.append(check_adapter(settings))
    return results


def print_table(results: Sequence[CheckResult]) -> None:
    width = max(len(result.name) for result in results) + 2
    print("=== a2f-stream AutoDL environment check ===")
    for result in results:
        print(f"[{result.status}] {result.name.ljust(width)} {result.detail}")
    failures = sum(1 for result in results if result.status == FAIL)
    warnings = sum(1 for result in results if result.status == WARN)
    print("-" * 60)
    print(f"summary: {len(results)} checks, {failures} failed, {warnings} warning(s)")
    print("RESULT: " + ("PASS" if failures == 0 else "FAIL"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine readable output")
    parser.add_argument(
        "--skip",
        action="append",
        default=[],
        help="skip a check (driver|cuda|tensorrt|gpu|data|playwright|adapter)",
    )
    parser.add_argument(
        "--allow-mock",
        action="store_true",
        help="exit 0 even when GPU checks fail (local CI smoke run)",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    results = run_checks(settings, args.skip)
    if args.json:
        print(
            json.dumps(
                {
                    "engine_type": settings.engine_type,
                    "render_backend": settings.render_backend,
                    "data_dir": str(settings.data_dir),
                    "trt_cache_dir": str(settings.trt_cache_dir),
                    "checks": [result.as_dict() for result in results],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print_table(results)
    failures = any(result.status == FAIL for result in results)
    if failures and args.allow_mock:
        return 0
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
