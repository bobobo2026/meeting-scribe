#!/usr/bin/env bash
set -euo pipefail

APP_NAME="腾讯会议纪要助手"
FEED_URL="${MEETING_SCRIBE_UPDATE_FEED_URL:-https://spacebit.cn/meeting-scribe/releases/latest.json}"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "❌ 仅支持 macOS 系统。" >&2
  exit 1
fi

if [ "$(uname -m)" != "arm64" ]; then
  echo "❌ 当前版本需要 Apple Silicon (M1/M2/M3/M4) Mac 及 macOS 14.2+。" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d /tmp/meeting_scribe_install.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "1/4 获取最新版本信息..."
MANIFEST_FILE="$TMP_DIR/latest.json"
curl -fsSL "$FEED_URL" -o "$MANIFEST_FILE"

eval "$(python3 - "$MANIFEST_FILE" << 'PY_PARSE'
import json, shlex, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
print(f"VERSION={shlex.quote(str(data['version']))}")
print(f"DOWNLOAD_URL={shlex.quote(str(data['downloadUrl']))}")
print(f"EXPECTED_SHA={shlex.quote(str(data.get('sha256') or ''))}")
PY_PARSE
)"

echo "2/4 下载 ${APP_NAME} v${VERSION}..."
ZIP_FILE="$TMP_DIR/app.zip"
curl -fL --progress-bar "$DOWNLOAD_URL" -o "$ZIP_FILE"

if [ -n "$EXPECTED_SHA" ]; then
  echo "3/4 校验安装包完整性 (SHA-256)..."
  ACTUAL_SHA="$(shasum -a 256 "$ZIP_FILE" | awk '{print $1}')"
  if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then
    echo "❌ SHA-256 校验不匹配！期望 $EXPECTED_SHA，实际 $ACTUAL_SHA" >&2
    exit 1
  fi
fi

UNPACK_DIR="$TMP_DIR/unpacked"
mkdir -p "$UNPACK_DIR"
ditto -xk "$ZIP_FILE" "$UNPACK_DIR"

SRC_APP="$UNPACK_DIR/${APP_NAME}.app"
if [ ! -d "$SRC_APP" ]; then
  SRC_APP="$(find "$UNPACK_DIR" -maxdepth 2 -name '*.app' -type d | head -n 1 || true)"
fi
if [ -z "$SRC_APP" ] || [ ! -d "$SRC_APP" ]; then
  echo "❌ 解压后未找到 .app 应用。" >&2
  exit 1
fi

if [ -w "/Applications" ]; then
  TARGET_DIR="/Applications"
else
  TARGET_DIR="$HOME/Applications"
  mkdir -p "$TARGET_DIR"
fi
TARGET_APP="${TARGET_DIR}/${APP_NAME}.app"

echo "4/4 安装到 ${TARGET_APP}..."
pkill -TERM -f "${APP_NAME}.app/Contents/MacOS/MeetingScribe" 2>/dev/null || true
sleep 0.6 || true
rm -rf "$TARGET_APP"
ditto "$SRC_APP" "$TARGET_APP"
xattr -dr com.apple.quarantine "$TARGET_APP" 2>/dev/null || true

echo "✅ 安装完成！正在打开 ${APP_NAME} v${VERSION}..."
open "$TARGET_APP"
