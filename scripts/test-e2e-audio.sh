#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMP_DIR="$(mktemp -d)"
SERVER_PID=""
PORT=18765

cleanup() {
  if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

echo "1. 使用 macOS 中文语音合成真实双轨会议音频..."
say -v "Eddy (Chinese (China mainland))" -o "$TMP_DIR/me_raw.aiff" "大家好，我们今天主要确定双轨会议纪要插件第一版的发布排期，前端部分我明天可以完成。"
say -v "Tingting" -o "$TMP_DIR/rem1_raw.aiff" "没问题，我这边后端语音识别接口和声纹分离已经准备好了，本周五之前负责完成联调测试。"
say -v "Rocko (Chinese (China mainland))" -o "$TMP_DIR/rem2_raw.aiff" "同意按这个方案走，我明天整理一下导出格式的测试用例。"

ffmpeg -hide_banner -loglevel error -y -i "$TMP_DIR/me_raw.aiff" -ar 16000 -ac 1 "$TMP_DIR/me_speech.wav"
ffmpeg -hide_banner -loglevel error -y -i "$TMP_DIR/rem1_raw.aiff" -ar 16000 -ac 1 "$TMP_DIR/rem1_speech.wav"
ffmpeg -hide_banner -loglevel error -y -i "$TMP_DIR/rem2_raw.aiff" -ar 16000 -ac 1 "$TMP_DIR/rem2_speech.wav"

# Timeline:
# 0..7s: Me speaks on mic; remote is silent
# 7..16s: Remote speaker 1 speaks; mic is silent
# 16..24s: Remote speaker 2 speaks; mic is silent
ffmpeg -hide_banner -loglevel error -y -f lavfi -i anullsrc=r=16000:cl=mono -t 18 "$TMP_DIR/sil_18.wav"
ffmpeg -hide_banner -loglevel error -y -f lavfi -i anullsrc=r=16000:cl=mono -t 7 "$TMP_DIR/sil_7.wav"
ffmpeg -hide_banner -loglevel error -y -f lavfi -i anullsrc=r=16000:cl=mono -t 2.5 "$TMP_DIR/sil_2_5.wav"

ffmpeg -hide_banner -loglevel error -y \
  -i "$TMP_DIR/me_speech.wav" -i "$TMP_DIR/sil_18.wav" \
  -filter_complex "[0:a][1:a]concat=n=2:v=0:a=1[out]" -map "[out]" \
  -c:a libopus "$TMP_DIR/mic.webm"

ffmpeg -hide_banner -loglevel error -y \
  -i "$TMP_DIR/sil_7.wav" -i "$TMP_DIR/rem1_speech.wav" -i "$TMP_DIR/sil_2_5.wav" -i "$TMP_DIR/rem2_speech.wav" \
  -filter_complex "[0:a][1:a][2:a][3:a]concat=n=4:v=0:a=1[out]" -map "[out]" \
  -c:a libopus "$TMP_DIR/remote.webm"

echo "2. 启动本地 FastAPI 转写引擎 (port=$PORT)..."
cd "$ROOT_DIR/server"
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >"$TMP_DIR/server.log" 2>&1 &
SERVER_PID=$!

for i in $(seq 1 30); do
  if curl -sf "http://127.0.0.1:$PORT/health" > "$TMP_DIR/health.json"; then
    break
  fi
  sleep 0.5
done

cat "$TMP_DIR/health.json"
echo ""

echo "3. 发送双轨音频至 /api/meetings/process 并校验返回结果..."
curl -sf -X POST "http://127.0.0.1:$PORT/api/meetings/process" \
  -F "title=发布排期评审会" \
  -F "mode=dual" \
  -F "language=zh" \
  -F "expected_speakers=2" \
  -F "mic_audio=@$TMP_DIR/mic.webm" \
  -F "remote_audio=@$TMP_DIR/remote.webm" \
  > "$TMP_DIR/result.json"

.venv/bin/python - "$TMP_DIR/result.json" << 'PY'
import json, sys

with open(sys.argv[1], "r", encoding="utf-8") as f:
    data = json.load(f)

print(json.dumps(data, ensure_ascii=False, indent=2))

segments = data.get("segments", [])
assert len(segments) >= 3, f"Expected >= 3 segments, got {len(segments)}"

speakers = [s["speaker"] for s in segments]
assert "我" in speakers, f"Missing '我' in speakers: {speakers}"

remote_speakers = {s["speaker"] for s in segments if s["source"] == "remote"}
assert len(remote_speakers) == 2, f"Expected 2 remote speakers, got {remote_speakers}"

full_text = " ".join(s["text"] for s in segments)
assert any(k in full_text for k in ["双轨", "插件", "排期", "前端"]), f"Missing mic keywords in: {full_text}"
assert any(k in full_text for k in ["后端", "联调", "测试", "声纹"]), f"Missing remote1 keywords in: {full_text}"
assert any(k in full_text for k in ["格式", "用例", "方案", "整理"]), f"Missing remote2 keywords in: {full_text}"

analysis = data.get("analysis", {})
assert analysis.get("summary"), "Missing analysis summary"
assert len(data.get("speakerStats", [])) == 3, "Expected 3 speaker stats entries"
print("✅ 真实中文双轨语音端到端测试全部通过！")
PY
