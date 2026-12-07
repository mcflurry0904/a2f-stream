#!/usr/bin/env python3
"""Build an SM-specific TensorRT plan for NVIDIA Audio2Face-3D v3.0.

The Hugging Face ``nvidia/Audio2Face-3D-v3.0`` bundle ships ``network.onnx``
(and expects the SDK to produce ``network.trt``).  This script builds the plan
directly with the TensorRT Python API so the repository does not need the C++
SDK toolchain.

Usage::

    python scripts/build_a2f_trt.py \
        --onnx /root/autodl-tmp/a2f-stream/models/a2f-3d-v3.0/network.onnx \
        --out  /root/autodl-tmp/a2f-stream/trt_cache/network_fp16_sm89.engine

The output name matches ``src.engine.real.engine_cache_path`` (``<stem>_<precision>_sm<arch>.engine``).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path


def _sm_arch() -> str:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.splitlines()[0].strip()
        major, minor = out.split(".")
        return f"sm{major}{minor}"
    except Exception:  # pragma: no cover - no GPU on the host
        return "sm89"


def build(onnx_path: Path, out_path: Path, precision: str, max_batch: int) -> float:
    import tensorrt as trt  # local import: CPU-only hosts must not need it

    logger = trt.Logger(trt.Logger.INFO)
    builder = trt.Builder(logger)
    network = builder.create_network(
        1 << int(trt.NetworkDefinitionCreationFlag.EXPLICIT_BATCH)
    )
    parser = trt.OnnxParser(network, logger)
    print(f"[build] parsing {onnx_path} ...", flush=True)
    started = time.perf_counter()
    if not parser.parse_from_file(str(onnx_path)):
        for index in range(parser.num_errors):
            print(f"[build] parser error: {parser.get_error(index)}", file=sys.stderr)
        raise SystemExit("ONNX parse failed")
    print(f"[build] parsed in {time.perf_counter() - started:.1f}s", flush=True)

    config = builder.create_builder_config()
    config.set_memory_pool_limit(trt.MemoryPoolType.WORKSPACE, 8 << 30)
    if precision == "fp16":
        if not builder.platform_has_fast_fp16:
            print("[build] warning: platform reports no fast FP16", flush=True)
        config.set_flag(trt.BuilderFlag.FP16)
    elif precision == "bf16":
        config.set_flag(trt.BuilderFlag.BF16)

    profile = builder.create_optimization_profile()
    for index in range(network.num_inputs):
        tensor = network.get_input(index)
        shape = list(tensor.shape)
        # Replace every dynamic dimension with the requested batch size.
        concrete = [max_batch if dim < 0 else int(dim) for dim in shape]
        print(f"[build] input {tensor.name}: {shape} -> {concrete}", flush=True)
        profile.set_shape(tensor.name, concrete, concrete, concrete)
    config.add_optimization_profile(profile)

    print(f"[build] building {precision} plan (this can take minutes) ...", flush=True)
    started = time.perf_counter()
    serialized = builder.build_serialized_network(network, config)
    if serialized is None:
        raise SystemExit("TensorRT build failed (see log above)")
    elapsed = time.perf_counter() - started
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(serialized)
    print(
        f"[build] wrote {out_path} ({out_path.stat().st_size / 1e6:.1f} MB) "
        f"in {elapsed:.1f}s",
        flush=True,
    )
    return elapsed


def _default_onnx() -> Path:
    configured = os.environ.get("REAL_ENGINE_MODEL_PATH", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return path if path.suffix.lower() == ".onnx" else path / "network.onnx"
    return Path("/root/autodl-tmp/a2f-stream/models/a2f-3d-v3.0/network.onnx")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--onnx", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--precision", choices=("fp32", "fp16", "bf16"), default="fp16")
    parser.add_argument("--max-batch", type=int, default=1)
    parser.add_argument("--force", action="store_true", help="rebuild even if the plan exists")
    args = parser.parse_args()

    onnx = args.onnx or _default_onnx()
    out = args.out
    if out is None:
        data_dir = Path(os.environ.get("DATA_DIR", str(Path.cwd() / ".local_data")))
        out = (
            data_dir
            / "trt_cache"
            / f"{onnx.stem}_{args.precision}_{_sm_arch()}.engine"
        )
    if out.exists() and not args.force:
        print(f"[build] {out} already exists (use --force to rebuild)")
        return 0
    build(onnx, out, args.precision, args.max_batch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
