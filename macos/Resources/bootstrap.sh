#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

SERVER_DIR="$(cd "$(dirname "$0")" && pwd)"
RESOURCES_DIR="$(dirname "$SERVER_DIR")"
WEB_DIR="$RESOURCES_DIR/web"
UV_BIN="$RESOURCES_DIR/bin/uv"
REQ_FILE="$SERVER_DIR/requirements.txt"

APP_SUPPORT="$HOME/Library/Application Support/MeetingScribe"
RUNTIME_DIR="$APP_SUPPORT/runtime"
VENV_DIR="$RUNTIME_DIR/.venv"
DEPS_STAMP="$RUNTIME_DIR/.deps_sha256"

export TMPDIR="$APP_SUPPORT/tmp"
export UV_PYTHON_INSTALL_DIR="$RUNTIME_DIR/python"
export UV_CACHE_DIR="$RUNTIME_DIR/uv-cache"
export UV_HTTP_TIMEOUT="30"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPYCACHEPREFIX="$RUNTIME_DIR/pycache"
export MEETING_SCRIBE_WEB_DIR="$WEB_DIR"
export PYTHONPATH="$SERVER_DIR${PYTHONPATH:+:$PYTHONPATH}"

mkdir -p "$TMPDIR" "$RUNTIME_DIR" "$UV_PYTHON_INSTALL_DIR" "$PYTHONPYCACHEPREFIX"

CHILD_PID=""
cleanup_child() {
  if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -TERM "$CHILD_PID" 2>/dev/null || true
    sleep 0.2
    kill -KILL "$CHILD_PID" 2>/dev/null || true
  fi
  exit 143
}
trap cleanup_child TERM INT

run_step() {
  "$@" &
  CHILD_PID=$!
  local rc=0
  wait "$CHILD_PID" || rc=$?
  CHILD_PID=""
  return "$rc"
}

emit_progress() {
  printf 'MS_SETUP_PROGRESS|%s|%s\n' "$1" "$2"
}

if [ ! -x "$UV_BIN" ]; then
  if command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
  else
    echo "ERROR: 内置运行时引导程序 uv 缺失：$UV_BIN" >&2
    exit 1
  fi
fi

if [ ! -f "$REQ_FILE" ]; then
  echo "ERROR: 缺少依赖清单文件：$REQ_FILE" >&2
  exit 1
fi

CUR_HASH="$(shasum -a 256 "$REQ_FILE" | awk '{print $1}')"
INSTALLED_HASH=""
if [ -f "$DEPS_STAMP" ]; then
  INSTALLED_HASH="$(cat "$DEPS_STAMP" 2>/dev/null || true)"
fi

if [ ! -x "$VENV_DIR/bin/uvicorn" ] || [ "$INSTALLED_HASH" != "$CUR_HASH" ]; then
  emit_progress 12 "首次运行正在初始化独立 Python 3.12 运行环境（无需配置系统环境）..."
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    if ! run_step "$UV_BIN" venv --python 3.12 "$VENV_DIR"; then
      emit_progress 22 "正在切换加速镜像获取 Python 3.12 运行时..."
      UV_PYTHON_INSTALL_MIRROR="https://ghfast.top/https://github.com/astral-sh/python-build-standalone/releases/download" \
        run_step "$UV_BIN" venv --python 3.12 "$VENV_DIR"
    fi
  fi

  emit_progress 38 "正在安装本地 MLX Whisper 语音转写引擎（约 30-90 秒，仅首次或依赖升级时需要）..."
  if ! run_step "$UV_BIN" pip install --python "$VENV_DIR/bin/python" -r "$REQ_FILE" \
      -i "https://pypi.tuna.tsinghua.edu.cn/simple"; then
    emit_progress 52 "正在切换阿里云镜像安装本地语音转写引擎..."
    if ! run_step "$UV_BIN" pip install --python "$VENV_DIR/bin/python" -r "$REQ_FILE" \
        -i "https://mirrors.aliyun.com/pypi/simple/"; then
      emit_progress 64 "正在尝试 PyPI 官方源安装本地语音转写引擎..."
      run_step "$UV_BIN" pip install --python "$VENV_DIR/bin/python" -r "$REQ_FILE"
    fi
  fi

  printf '%s' "$CUR_HASH" > "$DEPS_STAMP"
  rm -rf "$UV_CACHE_DIR" || true
  emit_progress 88 "本地 AI 语音引擎安装完成，正在启动服务..."
else
  emit_progress 80 "正在唤醒本地 MLX Whisper 转写分析引擎..."
fi

trap - TERM INT
cd "$RUNTIME_DIR"
exec "$VENV_DIR/bin/python" -B -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8765}"
