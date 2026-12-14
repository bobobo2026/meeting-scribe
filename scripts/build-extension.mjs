import { execFileSync } from "node:child_process";
import { build as viteBuild } from "vite";
import { build as esbuild } from "esbuild";
import { mkdirSync, existsSync, rmSync } from "node:fs";
import { resolve } from "node:path";
import zlib from "node:zlib";

const ROOT = resolve(import.meta.dirname, "..");
const DIST_DIR = resolve(ROOT, "extension/dist");

function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) {
    c ^= buf[i];
    for (let j = 0; j < 8; j += 1) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
  }
  return (c ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const typeBuf = Buffer.from(type, "ascii");
  const lenBuf = Buffer.alloc(4);
  lenBuf.writeUInt32BE(data.length, 0);
  const crcInput = Buffer.concat([typeBuf, data]);
  const crcBuf = Buffer.alloc(4);
  crcBuf.writeUInt32BE(crc32(crcInput), 0);
  return Buffer.concat([lenBuf, typeBuf, data, crcBuf]);
}

function generateIconPng(size) {
  const raw = Buffer.alloc((size * 4 + 1) * size);
  const cx = (size - 1) / 2;
  const cy = (size - 1) / 2;
  const rCorner = size * 0.22;

  for (let y = 0; y < size; y += 1) {
    const rowStart = y * (size * 4 + 1);
    raw[rowStart] = 0; // filter type 0
    for (let x = 0; x < size; x += 1) {
      const px = rowStart + 1 + x * 4;
      // Rounded square mask
      const dx = Math.max(0, Math.abs(x - cx) - (cx - rCorner));
      const dy = Math.max(0, Math.abs(y - cy) - (cy - rCorner));
      const distCorner = Math.hypot(dx, dy);
      if (distCorner > rCorner + 0.5) {
        raw[px] = 0;
        raw[px + 1] = 0;
        raw[px + 2] = 0;
        raw[px + 3] = 0;
        continue;
      }

      // Gradient emerald -> teal background
      const t = (x + y) / (2 * size);
      let r = Math.round(5 + (15 - 5) * t);
      let g = Math.round(150 + (118 - 150) * t);
      let b = Math.round(105 + (110 - 105) * t);

      // Draw crisp white mic capsule + wave bars inside
      const nx = x / size;
      const ny = y / size;
      const inCapsule =
        nx >= 0.38 &&
        nx <= 0.62 &&
        ny >= 0.22 &&
        ny <= 0.58 &&
        (ny >= 0.34 && ny <= 0.46 || Math.hypot((nx - 0.5) / 0.12, (ny - (ny < 0.34 ? 0.34 : 0.46)) / 0.12) <= 1);
      const inStem = nx >= 0.47 && nx <= 0.53 && ny >= 0.58 && ny <= 0.78;
      const inBase = nx >= 0.36 && nx <= 0.64 && ny >= 0.75 && ny <= 0.81;
      const inLeftWave = nx >= 0.18 && nx <= 0.24 && ny >= 0.34 && ny <= 0.58;
      const inRightWave = nx >= 0.76 && nx <= 0.82 && ny >= 0.34 && ny <= 0.58;

      if (inCapsule || inStem || inBase) {
        r = 255;
        g = 255;
        b = 255;
      } else if (inLeftWave || inRightWave) {
        r = 167;
        g = 243;
        b = 208;
      }

      raw[px] = r;
      raw[px + 1] = g;
      raw[px + 2] = b;
      raw[px + 3] = 255;
    }
  }

  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;

  const compressed = zlib.deflateSync(raw, { level: 9 });
  return Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", compressed),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

async function main() {
  if (existsSync(DIST_DIR)) {
    rmSync(DIST_DIR, { recursive: true, force: true });
  }

  const iconsDir = resolve(ROOT, "extension/public/icons");
  mkdirSync(iconsDir, { recursive: true });
  const fs = await import("node:fs");
  for (const size of [16, 32, 48, 128]) {
    fs.writeFileSync(resolve(iconsDir, `icon-${size}.png`), generateIconPng(size));
  }

  // 1. Build popup.html and studio.html via Vite
  await viteBuild({
    configFile: resolve(ROOT, "vite.config.ts"),
  });

  // 2. Build self-contained background.js and content/tencent-meeting.js via esbuild
  await esbuild({
    entryPoints: [resolve(ROOT, "extension/src/background/index.ts")],
    bundle: true,
    format: "esm",
    target: "chrome120",
    outfile: resolve(DIST_DIR, "background.js"),
  });

  await esbuild({
    entryPoints: [resolve(ROOT, "extension/src/content/tencentMeeting.ts")],
    bundle: true,
    format: "iife",
    target: "chrome120",
    outfile: resolve(DIST_DIR, "content/tencent-meeting.js"),
  });

  // 3. Verify no forbidden underscore-prefixed or internal governance files exist in extension/dist
  const foundUnderscore = execFileSync("find", [DIST_DIR, "-name", "_*"], {
    encoding: "utf-8",
  }).trim();
  if (foundUnderscore) {
    throw new Error(`Found forbidden underscore-prefixed files in dist:\n${foundUnderscore}`);
  }
  const foundInternal = execFileSync(
    "find",
    [DIST_DIR, "(", "-name", "ops", "-o", "-name", "AGENTS.md", "-o", "-name", "*.pem", "-o", "-name", ".env*", ")"],
    { encoding: "utf-8" }
  ).trim();
  if (foundInternal) {
    throw new Error(`Found forbidden internal/secret files in dist:\n${foundInternal}`);
  }

  console.log("✅ Chrome 插件构建完成:", DIST_DIR);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
