#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="腾讯会议纪要助手"
BUILD_DIR="$ROOT_DIR/macos/build"
APP_BUNDLE="$BUILD_DIR/$APP_NAME.app"
CONTENTS_DIR="$APP_BUNDLE/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"
INSTALL_APP="$HOME/Applications/$APP_NAME.app"

APP_VERSION="${APP_VERSION:-$(tr -d '[:space:]' < "$ROOT_DIR/macos/VERSION" 2>/dev/null || echo "0.3.0")}"
if [ -z "${APP_BUILD:-}" ]; then
  IFS='.' read -r v_maj v_min v_pat _ <<< "${APP_VERSION#v}"
  v_maj="${v_maj:-0}"
  v_min="${v_min:-0}"
  v_pat="${v_pat:-0}"
  APP_BUILD=$((10#$v_maj * 10000 + 10#$v_min * 100 + 10#$v_pat))
fi

UPDATE_REPO="${UPDATE_REPO:-bobobo2026/meeting-scribe}"
STUDIO_URL="${STUDIO_URL:-https://spacebit.cn/meeting-scribe/app/studio.html}"
UPDATE_FEED_URL="${UPDATE_FEED_URL:-https://spacebit.cn/meeting-scribe/releases/latest.json}"
CODESIGN_LABEL=""
if [ -z "${CODESIGN_IDENTITY:-}" ]; then
  # Prefer Developer ID Application -> Apple Development so macOS TCC gets a stable Designated Requirement
  # (no per-build ad-hoc cdhash churn that forces users to re-approve Mic/System Audio on every update).
  DETECTED_LINE="$(security find-identity -v -p codesigning 2>/dev/null | grep -m1 '"Developer ID Application:' || true)"
  if [ -z "$DETECTED_LINE" ]; then
    DETECTED_LINE="$(security find-identity -v -p codesigning 2>/dev/null | grep -m1 '"Apple Development:' || true)"
  fi
  if [ -n "$DETECTED_LINE" ]; then
    CODESIGN_IDENTITY="$(printf '%s\n' "$DETECTED_LINE" | awk '{print $2}')"
    CODESIGN_LABEL="$(printf '%s\n' "$DETECTED_LINE" | awk -F'"' '{print $2}')"
  else
    CODESIGN_IDENTITY="-"
    CODESIGN_LABEL="ad-hoc (-)"
  fi
else
  if [ "$CODESIGN_IDENTITY" = "-" ]; then
    CODESIGN_LABEL="ad-hoc (-)"
  else
    RESOLVED_LINE="$(security find-identity -v -p codesigning 2>/dev/null | grep -m1 -F "$CODESIGN_IDENTITY" || true)"
    CODESIGN_LABEL="$(printf '%s\n' "$RESOLVED_LINE" | awk -F'"' '{print $2}')"
    CODESIGN_LABEL="${CODESIGN_LABEL:-$CODESIGN_IDENTITY}"
  fi
fi
SKIP_INSTALL="${SKIP_INSTALL:-0}"

UV_BIN="${UV_BIN:-$(command -v uv || true)}"
if [ -z "$UV_BIN" ] || [ ! -x "$UV_BIN" ]; then
  for cand in "$HOME/.local/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv"; do
    if [ -x "$cand" ]; then
      UV_BIN="$cand"
      break
    fi
  done
fi
if [ -z "$UV_BIN" ] || [ ! -x "$UV_BIN" ]; then
  echo "❌ 未找到 uv 可执行文件，无法封装独立自包含运行时。请先安装 uv（https://docs.astral.sh/uv/）。" >&2
  exit 1
fi

echo "1/6 构建最新前端工作台资源 (v${APP_VERSION} build ${APP_BUILD})..."
(cd "$ROOT_DIR" && pnpm run build)

echo "2/6 生成高分辨率应用图标 AppIcon.icns..."
ICON_WORK="$BUILD_DIR/iconset_tmp"
ICONSET_DIR="$ICON_WORK/AppIcon.iconset"
rm -rf "$ICON_WORK"
mkdir -p "$ICONSET_DIR"

BASE_PNG="$ICON_WORK/icon_1024.png"
swift - "$BASE_PNG" << 'SWIFT_ICON'
import AppKit
import Foundation

let outPath = CommandLine.arguments[1]
let size = 1024
guard let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil,
    pixelsWide: size,
    pixelsHigh: size,
    bitsPerSample: 8,
    samplesPerPixel: 4,
    hasAlpha: true,
    isPlanar: false,
    colorSpaceName: .deviceRGB,
    bytesPerRow: 0,
    bitsPerPixel: 0
) else { exit(1) }

NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
guard let ctx = NSGraphicsContext.current?.cgContext else { exit(1) }

let scale = CGFloat(size) / 128.0
ctx.scaleBy(x: scale, y: scale)

let rounded = CGPath(roundedRect: CGRect(x: 0, y: 0, width: 128, height: 128), cornerWidth: 28, cornerHeight: 28, transform: nil)
ctx.addPath(rounded)
ctx.clip()

let colors = [
    NSColor(calibratedRed: 5/255, green: 150/255, blue: 105/255, alpha: 1).cgColor,
    NSColor(calibratedRed: 15/255, green: 118/255, blue: 110/255, alpha: 1).cgColor
] as CFArray
if let grad = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: colors, locations: [0, 1]) {
    ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: 128), end: CGPoint(x: 128, y: 0), options: [])
}

func svgY(_ y: CGFloat) -> CGFloat { return 128.0 - y }

ctx.setFillColor(NSColor.white.cgColor)
let capsule = CGPath(roundedRect: CGRect(x: 48, y: svgY(74), width: 32, height: 50), cornerWidth: 16, cornerHeight: 16, transform: nil)
ctx.addPath(capsule)
ctx.fillPath()

ctx.setStrokeColor(NSColor.white.cgColor)
ctx.setLineCap(.round)
ctx.setLineWidth(8)
ctx.addArc(center: CGPoint(x: 64, y: svgY(60)), radius: 30, startAngle: .pi, endAngle: 0, clockwise: false)
ctx.strokePath()

ctx.move(to: CGPoint(x: 64, y: svgY(90)))
ctx.addLine(to: CGPoint(x: 64, y: svgY(106)))
ctx.strokePath()

ctx.move(to: CGPoint(x: 48, y: svgY(106)))
ctx.addLine(to: CGPoint(x: 80, y: svgY(106)))
ctx.strokePath()

ctx.setStrokeColor(NSColor(calibratedRed: 167/255, green: 243/255, blue: 208/255, alpha: 0.9).cgColor)
ctx.setLineWidth(7)
ctx.move(to: CGPoint(x: 22, y: svgY(44)))
ctx.addLine(to: CGPoint(x: 22, y: svgY(68)))
ctx.move(to: CGPoint(x: 106, y: svgY(44)))
ctx.addLine(to: CGPoint(x: 106, y: svgY(68)))
ctx.strokePath()

ctx.setFillColor(NSColor(calibratedRed: 52/255, green: 211/255, blue: 153/255, alpha: 1).cgColor)
ctx.setStrokeColor(NSColor.white.cgColor)
ctx.setLineWidth(3)
let dotRect = CGRect(x: 92, y: svgY(36), width: 20, height: 20)
ctx.fillEllipse(in: dotRect)
ctx.strokeEllipse(in: dotRect)

NSGraphicsContext.restoreGraphicsState()
guard let pngData = rep.representation(using: .png, properties: [:]) else { exit(1) }
try pngData.write(to: URL(fileURLWithPath: outPath))
SWIFT_ICON

for sz in 16 32 128 256 512; do
  sips -z "$sz" "$sz" "$BASE_PNG" --out "$ICONSET_DIR/icon_${sz}x${sz}.png" >/dev/null
  sz2=$((sz * 2))
  sips -z "$sz2" "$sz2" "$BASE_PNG" --out "$ICONSET_DIR/icon_${sz}x${sz}@2x.png" >/dev/null
done

rm -rf "$APP_BUNDLE"
mkdir -p "$MACOS_DIR" "$RESOURCES_DIR/bin" "$RESOURCES_DIR/web" "$RESOURCES_DIR/server/app"
iconutil -c icns "$ICONSET_DIR" -o "$RESOURCES_DIR/AppIcon.icns"
rm -rf "$ICON_WORK"

echo "3/6 编译 Swift 原生应用 ($APP_NAME v${APP_VERSION})..."
ARCH="$(uname -m)"
swiftc -O -target "${ARCH}-apple-macosx14.2" \
  -framework AppKit \
  -framework WebKit \
  -framework AVFoundation \
  -framework CoreAudio \
  -framework AudioToolbox \
  -framework CryptoKit \
  -framework Network \
  "$ROOT_DIR"/macos/Sources/*.swift \
  -o "$MACOS_DIR/MeetingScribe"

echo "4/6 打包自包含资源（前端、后端引擎源码、独立 uv 引导器）..."
cp -R "$ROOT_DIR/extension/dist/." "$RESOURCES_DIR/web/"
cp "$ROOT_DIR"/server/app/*.py "$RESOURCES_DIR/server/app/"
cp "$ROOT_DIR/server/pyproject.toml" "$RESOURCES_DIR/server/pyproject.toml"
cp "$ROOT_DIR/macos/Resources/bootstrap.sh" "$RESOURCES_DIR/server/bootstrap.sh"
chmod +x "$RESOURCES_DIR/server/bootstrap.sh"

# Generate clean requirements.txt from server/pyproject.toml so runtime installs only third-party deps
PY_FOR_TOML="$ROOT_DIR/server/.venv/bin/python"
if [ ! -x "$PY_FOR_TOML" ]; then
  PY_FOR_TOML="$(command -v python3)"
fi
"$PY_FOR_TOML" - "$ROOT_DIR/server/pyproject.toml" "$RESOURCES_DIR/server/requirements.txt" << 'PY_REQ'
import sys, tomllib
from pathlib import Path
data = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
deps = data.get("project", {}).get("dependencies", [])
Path(sys.argv[2]).write_text("\n".join(deps) + "\n", encoding="utf-8")
PY_REQ

cp "$UV_BIN" "$RESOURCES_DIR/bin/uv"
chmod +x "$RESOURCES_DIR/bin/uv"

# Ensure no stray caches or personal data are inside the app bundle
find "$RESOURCES_DIR" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
find "$RESOURCES_DIR" -name ".DS_Store" -delete 2>/dev/null || true

echo "5/6 写入 Info.plist 并执行代码签名 (${CODESIGN_LABEL})..."
"$PY_FOR_TOML" - "$ROOT_DIR/macos/Info.plist" "$CONTENTS_DIR/Info.plist" \
  "$APP_VERSION" "$APP_BUILD" "$STUDIO_URL" "$UPDATE_FEED_URL" "$UPDATE_REPO" << 'PY_PLIST'
import sys
from pathlib import Path
src, dst, ver, build, studio_url, feed, repo = sys.argv[1:8]
txt = Path(src).read_text(encoding="utf-8")
txt = (
    txt.replace("__APP_VERSION__", ver)
    .replace("__APP_BUILD__", build)
    .replace("__STUDIO_URL__", studio_url)
    .replace("__UPDATE_FEED_URL__", feed)
    .replace("__UPDATE_REPO__", repo)
    .replace("__PROJECT_ROOT__", "")
)
Path(dst).write_text(txt, encoding="utf-8")
PY_PLIST

UV_SIGN_FLAGS=(--force --sign "$CODESIGN_IDENTITY")
APP_SIGN_FLAGS=(--force --sign "$CODESIGN_IDENTITY" --identifier com.meetingscribe.native)
if [[ "$CODESIGN_LABEL" == "Developer ID Application:"* ]]; then
  UV_SIGN_FLAGS+=(--options runtime --timestamp)
  APP_SIGN_FLAGS+=(--options runtime --timestamp --entitlements "$ROOT_DIR/macos/Entitlements.plist")
fi
codesign "${UV_SIGN_FLAGS[@]}" "$RESOURCES_DIR/bin/uv"
codesign "${APP_SIGN_FLAGS[@]}" "$APP_BUNDLE"
codesign --verify --deep --strict --verbose=2 "$APP_BUNDLE"
echo "    Designated Requirement: $(codesign -dr - "$APP_BUNDLE" 2>&1 | tail -n 1)"

if [ "$SKIP_INSTALL" != "1" ]; then
  echo "6/6 安装自包含应用到 $INSTALL_APP..."
  mkdir -p "$HOME/Applications"
  rm -rf "$INSTALL_APP"
  ditto "$APP_BUNDLE" "$INSTALL_APP"
  echo "✅ 已构建并安装：$INSTALL_APP (v${APP_VERSION}, 独立自包含)"
else
  echo "6/6 跳过本地安装 (SKIP_INSTALL=1)"
  echo "✅ 已构建独立包：$APP_BUNDLE (v${APP_VERSION})"
fi
