#!/usr/bin/env bash
set -euo pipefail
export PATH="$HOME/.dotnet:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
export DOTNET_ROOT="${DOTNET_ROOT:-$HOME/.dotnet}"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="腾讯会议纪要助手"
APP_VERSION="${APP_VERSION:-$(tr -d '[:space:]' < "$ROOT_DIR/macos/VERSION" 2>/dev/null || echo "0.4.8")}"
if [ -z "${APP_BUILD:-}" ]; then
  IFS='.' read -r v_maj v_min v_pat _ <<< "${APP_VERSION#v}"
  v_maj="${v_maj:-0}"
  v_min="${v_min:-0}"
  v_pat="${v_pat:-0}"
  APP_BUILD=$((10#$v_maj * 10000 + 10#$v_min * 100 + 10#$v_pat))
fi

RELEASE_NOTES="${RELEASE_NOTES:-• 全新 Windows 10/11 (x64) 原生桌面版上线：WASAPI 纯音频双轨直录（不录屏、无弹窗、戴耳机也能录全）
• 自动识别腾讯会议通话状态、支持系统托盘后台常驻、本机免费 Whisper 语音转写与 CAM++ 深度声纹认人
• 内置云端 DeepSeek 深度会议纪要与一键复制发微信，界面实时热同步、客户端支持一键热更新}"

if ! command -v dotnet >/dev/null 2>&1; then
  echo "❌ 未找到 dotnet (.NET 8 SDK)，请先安装到 ~/.dotnet。" >&2
  exit 1
fi

PY_BIN="$ROOT_DIR/server/.venv/bin/python"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="$(command -v python3)"
fi

echo "1/6 构建最新前端工作台资源 (Windows v${APP_VERSION} build ${APP_BUILD})..."
(cd "$ROOT_DIR" && pnpm run build)

echo "2/6 生成多分辨率 Windows 图标 (AppIcon.ico)..."
ICO_PATH="$ROOT_DIR/windows/MeetingScribe.WinApp/AppIcon.ico"
ICON_TMP="$ROOT_DIR/windows/build/_ico_tmp"
rm -rf "$ICON_TMP"
mkdir -p "$ICON_TMP"

swift - "$ICON_TMP/icon_512.png" << 'SWIFT_WIN_ICON'
import AppKit
import Foundation

let outPath = CommandLine.arguments[1]
let size = 512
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
SWIFT_WIN_ICON

for sz in 16 32 48 64 128 256; do
  sips -z "$sz" "$sz" "$ICON_TMP/icon_512.png" --out "$ICON_TMP/icon_${sz}.png" >/dev/null
done

"$PY_BIN" - "$ICON_TMP" "$ICO_PATH" << 'PY_ICO'
import struct, sys
from pathlib import Path

tmp = Path(sys.argv[1])
out = Path(sys.argv[2])
sizes = [16, 32, 48, 64, 128, 256]
images = [(sz, (tmp / f"icon_{sz}.png").read_bytes()) for sz in sizes]

header = struct.pack("<HHH", 0, 1, len(images))
entries = []
offset = 6 + 16 * len(images)
for sz, data in images:
    dim = 0 if sz >= 256 else sz
    entries.append(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset))
    offset += len(data)

out.write_bytes(header + b"".join(entries) + b"".join(d for _, d in images))
PY_ICO
rm -rf "$ICON_TMP"

echo "3/6 运行 Windows 核心库单元测试 (MeetingScribe.Core.Tests)..."
dotnet test "$ROOT_DIR/windows/MeetingScribe.Core.Tests/MeetingScribe.Core.Tests.csproj" -c Release --nologo

echo "4/6 交叉编译 Windows 10/11 (win-x64) 独立自包含单文件程序..."
STAGE_ROOT="$ROOT_DIR/windows/build/stage_v${APP_VERSION}"
APP_DIR="$STAGE_ROOT/$APP_NAME"
rm -rf "$STAGE_ROOT"
mkdir -p "$APP_DIR/Resources/bin" "$APP_DIR/Resources/web" "$APP_DIR/Resources/server/app"

dotnet publish "$ROOT_DIR/windows/MeetingScribe.WinApp/MeetingScribe.WinApp.csproj" \
  -c Release -r win-x64 --self-contained true \
  -p:EnableWindowsTargeting=true \
  -p:Version="${APP_VERSION}" \
  -p:AssemblyVersion="${APP_VERSION}.0" \
  -p:FileVersion="${APP_VERSION}.0" \
  -o "$APP_DIR" --nologo

echo "5/6 获取并封装 Windows uv.exe 与自包含后端/前端资源..."
UV_WIN_CACHE="$ROOT_DIR/windows/build/uv-win-cache"
UV_WIN_EXE="$UV_WIN_CACHE/uv.exe"
if [ ! -f "$UV_WIN_EXE" ]; then
  mkdir -p "$UV_WIN_CACHE"
  UV_VER="0.6.14"
  UV_ZIP="$UV_WIN_CACHE/uv-win.zip"
  echo "    下载官方 uv.exe v${UV_VER} (x86_64-pc-windows-msvc)..."
  if ! curl -fL --connect-timeout 15 --max-time 120 \
      "https://github.com/astral-sh/uv/releases/download/${UV_VER}/uv-x86_64-pc-windows-msvc.zip" \
      -o "$UV_ZIP"; then
    curl -fL --connect-timeout 15 --max-time 120 \
      "https://ghfast.top/https://github.com/astral-sh/uv/releases/download/${UV_VER}/uv-x86_64-pc-windows-msvc.zip" \
      -o "$UV_ZIP"
  fi
  unzip -jo "$UV_ZIP" "uv.exe" -d "$UV_WIN_CACHE" >/dev/null
  rm -f "$UV_ZIP"
fi

cp "$UV_WIN_EXE" "$APP_DIR/Resources/bin/uv.exe"
cp -R "$ROOT_DIR/extension/dist/." "$APP_DIR/Resources/web/"
cp "$ROOT_DIR"/server/app/*.py "$APP_DIR/Resources/server/app/"
cp "$ROOT_DIR/server/pyproject.toml" "$APP_DIR/Resources/server/pyproject.toml"
cp "$ROOT_DIR/windows/Resources/bootstrap.ps1" "$APP_DIR/Resources/server/bootstrap.ps1"

# Generate Windows-clean requirements.txt (faster-whisper + onnxruntime, no mlx-whisper)
"$PY_BIN" - "$ROOT_DIR/server/pyproject.toml" "$APP_DIR/Resources/server/requirements.txt" << 'PY_REQ'
import sys, tomllib
from pathlib import Path
data = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
deps = data.get("project", {}).get("dependencies", [])
win_deps = [d for d in deps if not d.strip().startswith("mlx-whisper")]
Path(sys.argv[2]).write_text("\n".join(win_deps) + "\n", encoding="utf-8")
PY_REQ

find "$APP_DIR" -maxdepth 1 -name "*.xml" -delete 2>/dev/null || true
find "$APP_DIR" -maxdepth 1 -name "*.pdb" -delete 2>/dev/null || true
find "$APP_DIR" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
find "$APP_DIR" -name ".DS_Store" -delete 2>/dev/null || true

# Ensure bootstrap.ps1 has UTF-8 BOM + CRLF for Windows PowerShell 5.1 -File compatibility
"$PY_BIN" - "$APP_DIR/Resources/server/bootstrap.ps1" << 'PY_BOM'
import sys
from pathlib import Path
p = Path(sys.argv[1])
text = p.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\n", "\r\n")
p.write_bytes(text.encode("utf-8-sig"))
PY_BOM

cat > "$APP_DIR/使用说明.txt" << EOF
腾讯会议纪要助手 v${APP_VERSION}（Windows 10 / 11 64位 独立版）
================================================================

【使用方法】
1. 解压整个文件夹到任意目录（例如 D:\Tools\腾讯会议纪要助手），直接双击「腾讯会议纪要助手.exe」即可使用。
   （或者在 PowerShell 中粘贴一键安装命令，自动装好并创建桌面与开始菜单快捷方式：
    irm https://spacebit.cn/meeting-scribe/install.ps1 | iex ）
2. 如果 Windows Defender SmartScreen 提示「Windows 已保护你的电脑」：
   点击「更多信息」→「仍要运行」即可放行。

【核心特性】
- 纯音频 WASAPI 双轨直录：同时独立录下「我的麦克风」与「腾讯会议/系统声音」，绝不录屏、无弹窗，戴耳机/蓝牙耳机也能录清所有人。
- 首次点击「一键启用」自动通过国内镜像配置本机免费 Whisper（支持 NVIDIA GPU 加速 / CPU 离线转写）与 CAM++ 深度声纹认人。
- 内置云端 DeepSeek 会议纪要与一键复制发微信，界面自动热同步，新版本可在设置中一键升级。
EOF

echo "6/6 打包 Windows 分发包 (.zip，UTF-8 标准编码) 与自动更新清单 (latest-win.json)..."
OUT_DIR="$ROOT_DIR/dist/releases/v${APP_VERSION}"
mkdir -p "$OUT_DIR"

WIN_ZIP_NAME="MeetingScribe-v${APP_VERSION}-win-x64.zip"
WIN_ZIP_PATH="$OUT_DIR/$WIN_ZIP_NAME"
WIN_MANIFEST_PATH="$OUT_DIR/latest-win.json"
rm -f "$WIN_ZIP_PATH"

# Use Python zipfile so General Purpose Bit Flag 11 (UTF-8) is set for Chinese filenames on Windows
"$PY_BIN" - "$STAGE_ROOT" "$WIN_ZIP_PATH" << 'PY_ZIP'
import sys, zipfile
from pathlib import Path

stage_root = Path(sys.argv[1])
zip_path = Path(sys.argv[2])
with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for item in sorted(stage_root.rglob("*")):
        rel = item.relative_to(stage_root).as_posix()
        if item.is_dir():
            continue
        zf.write(item, arcname=rel)
PY_ZIP

WIN_SHA="$(shasum -a 256 "$WIN_ZIP_PATH" | awk '{print $1}')"
WIN_SIZE="$(stat -f%z "$WIN_ZIP_PATH")"
PUB_DATE="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
DOWNLOAD_BASE="${DOWNLOAD_BASE:-https://spacebit.cn/meeting-scribe/releases}"

"$PY_BIN" - "$WIN_MANIFEST_PATH" "$APP_VERSION" "$APP_BUILD" "$PUB_DATE" "$RELEASE_NOTES" \
  "${DOWNLOAD_BASE}/${WIN_ZIP_NAME}" "$WIN_SHA" "$WIN_SIZE" << 'PY_WIN_MANIFEST'
import json, sys
from pathlib import Path

out_path, ver, build, pub_date, notes, zip_url, zip_sha, zip_size = sys.argv[1:9]
payload = {
    "version": ver,
    "build": int(build),
    "pubDate": pub_date,
    "minWindows": "10.0.19041",
    "notes": notes,
    "downloadUrl": zip_url,
    "mirrorUrls": [],
    "sha256": zip_sha,
    "sizeBytes": int(zip_size),
}
Path(out_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY_WIN_MANIFEST

cat > "$OUT_DIR/SHA256SUMS-win.txt" << EOF
${WIN_SHA}  ${WIN_ZIP_NAME}
EOF
cp "$ROOT_DIR/scripts/install-windows.ps1" "$OUT_DIR/install.ps1"

rm -rf "$STAGE_ROOT"

echo ""
echo "✅ Windows x64 分发包生成完成：$OUT_DIR"
ls -lh "$WIN_ZIP_PATH" "$WIN_MANIFEST_PATH" "$OUT_DIR/install.ps1"
echo "WIN ZIP SHA-256: $WIN_SHA"
