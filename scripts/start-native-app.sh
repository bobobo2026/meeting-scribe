#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="腾讯会议纪要助手"
INSTALL_APP="$HOME/Applications/$APP_NAME.app"
LOG_DIR="$HOME/Library/Logs/MeetingScribe"
LOG_FILE="$LOG_DIR/server.log"

if [ ! -d "$INSTALL_APP" ]; then
  echo "未检测到已安装的应用，正在首次构建 $APP_NAME.app..."
  bash "$ROOT_DIR/scripts/build-macos-app.sh"
fi

is_native_engine_ready() {
  local resp
  resp="$(curl -sS --max-time 2 http://127.0.0.1:8765/health 2>/dev/null || true)"
  echo "$resp" | grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"' && echo "$resp" | grep -Eq '"nativeSupport"[[:space:]]*:[[:space:]]*true'
}

# Stop any running App instance first so it can cleanly tear down its owned engine
if pgrep -f "$APP_NAME.app/Contents/MacOS/MeetingScribe" >/dev/null 2>&1; then
  pkill -TERM -f "$APP_NAME.app/Contents/MacOS/MeetingScribe" 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! pgrep -f "$APP_NAME.app/Contents/MacOS/MeetingScribe" >/dev/null 2>&1; then
      break
    fi
    sleep 0.15
  done
fi

# Stop any leftover standalone 8765 listener so the App owns the engine lifecycle cleanly
OLD_PIDS="$(lsof -tiTCP:8765 -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$OLD_PIDS" ]; then
  echo "发现旧的 8765 监听进程 ($OLD_PIDS)，正在释放以便由原生 App 统一托管生命周期..."
  for pid in $OLD_PIDS; do
    kill "$pid" 2>/dev/null || true
  done
  for _ in $(seq 1 20); do
    if ! lsof -tiTCP:8765 -sTCP:LISTEN >/dev/null 2>&1; then
      break
    fi
    sleep 0.15
  done
fi

mkdir -p "$LOG_DIR"
open "$INSTALL_APP"
echo "🚀 正在启动：${INSTALL_APP}（由 App 托管本地引擎，关闭窗口或退出时自动彻底清理进程）"

ready=0
for _ in $(seq 1 60); do
  if is_native_engine_ready; then
    ready=1
    break
  fi
  sleep 0.5
done

if [ "$ready" -ne 1 ]; then
  echo "❌ 本地转写引擎未能按时就绪，请检查日志：$LOG_FILE"
  tail -n 30 "$LOG_FILE" || true
  exit 1
fi

echo "✅ 原生 App 与本地 MLX Whisper 引擎已就绪。"
