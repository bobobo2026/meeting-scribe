export type RemoteAsrProtocol = "gemini_native" | "chat_audio" | "whisper_audio";

export interface ResolvedRemoteAsrTarget {
  protocol: RemoteAsrProtocol;
  url: string;
  model: string;
}

export interface ParsedAsrSegment {
  start: number;
  end: number;
  text: string;
}

const CHAT_AUDIO_MODEL_PREFIXES = [
  "gemini-",
  "models/gemini-",
  "gpt-4o-audio",
  "gpt-4o-mini-audio",
  "qwen-audio",
  "qwen2-audio",
  "qwen2.5-omni",
  "qwen-omni",
  "glm-4-voice",
];

const NO_SPEECH_MARKERS = new Set([
  "无语音",
  "无有效语音",
  "没有语音",
  "静音",
  "无人说话",
  "silence",
  "nospeech",
  "noaudio",
  "none",
  "null",
  "na",
]);

const TIMESTAMP_LINE_RE =
  /^\s*\[?\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)\s*(?:[-–—~]\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?))?\s*\]?\s*[:：-]?\s*(.+)$/;

export function resolveChatCompletionsUrl(apiBase: string): string {
  const base = (apiBase || "").trim().replace(/\/+$/, "");
  const lower = base.toLowerCase();
  if (lower.endsWith("/chat/completions")) {
    return base;
  }
  if (lower.includes("generativelanguage.googleapis.com") && !lower.includes("/openai")) {
    let root = base.split("?", 1)[0].replace(/\/+$/, "");
    if (root.toLowerCase().endsWith("/models")) {
      root = root.slice(0, -"/models".length);
    }
    if (!/\/v\d+(?:alpha|beta\d*)?$/i.test(root)) {
      root += "/v1beta";
    }
    return `${root}/openai/chat/completions`;
  }
  return `${base}/chat/completions`;
}

export function resolveRemoteAsrTarget(apiBase: string, model: string): ResolvedRemoteAsrTarget {
  let rawBase = (apiBase || "").trim();
  const rawModel = (model || "").trim();
  const lowerModel = rawModel.toLowerCase();

  if (!rawBase && (lowerModel.startsWith("gemini-") || lowerModel.startsWith("models/gemini-"))) {
    rawBase = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions";
  }

  const baseNoSlash = rawBase.replace(/\/+$/, "");
  const baseNoQuery = baseNoSlash.split("?", 1)[0].replace(/\/+$/, "");
  const lowerBase = baseNoQuery.toLowerCase();

  const isGoogleHost = lowerBase.includes("generativelanguage.googleapis.com");
  const isChatAudioModel = CHAT_AUDIO_MODEL_PREFIXES.some((p) => lowerModel.startsWith(p));

  if (lowerBase.includes(":generatecontent")) {
    const effModel = rawModel.replace(/^models\//i, "") || "gemini-2.5-flash";
    return { protocol: "gemini_native", url: baseNoSlash, model: effModel };
  }

  if (isGoogleHost && !lowerBase.includes("/openai") && !lowerBase.endsWith("/audio/transcriptions")) {
    const effModel = rawModel.replace(/^models\//i, "") || "gemini-2.5-flash";
    let root = baseNoQuery;
    if (root.toLowerCase().endsWith("/models")) {
      root = root.slice(0, -"/models".length);
    }
    if (!/\/v\d+(?:alpha|beta\d*)?$/i.test(root)) {
      root += "/v1beta";
    }
    return {
      protocol: "gemini_native",
      url: `${root}/models/${effModel}:generateContent`,
      model: effModel,
    };
  }

  if (
    lowerBase.endsWith("/chat/completions") ||
    (isGoogleHost && lowerBase.includes("/openai")) ||
    (isChatAudioModel && !lowerBase.endsWith("/audio/transcriptions"))
  ) {
    const effModel = rawModel || "gemini-2.5-flash";
    const url = lowerBase.endsWith("/chat/completions")
      ? baseNoSlash
      : `${baseNoSlash}/chat/completions`;
    return { protocol: "chat_audio", url, model: effModel };
  }

  const effModel = rawModel || "whisper-1";
  const url = lowerBase.endsWith("/audio/transcriptions")
    ? baseNoSlash
    : `${baseNoSlash}/audio/transcriptions`;
  return { protocol: "whisper_audio", url, model: effModel };
}

export function buildMultimodalAsrPrompt(
  language: string,
  chunkDurationSec: number,
  contextHint = ""
): string {
  const dur = Math.max(0.5, chunkDurationSec).toFixed(1);
  const langRule =
    language === "zh"
      ? "中文语音请输出简体中文并加正确标点；夹杂的英文单词、专业术语或数字请保留原文。"
      : language === "en"
      ? "Transcribe spoken English accurately with proper punctuation."
      : "保留原始 spoken language（中英混合请原样保留）并加正确标点。";
  const lines = [
    `请将这段音频（总时长 ${dur} 秒）逐字转写为带时间戳的文本。`,
    "严格要求：",
    `1. 只输出合法 JSON 对象，格式为：{"segments":[{"start":0.0,"end":3.5,"text":"..."}]}，不要输出 Markdown 代码块或任何解释。`,
    `2. start 和 end 是相对于本段音频开头的秒数（范围 0.0 到 ${dur}），按自然停顿、换气或说话人切换切分为简短句子（每句建议 2~15 秒）。`,
    `3. ${langRule}`,
    "4. 必须忠实逐字转写，不要总结、不要翻译、不要编造未说出的内容、不要在 text 中添加“说话人A:”前缀。",
    '5. 如果音频中只有静音、呼吸声或背景噪音，没有清晰人声，请返回 {"segments":[]}。',
  ];
  const hint = contextHint.trim();
  if (hint) {
    lines.push(
      `6. 前文上下文（仅供对齐人名、专业术语和语义连贯，严禁重复输出前文内容，只转写本段音频中新说出的话）：「${hint}」`
    );
  }
  return lines.join("\n");
}

export function buildTailContextHint(
  segments: Array<{ text?: string }>,
  maxChars = 200
): string {
  if (!segments.length) return "";
  const texts: string[] = [];
  let total = 0;
  for (let i = segments.length - 1; i >= Math.max(0, segments.length - 6); i -= 1) {
    const t = String(segments[i]?.text ?? "").trim();
    if (!t) continue;
    texts.push(t);
    total += t.length;
    if (total >= maxChars) break;
  }
  const joined = texts.reverse().join(" ");
  return joined.slice(-maxChars).trim();
}

function parseTimestampSeconds(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) && value >= 0 ? value : null;
  }
  if (typeof value !== "string") return null;
  let s = value.trim().replace(/^[\[(]+|[\])]+$/g, "").trim();
  if (!s) return null;
  if (s.toLowerCase().endsWith("s") && !s.includes(":")) {
    s = s.slice(0, -1).trim();
  }
  if (/^\d+(?:\.\d+)?$/.test(s)) {
    const n = Number(s);
    return Number.isFinite(n) && n >= 0 ? n : null;
  }
  const parts = s.split(":");
  if (parts.length === 2 || parts.length === 3) {
    const nums = parts.map((p) => Number(p));
    if (nums.some((n) => !Number.isFinite(n) || n < 0)) return null;
    if (nums.length === 2) return nums[0] * 60 + nums[1];
    return nums[0] * 3600 + nums[1] * 60 + nums[2];
  }
  return null;
}

function isNoSpeechPlaceholder(text: string): boolean {
  const cleaned = text
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9\u4e00-\u9fff]/g, "");
  return !cleaned || NO_SPEECH_MARKERS.has(cleaned);
}

function extractMessageText(content: unknown): string {
  if (typeof content === "string") return content.trim();
  if (Array.isArray(content)) {
    return content
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object" && typeof (item as { text?: unknown }).text === "string") {
          return (item as { text: string }).text;
        }
        return "";
      })
      .filter(Boolean)
      .join("\n")
      .trim();
  }
  return "";
}

export function parseLlmAsrSegments(rawContent: unknown, chunkDurationSec: number): ParsedAsrSegment[] {
  const text = extractMessageText(rawContent);
  if (!text) return [];
  const safeDur = Math.max(0.5, Number.isFinite(chunkDurationSec) ? chunkDurationSec : 5.0);

  let stripped = text.trim();
  if (stripped.startsWith("```")) {
    stripped = stripped.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "").trim();
  }

  let parsed: unknown = undefined;
  try {
    parsed = JSON.parse(stripped);
  } catch {
    const candidates: string[] = [];
    const firstObj = stripped.indexOf("{");
    const lastObj = stripped.lastIndexOf("}");
    if (firstObj !== -1 && lastObj > firstObj) {
      candidates.push(stripped.slice(firstObj, lastObj + 1));
    }
    const firstArr = stripped.indexOf("[");
    const lastArr = stripped.lastIndexOf("]");
    if (firstArr !== -1 && lastArr > firstArr) {
      candidates.push(stripped.slice(firstArr, lastArr + 1));
    }
    for (const cand of candidates) {
      try {
        parsed = JSON.parse(cand);
        break;
      } catch {
        // continue
      }
    }
  }

  let rawItems: Array<Record<string, unknown>> = [];
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    const obj = parsed as Record<string, unknown>;
    for (const key of ["segments", "items", "utterances", "transcript", "results"]) {
      const val = obj[key];
      if (Array.isArray(val)) {
        rawItems = val.filter((x): x is Record<string, unknown> => Boolean(x && typeof x === "object"));
        break;
      }
    }
    if (!rawItems.length && typeof obj.text === "string") {
      const full = obj.text.trim();
      if (full && !isNoSpeechPlaceholder(full)) {
        return [{ start: 0, end: Math.round(safeDur * 100) / 100, text: full }];
      }
      return [];
    }
  } else if (Array.isArray(parsed)) {
    rawItems = parsed.filter((x): x is Record<string, unknown> => Boolean(x && typeof x === "object"));
  }

  if (parsed !== undefined) {
    const valid: Array<{ s: number | null; e: number | null; text: string }> = [];
    for (const item of rawItems) {
      const segText = String(item.text ?? item.content ?? item.transcript ?? "").trim();
      if (!segText || isNoSpeechPlaceholder(segText)) continue;
      const s = parseTimestampSeconds(item.start ?? item.start_time ?? item.startTime ?? item.from);
      const e = parseTimestampSeconds(item.end ?? item.end_time ?? item.endTime ?? item.to);
      valid.push({ s, e, text: segText });
    }
    const n = valid.length;
    return valid.map((v, idx) => {
      const startRaw = v.s ?? (safeDur * idx) / Math.max(1, n);
      const start = Math.max(0, Math.min(safeDur, startRaw));
      let end: number;
      if (v.e === null || v.e <= start) {
        const nextS = idx + 1 < n ? valid[idx + 1].s : null;
        const fallbackEnd = nextS !== null && nextS > start ? nextS : (safeDur * (idx + 1)) / Math.max(1, n);
        end = Math.max(start + 0.3, Math.min(safeDur, fallbackEnd));
      } else {
        end = Math.max(start + 0.2, Math.min(safeDur, v.e));
      }
      return {
        start: Math.round(start * 100) / 100,
        end: Math.round(end * 100) / 100,
        text: v.text,
      };
    });
  }

  const lineHits: Array<{ s: number; e: number | null; text: string }> = [];
  for (const line of stripped.split(/\r?\n/)) {
    const m = TIMESTAMP_LINE_RE.exec(line);
    if (!m) continue;
    const s = parseTimestampSeconds(m[1]);
    const e = m[2] ? parseTimestampSeconds(m[2]) : null;
    const segText = m[3].trim();
    if (s !== null && segText && !isNoSpeechPlaceholder(segText)) {
      lineHits.push({
        s: Math.min(safeDur, s),
        e: e !== null ? Math.min(safeDur, e) : null,
        text: segText,
      });
    }
  }
  if (lineHits.length) {
    return lineHits.map((h, idx) => {
      let end = h.e;
      if (end === null || end <= h.s) {
        const nextS = idx + 1 < lineHits.length ? lineHits[idx + 1].s : safeDur;
        end = Math.max(h.s + 0.3, Math.min(safeDur, nextS));
      }
      return {
        start: Math.round(h.s * 100) / 100,
        end: Math.round(end * 100) / 100,
        text: h.text,
      };
    });
  }

  if (isNoSpeechPlaceholder(stripped)) return [];
  return [{ start: 0, end: Math.round(safeDur * 100) / 100, text: stripped }];
}
