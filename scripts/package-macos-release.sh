#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="腾讯会议纪要助手"
APP_VERSION="${APP_VERSION:-$(tr -d '[:space:]' < "$ROOT_DIR/macos/VERSION" 2>/dev/null || echo "0.3.0")}"
if [ -z "${APP_BUILD:-}" ]; then
  IFS='.' read -r v_maj v_min v_pat _ <<< "${APP_VERSION#v}"
  v_maj="${v_maj:-0}"
  v_min="${v_min:-0}"
  v_pat="${v_pat:-0}"
  APP_BUILD=$((10#$v_maj * 10000 + 10#$v_min * 100 + 10#$v_pat))
fi

UPDATE_REPO="${UPDATE_REPO:-bobobo2026/meeting-scribe}"
RELEASE_NOTES="${RELEASE_NOTES:-• 打开 1 秒直进云端托管工作台，界面与 AI 纪要能力实时同步
• 内置一键引导安装本机免费 MLX Whisper 引擎与国内加速下载模型（永久 0 费用离线转写）
• 默认内置云端 DeepSeek 深度会议纪要（免配 API Key 开箱即用）
• 国内阿里云高速更新通道（spacebit.cn），应用内一键几秒完成热升级}"
SKIP_BUILD="${SKIP_BUILD:-0}"

if [ "$SKIP_BUILD" != "1" ]; then
  APP_VERSION="$APP_VERSION" APP_BUILD="$APP_BUILD" UPDATE_REPO="$UPDATE_REPO" \
    bash "$ROOT_DIR/scripts/build-macos-app.sh"
fi

APP_BUNDLE="$ROOT_DIR/macos/build/$APP_NAME.app"
if [ ! -d "$APP_BUNDLE" ]; then
  echo "❌ 未找到已构建的应用：$APP_BUNDLE" >&2
  exit 1
fi

OUT_DIR="$ROOT_DIR/dist/releases/v${APP_VERSION}"
rm -rf "$OUT_DIR"
mkdir -p "$OUT_DIR"

ZIP_NAME="MeetingScribe-v${APP_VERSION}-macos-arm64.zip"
DMG_NAME="MeetingScribe-v${APP_VERSION}-macos-arm64.dmg"
ZIP_PATH="$OUT_DIR/$ZIP_NAME"
DMG_PATH="$OUT_DIR/$DMG_NAME"
MANIFEST_PATH="$OUT_DIR/latest.json"

echo "1/3 生成应用内自动更新压缩包 ($ZIP_NAME)..."
ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" "$ZIP_PATH"

echo "2/3 生成可分发磁盘映像 ($DMG_NAME)..."
DMG_STAGE="$OUT_DIR/_dmg_stage"
rm -rf "$DMG_STAGE"
mkdir -p "$DMG_STAGE"
ditto "$APP_BUNDLE" "$DMG_STAGE/$APP_NAME.app"
ln -s /Applications "$DMG_STAGE/Applications"

cat > "$DMG_STAGE/首次打开说明.txt" << EOF
腾讯会议纪要助手 v${APP_VERSION}（Apple Silicon M1/M2/M3/M4 · macOS 14.2+）
================================================================

【安装方法】
1. 将「腾讯会议纪要助手.app」拖入右侧「Applications（应用程序）」文件夹。
2. 首次打开如遇 macOS 提示「无法验证开发者」或「已损坏」：
   - 方式 A：在「系统设置 → 隐私与安全性」底部点击「仍要打开」。
   - 方式 B：打开「终端」粘贴并回车执行一行命令即可永久放行：
     xattr -dr com.apple.quarantine "/Applications/腾讯会议纪要助手.app"

【首次运行说明】
- 打开应用 1 秒即可进入工作台并开始双轨录制腾讯会议，无需配置 API Key。
- 首次使用可点击界面顶部「一键安装本机免费 Whisper」，通过国内镜像自动安装免费语音转写引擎与模型（仅首次需要，完成后永久免费离线转写）。
- 后续界面与纪要总结优化将自动实时同步；客户端新版本点「检查更新 → 立即更新并重启」即可几秒热升级！
EOF

hdiutil create \
  -volname "${APP_NAME} v${APP_VERSION}" \
  -srcfolder "$DMG_STAGE" \
  -ov -format UDZO \
  "$DMG_PATH" >/dev/null
rm -rf "$DMG_STAGE"

echo "3/3 生成 SHA-256 校验清单与自动更新 manifest (latest.json)..."
ZIP_SHA="$(shasum -a 256 "$ZIP_PATH" | awk '{print $1}')"
DMG_SHA="$(shasum -a 256 "$DMG_PATH" | awk '{print $1}')"
ZIP_SIZE="$(stat -f%z "$ZIP_PATH")"
DMG_SIZE="$(stat -f%z "$DMG_PATH")"
PUB_DATE="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
DOWNLOAD_BASE="${DOWNLOAD_BASE:-https://spacebit.cn/meeting-scribe/releases}"

PY_BIN="$ROOT_DIR/server/.venv/bin/python"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="$(command -v python3)"
fi

"$PY_BIN" - "$MANIFEST_PATH" "$APP_VERSION" "$APP_BUILD" "$PUB_DATE" "$RELEASE_NOTES" \
  "${DOWNLOAD_BASE}/${ZIP_NAME}" "$ZIP_SHA" "$ZIP_SIZE" \
  "${DOWNLOAD_BASE}/${DMG_NAME}" "$DMG_SHA" "$DMG_SIZE" << 'PY_MANIFEST'
import json, sys
from pathlib import Path

(
    out_path, ver, build, pub_date, notes,
    zip_url, zip_sha, zip_size,
    dmg_url, dmg_sha, dmg_size,
) = sys.argv[1:12]

payload = {
    "version": ver,
    "build": int(build),
    "pubDate": pub_date,
    "minMacOS": "14.2",
    "notes": notes,
    "downloadUrl": zip_url,
    "mirrorUrls": [],
    "sha256": zip_sha,
    "sizeBytes": int(zip_size),
    "dmgUrl": dmg_url,
    "dmgSha256": dmg_sha,
    "dmgSizeBytes": int(dmg_size),
}
Path(out_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY_MANIFEST

cat > "$OUT_DIR/SHA256SUMS.txt" << EOF
${ZIP_SHA}  ${ZIP_NAME}
${DMG_SHA}  ${DMG_NAME}
EOF
cp "$ROOT_DIR/scripts/install-macos.sh" "$OUT_DIR/install.sh"
chmod +x "$OUT_DIR/install.sh"

echo ""
echo "✅ 分发包生成完成：$OUT_DIR"
ls -lh "$ZIP_PATH" "$DMG_PATH" "$MANIFEST_PATH"
echo "ZIP SHA-256: $ZIP_SHA"
echo "DMG SHA-256: $DMG_SHA"
