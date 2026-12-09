#!/usr/bin/env bash
# ClusterPilot Universal Worker Environment Bootstrap
# Works even on bare hosts/containers WITHOUT pre-installed python3, pip, or root privileges:
#   1. Detects existing system / Conda / local standalone Python 3.
#   2. If missing & root/sudo: installs python3 + pip via apt-get / dnf / yum / apk / zypper / pacman.
#   3. If missing & NON-ROOT: auto-downloads standalone Python+pip into user-space via:
#      - Strategy A: static `uv` binary (`uv python install 3.11` + `uv venv --seed`)
#      - Strategy B: Miniconda user-space installer (Tsinghua mirror -> Anaconda official fallback)
#   4. Ensures `pip` is available (`ensurepip` -> `get-pip.py` with PyPA + Aliyun mirror fallback).
#   5. Verifies CUDA Driver API (`libcuda.so.1`) for zero-PyTorch PTX GPU occupancy.
set -uo pipefail

OCC_DIR="${1:-$HOME/clusterpilot_tasks/_occupier}"
mkdir -p "$OCC_DIR/bin"

PY_ENV_DIR="$OCC_DIR/py_env"
UV_BIN="$OCC_DIR/bin/uv"
GET_PIP="$OCC_DIR/get-pip.py"

log() { echo "[bootstrap] $*"; }

download_url() {
  local url="$1"
  local dest="$2"
  local max_t="${3:-20}"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 6 --max-time "$max_t" "$url" -o "$dest" && return 0
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -q --tries=1 --timeout=8 "$url" -O "$dest" && return 0
  fi
  return 1
}

find_python3() {
  local fallback=""
  for cand in \
    "$PY_ENV_DIR/bin/python3" \
    "$PY_ENV_DIR/bin/python" \
    "$(command -v python3 2>/dev/null || true)" \
    "$(command -v python 2>/dev/null || true)" \
    "${CONDA_PREFIX:-}/bin/python3" \
    "/opt/conda/bin/python3" \
    "/usr/local/bin/python3" \
    "$HOME/miniconda3/bin/python3" \
    "$HOME/anaconda3/bin/python3" \
    "$HOME/miniforge3/bin/python3" \
    "$OCC_DIR/.venv/bin/python"
  do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
      if "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3, 7) else 1)" >/dev/null 2>&1; then
        if "$cand" -m pip --version >/dev/null 2>&1; then
          echo "$cand"
          return 0
        fi
        [ -z "$fallback" ] && fallback="$cand"
      fi
    fi
  done
  if [ -n "$fallback" ]; then
    echo "$fallback"
    return 0
  fi
  return 1
}

PY_BIN="$(find_python3 || true)"

# Tier 1: Install via OS package manager if root or passwordless sudo
if [ -z "$PY_BIN" ]; then
  SUDO=""
  if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    SUDO="sudo"
  fi
  if [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; then
    log "Python 3 not found; attempting OS package manager install..."
    if command -v apt-get >/dev/null 2>&1; then
      $SUDO apt-get update -qq && $SUDO apt-get install -y -qq python3 python3-pip python3-venv curl unzip ca-certificates || true
    elif command -v dnf >/dev/null 2>&1; then
      $SUDO dnf install -y -q python3 python3-pip curl unzip ca-certificates || true
    elif command -v yum >/dev/null 2>&1; then
      $SUDO yum install -y -q python3 python3-pip curl unzip ca-certificates || true
    elif command -v apk >/dev/null 2>&1; then
      $SUDO apk add --no-cache python3 py3-pip curl unzip ca-certificates || true
    elif command -v zypper >/dev/null 2>&1; then
      $SUDO zypper --non-interactive install python3 python3-pip curl unzip || true
    elif command -v pacman >/dev/null 2>&1; then
      $SUDO pacman -Sy --noconfirm python python-pip curl unzip || true
    fi
    PY_BIN="$(find_python3 || true)"
  fi
fi

# Tier 2: Non-root user-space standalone Python via static `uv` binary
if [ -z "$PY_BIN" ]; then
  log "No system Python 3 available; provisioning standalone user-space Python via uv..."
  if [ ! -x "$UV_BIN" ]; then
    if command -v uv >/dev/null 2>&1; then
      UV_BIN="$(command -v uv)"
    elif command -v curl >/dev/null 2>&1; then
      curl -fsSL --connect-timeout 15 https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$OCC_DIR/bin" sh >/dev/null 2>&1 || true
    elif command -v wget >/dev/null 2>&1; then
      wget -qO- --timeout=15 https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$OCC_DIR/bin" sh >/dev/null 2>&1 || true
    fi
  fi
  if [ -x "$UV_BIN" ]; then
    export UV_PYTHON_INSTALL_DIR="$OCC_DIR/uv_python"
    "$UV_BIN" python install 3.11 >/dev/null 2>&1 || true
    rm -rf "$PY_ENV_DIR"
    "$UV_BIN" venv "$PY_ENV_DIR" --python 3.11 --seed >/dev/null 2>&1 || true
    PY_BIN="$(find_python3 || true)"
  fi
fi

# Tier 3: Non-root user-space standalone Python via Miniconda (Tsinghua mirror + official fallback)
if [ -z "$PY_BIN" ]; then
  ARCH="$(uname -m 2>/dev/null || echo x86_64)"
  case "$ARCH" in
    x86_64|amd64) MC_ARCH="x86_64" ;;
    aarch64|arm64) MC_ARCH="aarch64" ;;
    *) MC_ARCH="" ;;
  esac
  if [ -n "$MC_ARCH" ]; then
    log "Provisioning user-space Python via Miniconda ($MC_ARCH)..."
    MC_SH="$OCC_DIR/miniconda.sh"
    if download_url "https://mirrors.tuna.tsinghua.edu.cn/anaconda/miniconda/Miniconda3-latest-Linux-${MC_ARCH}.sh" "$MC_SH" 180 || \
       download_url "https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-${MC_ARCH}.sh" "$MC_SH" 180; then
      rm -rf "$PY_ENV_DIR"
      bash "$MC_SH" -b -p "$PY_ENV_DIR" >/dev/null 2>&1 || true
      rm -f "$MC_SH"
      PY_BIN="$(find_python3 || true)"
    fi
  fi
fi

if [ -z "$PY_BIN" ]; then
  log "ERROR: 客机无 Python 3 且无法联网下载独立运行时（请检查客机外网/镜像连通性或安装 python3）。"
  exit 1
fi

log "Python ready: $PY_BIN ($("$PY_BIN" --version 2>&1))"

# Ensure pip is available for training tasks & utilities (non-fatal if offline, since occupy_worker uses stdlib only)
if ! "$PY_BIN" -m pip --version >/dev/null 2>&1; then
  log "pip missing on $PY_BIN; bootstrapping pip..."
  "$PY_BIN" -m ensurepip --upgrade >/dev/null 2>&1 || {
    if download_url "https://bootstrap.pypa.io/get-pip.py" "$GET_PIP" 12 || \
       download_url "https://mirrors.aliyun.com/pypi/get-pip.py" "$GET_PIP" 12; then
      "$PY_BIN" "$GET_PIP" --user --no-warn-script-location >/dev/null 2>&1 || \
      "$PY_BIN" "$GET_PIP" --no-warn-script-location >/dev/null 2>&1 || true
      rm -f "$GET_PIP"
    fi
  }
fi

if "$PY_BIN" -m pip --version >/dev/null 2>&1; then
  log "pip ready: $("$PY_BIN" -m pip --version 2>&1)"
else
  log "NOTE: pip 未安装（客机可能离线），零依赖监控与空闲占用仍可正常运行。"
fi

# Check NVIDIA GPU Driver + libcuda.so.1
if command -v nvidia-smi >/dev/null 2>&1; then
  GPU_COUNT="$(nvidia-smi --query-gpu=index --format=csv,noheader 2>/dev/null | wc -l | tr -d ' ')"
  log "NVIDIA GPU detected: ${GPU_COUNT} GPU(s)"
  if "$PY_BIN" -c "import ctypes; ctypes.CDLL('libcuda.so.1'); print('LIBCUDA_OK')" 2>/dev/null | grep -q LIBCUDA_OK; then
    log "CUDA Driver API (libcuda.so.1) ready — zero-dependency PTX GPU burner supported!"
  else
    log "WARN: nvidia-smi found but libcuda.so.1 failed to load."
  fi
else
  log "No NVIDIA GPU detected; CPU/RAM monitoring and occupancy ready."
fi

echo "CLUSTERPILOT_PYTHON=$PY_BIN"
exit 0
