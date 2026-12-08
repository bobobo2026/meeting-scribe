#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="腾讯会议纪要助手"
BUILD_DIR="$ROOT_DIR/macos/build"
APP_BUNDLE="$BUILD_DIR/$APP_NAME.app"
CONTENTS_DIR="$APP_BUNDLE/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"
INSTALL_APP="$HOME/Applications/$APP_NAME.app"

echo "1/5 构建最新前端工作台资源..."
(cd "$ROOT_DIR" && pnpm run build)

echo "2/5 生成高分辨率应用图标 AppIcon.icns..."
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

let rect = CGRect(x: 0, y: 0, width: size, height: size)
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

// Note: CoreGraphics y=0 is bottom, invert to match SVG coordinates (128 - y)
func svgY(_ y: CGFloat) -> CGFloat { return 128.0 - y }

// White mic capsule
ctx.setFillColor(NSColor.white.cgColor)
let capsule = CGPath(roundedRect: CGRect(x: 48, y: svgY(74), width: 32, height: 50), cornerWidth: 16, cornerHeight: 16, transform: nil)
ctx.addPath(capsule)
ctx.fillPath()

// Mic arc & stand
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

// Sound waves
ctx.setStrokeColor(NSColor(calibratedRed: 167/255, green: 243/255, blue: 208/255, alpha: 0.9).cgColor)
ctx.setLineWidth(7)
ctx.move(to: CGPoint(x: 22, y: svgY(44)))
ctx.addLine(to: CGPoint(x: 22, y: svgY(68)))
ctx.move(to: CGPoint(x: 106, y: svgY(44)))
ctx.addLine(to: CGPoint(x: 106, y: svgY(68)))
ctx.strokePath()

// Live indicator dot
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
mkdir -p "$MACOS_DIR" "$RESOURCES_DIR"
iconutil -c icns "$ICONSET_DIR" -o "$RESOURCES_DIR/AppIcon.icns"
rm -rf "$ICON_WORK"

echo "3/5 编译 Swift 原生应用 ($APP_NAME)..."
ARCH="$(uname -m)"
swiftc -O -target "${ARCH}-apple-macosx14.2" \
  -framework AppKit \
  -framework WebKit \
  -framework AVFoundation \
  -framework CoreAudio \
  -framework AudioToolbox \
  "$ROOT_DIR"/macos/Sources/*.swift \
  -o "$MACOS_DIR/MeetingScribe"

echo "4/5 写入 Info.plist 并执行本地代码签名..."
sed "s|__PROJECT_ROOT__|$ROOT_DIR|g" "$ROOT_DIR/macos/Info.plist" > "$CONTENTS_DIR/Info.plist"
codesign --force --deep --sign - --identifier com.meetingscribe.native "$APP_BUNDLE"

echo "5/5 安装应用到 $INSTALL_APP..."
mkdir -p "$HOME/Applications"
rm -rf "$INSTALL_APP"
ditto "$APP_BUNDLE" "$INSTALL_APP"

echo "✅ 已构建并安装：$INSTALL_APP"
