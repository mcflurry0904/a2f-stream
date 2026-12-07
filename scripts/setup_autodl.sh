#!/usr/bin/env bash
# Idempotent AutoDL (Ubuntu + NVIDIA GPU) setup for a2f-stream.
#
#   bash scripts/setup_autodl.sh                     # full setup + env check
#   bash scripts/setup_autodl.sh --skip-browser      # headless renderer stays on MockRenderer
#   bash scripts/setup_autodl.sh --mirror none       # keep the default PyPI index
#
# Every step is safe to re-run: the venv, pip config, data directories and the
# Playwright browser are only created when missing. The script never touches the
# repo's git state and never installs CUDA/TensorRT itself (they ship with the
# AutoDL image; requirements-autodl.txt only pins `tensorrt`).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

VENV_PATH="${REPO_ROOT}/.venv"
DATA_ROOT="/root/autodl-tmp/a2f-stream"
MIRROR="aliyun"
INSTALL_BROWSER=1
RUN_CHECK=1

usage() {
  cat <<'USAGE'
Usage: bash scripts/setup_autodl.sh [options]

  --venv PATH        virtualenv location (default: ./.venv)
  --data-dir PATH    data disk root (default: /root/autodl-tmp/a2f-stream)
  --mirror NAME      pip index presets: aliyun | tsinghua | none (default: aliyun)
  --skip-browser     do not install Playwright Chromium
  --skip-check       do not run scripts/check_autodl_env.py at the end
  -h, --help         show this help
USAGE
}

log() { printf '\n==> %s\n' "$*"; }
warn() { printf '[warn] %s\n' "$*" >&2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --venv) VENV_PATH="$2"; shift 2 ;;
    --data-dir) DATA_ROOT="$2"; shift 2 ;;
    --mirror) MIRROR="$2"; shift 2 ;;
    --skip-browser) INSTALL_BROWSER=0; shift ;;
    --skip-check) RUN_CHECK=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) warn "unknown option: $1"; usage; exit 2 ;;
  esac
done

PYTHON_BIN="${PYTHON_BIN:-python3}"

log "checking python ($PYTHON_BIN)"
command -v "$PYTHON_BIN" >/dev/null 2>&1 || {
  warn "python3 not found; AutoDL images ship Python 3.10+ by default"
  exit 1
}
"$PYTHON_BIN" - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit(f"Python >= 3.11 required, found {sys.version.split()[0]}")
print("python", sys.version.split()[0], "ok")
PY

if [[ ! -f "$VENV_PATH/bin/activate" ]]; then
  log "creating virtualenv at $VENV_PATH"
  "$PYTHON_BIN" -m venv "$VENV_PATH"
else
  log "reusing existing virtualenv at $VENV_PATH"
fi
# shellcheck disable=SC1091
source "$VENV_PATH/bin/activate"

log "pip index configuration (mirror=$MIRROR)"
case "$MIRROR" in
  aliyun)
    pip config set global.index-url https://mirrors.aliyun.com/pypi/simple/ >/dev/null
    pip config set global.trusted-host mirrors.aliyun.com >/dev/null
    ;;
  tsinghua)
    pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple >/dev/null
    pip config set global.trusted-host pypi.tuna.tsinghua.edu.cn >/dev/null
    ;;
  none)
    log "keeping the default PyPI index"
    ;;
  *)
    warn "unknown mirror: $MIRROR"; exit 2 ;;
esac

log "upgrading pip / wheel / setuptools"
python -m pip install --upgrade pip wheel setuptools >/dev/null

log "installing requirements-autodl.txt (includes TensorRT)"
python -m pip install -r requirements-autodl.txt

log "preparing the AutoDL data disk at $DATA_ROOT"
mkdir -p "$DATA_ROOT"/{models,trt_cache,logs}
# Model files live on the big disk; the repo only keeps the demo asset.
if [[ -f "$REPO_ROOT/assets/models/arkit_demo.glb" && ! -f "$DATA_ROOT/models/arkit_demo.glb" ]]; then
  cp "$REPO_ROOT/assets/models/arkit_demo.glb" "$DATA_ROOT/models/"
  echo "copied demo model to $DATA_ROOT/models"
fi

if [[ "$INSTALL_BROWSER" -eq 1 ]]; then
  log "installing Playwright Chromium (pipeline 2 acceptance path)"
  python -m playwright install chromium
  if command -v apt-get >/dev/null 2>&1 && [[ "$(id -u)" -eq 0 ]]; then
    # --with-deps needs root; skip silently when unavailable.
    python -m playwright install-deps chromium >/dev/null 2>&1 \
      && echo "chromium system dependencies installed" \
      || warn "playwright install-deps failed; install the libs manually if Chromium cannot start"
  fi
else
  log "skipping Playwright Chromium (RENDER_BACKEND=mock only)"
fi

if [[ ! -f "$REPO_ROOT/.env" ]]; then
  log "creating .env from .env.example (AutoDL defaults)"
  cp "$REPO_ROOT/.env.example" "$REPO_ROOT/.env"
  {
    echo ""
    echo "# --- AutoDL overrides written by scripts/setup_autodl.sh ---"
    echo "DATA_DIR=$DATA_ROOT"
    echo "RENDER_BACKEND=browser"
    echo "MODEL_SEARCH_PATHS=$DATA_ROOT/models"
  } >> "$REPO_ROOT/.env"
else
  log "keeping existing .env (not overwritten)"
fi

if [[ "$RUN_CHECK" -eq 1 ]]; then
  log "running the environment self-check"
  python scripts/check_autodl_env.py || {
    warn "environment check reported failures; fix them before ENGINE_TYPE=real"
    exit 1
  }
fi

log "done"
cat <<EOF

Next steps:
  1. download the v3.0 weights: huggingface-cli download nvidia/Audio2Face-3D-v3.0 --local-dir <data>/models/a2f-3d-v3.0
  2. set ENGINE_TYPE=real and REAL_ENGINE_MODEL_PATH=<data>/models/a2f-3d-v3.0/network.onnx in .env
     (REAL_ENGINE_MODULE/REAL_ENGINE_FACTORY already point at src.engine.adapters.a2f_trt)
  3. optional: pre-build the plan  python scripts/build_a2f_trt.py
  4. start the service:   python -m src.main
  5. verify pipelines:    python tests/test_stream_client.py --engine real
                          python tests/test_headless_pipeline.py --url ws://127.0.0.1:6006
EOF
