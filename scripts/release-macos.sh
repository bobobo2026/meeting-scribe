#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
UPDATE_REPO="${UPDATE_REPO:-bobobo2026/meeting-scribe}"

usage() {
  cat << 'EOF'
用法：
  ./scripts/release-macos.sh <版本号> [更新说明] [--publish] [--skip-tests]

示例：
  # 仅在本地打包 .dmg + .zip + latest.json（不上传）
  ./scripts/release-macos.sh 0.3.1 "• 修复音频回声问题\n• 优化纪要总结质量"

  # 打包并一键发布到 GitHub Releases（所有已安装用户的 Mac App 立即收到更新推送）
  ./scripts/release-macos.sh 0.3.1 "• 优化会议总结与性能" --publish
EOF
}

if [ $# -lt 1 ] || [ "$1" = "-h" ] || [ "$1" = "--help" ]; then
  usage
  exit 0
fi

RAW_VER="$1"
shift
APP_VERSION="${RAW_VER#v}"
RELEASE_NOTES=""
PUBLISH=0
SKIP_TESTS=0

while [ $# -gt 0 ]; do
  case "$1" in
    --publish)
      PUBLISH=1
      ;;
    --skip-tests)
      SKIP_TESTS=1
      ;;
    *)
      if [ -z "$RELEASE_NOTES" ]; then
        RELEASE_NOTES="$1"
      fi
      ;;
  esac
  shift
done

if [ -z "$RELEASE_NOTES" ]; then
  RELEASE_NOTES="• 腾讯会议纪要助手 v${APP_VERSION} 例行优化与稳定性提升"
fi

# Expand literal \n in notes if provided on CLI
RELEASE_NOTES="$(printf '%b' "$RELEASE_NOTES")"

echo "📌 更新版本号：macos/VERSION -> ${APP_VERSION}"
printf '%s\n' "$APP_VERSION" > "$ROOT_DIR/macos/VERSION"

if [ "$SKIP_TESTS" != "1" ]; then
  echo "🧪 运行前后端单元测试..."
  (cd "$ROOT_DIR" && pnpm run typecheck && pnpm test && ./scripts/test-server.sh)
fi

echo "📦 构建自包含 App 并打包分发产物..."
APP_VERSION="$APP_VERSION" UPDATE_REPO="$UPDATE_REPO" RELEASE_NOTES="$RELEASE_NOTES" \
  bash "$ROOT_DIR/scripts/package-macos-release.sh"

OUT_DIR="$ROOT_DIR/dist/releases/v${APP_VERSION}"
ZIP_PATH="$OUT_DIR/MeetingScribe-v${APP_VERSION}-macos-arm64.zip"
DMG_PATH="$OUT_DIR/MeetingScribe-v${APP_VERSION}-macos-arm64.dmg"
MANIFEST_PATH="$OUT_DIR/latest.json"
SUMS_PATH="$OUT_DIR/SHA256SUMS.txt"

"$ROOT_DIR/macos/build/腾讯会议纪要助手.app/Contents/MacOS/MeetingScribe" --self-test

if [ "$PUBLISH" -eq 1 ]; then
  TAG="v${APP_VERSION}"
  echo "🚀 正在发布 ${TAG} 到 GitHub Releases (${UPDATE_REPO})..."
  if ! gh auth status >/dev/null 2>&1; then
    echo "❌ 请先执行 gh auth login 登录 GitHub。" >&2
    exit 1
  fi

  BODY="## 腾讯会议纪要助手 ${TAG} (macOS Apple Silicon 独立自包含版)

### 本次更新
${RELEASE_NOTES}

### 安装与自动更新
- **新用户（推荐一行命令，免拦截自动装好）**：
  \`\`\`bash
  curl -fsSL https://raw.githubusercontent.com/${UPDATE_REPO}/main/scripts/install-macos.sh | bash
  \`\`\`
- **或直接下载下方 DMG**：\`MeetingScribe-${TAG}-macos-arm64.dmg\`，拖入「应用程序」文件夹即可使用。
- **已安装用户**：打开 App 后会自动提示更新，也可在顶部或菜单栏点击「检查更新 → 立即更新并重启」，几秒自动完成升级（仅下载约 15 MB）。"

  if gh release view "$TAG" -R "$UPDATE_REPO" >/dev/null 2>&1; then
    gh release edit "$TAG" -R "$UPDATE_REPO" --title "腾讯会议纪要助手 ${TAG}" --notes "$BODY" --latest
    gh release upload "$TAG" -R "$UPDATE_REPO" --clobber "$DMG_PATH" "$ZIP_PATH" "$MANIFEST_PATH" "$SUMS_PATH"
  else
    gh release create "$TAG" -R "$UPDATE_REPO" \
      --title "腾讯会议纪要助手 ${TAG}" \
      --notes "$BODY" \
      --latest \
      "$DMG_PATH" "$ZIP_PATH" "$MANIFEST_PATH" "$SUMS_PATH"
  fi
  echo "🎉 已成功发布 ${TAG}！所有用户的 Mac App 现可即时检测到更新。"
else
  echo ""
  echo "ℹ️  产物已就绪（本地预览模式，尚未上传 GitHub Releases）："
  echo "   DMG 分发安装包：$DMG_PATH"
  echo "   ZIP 自动更新包：$ZIP_PATH"
  echo "   更新清单文件：  $MANIFEST_PATH"
  echo ""
  echo "如需立刻推送更新给所有用户，请追加 --publish 参数重新执行。"
fi
