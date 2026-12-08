#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export TMPDIR="$HOME/Library/Application Support/MeetingScribe/tmp"
mkdir -p "$TMPDIR"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SERVER_DIR="$ROOT_DIR/server"

if [ ! -d "$SERVER_DIR/.venv" ]; then
  echo "正在初始化 Python 3.12 虚拟环境并安装依赖..."
  (cd "$SERVER_DIR" && uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]" -i https://pypi.tuna.tsinghua.edu.cn/simple)
fi

cd "$SERVER_DIR"
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8765}"
