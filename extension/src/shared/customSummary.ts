/**
 * Custom (profession template) summary: prompt assembly, output normalization
 * and lightweight block parsing for rendering / export.
 *
 * The SAME system prompt and user-prompt layout are used by:
 *   - server/app/analyzer.py `generate_custom_summary` (local engine + cloud hub)
 *   - the browser-direct fallback in shared/api.ts (user's own LLM key)
 * Keep them in sync.
 */

import type { CustomSummary, MeetingRecord, TranscriptSegment } from "./types";

function formatMmSs(seconds: number): string {
  const safe = Math.max(0, Math.round(seconds || 0));
  return `${String(Math.floor(safe / 60)).padStart(2, "0")}:${String(safe % 60).padStart(2, "0")}`;
}

export const CUSTOM_SUMMARY_TRANSCRIPT_MAX_CHARS = 60000;

export const CUSTOM_SUMMARY_SYSTEM_PROMPT = `你是一位细致、可靠的中文写作助手。用户会提供一段录音的逐字稿，以及一份“总结模板要求”。请严格按照模板要求的板块、顺序、语气与字数，基于逐字稿写出总结。

必须遵守：
1. 只输出总结正文本身，不要任何开场白、解释或结束语，不要输出 JSON 或代码块。
2. 输出为适合直接粘贴到微信的纯文本：板块标题使用【】，列表使用“1. ”或“- ”，不要使用 #、**、> 等 Markdown 符号。
3. 逐字稿中没有的信息绝不编造；模板要求但缺失的信息，按模板说明留空或写“____（待补充）”。
4. 逐字稿由语音识别生成，可能有同音错别字，请结合上下文理解并在总结中使用正确的用词。`;

export function buildTranscriptText(
  segments: TranscriptSegment[],
  maxChars = CUSTOM_SUMMARY_TRANSCRIPT_MAX_CHARS
): string {
  const lines: string[] = [];
  let total = 0;
  for (const s of segments) {
    const text = String(s.text || "").trim();
    if (!text) continue;
    const line = `[${formatMmSs(s.start)}] ${s.speaker || "发言人"}: ${text}`;
    if (total + line.length + 1 > maxChars) break;
    lines.push(line);
    total += line.length + 1;
  }
  return lines.join("\n");
}

function formatRecordedAt(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  const weekday = "日一二三四五六"[d.getDay()];
  return `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日（周${weekday}）${pad(d.getHours())}:${pad(
    d.getMinutes()
  )}`;
}

export function buildCustomSummaryUserPrompt(params: {
  title: string;
  recordedAt: string;
  durationSec: number;
  templateName: string;
  templatePrompt: string;
  transcript: string;
}): string {
  const meta = [`标题：${params.title || "未命名录音"}`];
  if (params.recordedAt) meta.push(`录音开始时间：${params.recordedAt}`);
  if (params.durationSec > 0) meta.push(`录音时长：约 ${Math.max(1, Math.round(params.durationSec / 60))} 分钟`);
  return [
    `【总结模板：${params.templateName || "自定义总结"}】`,
    params.templatePrompt.trim(),
    "",
    "【录音信息】",
    ...meta,
    "",
    "【逐字稿】",
    params.transcript,
  ].join("\n");
}

export function buildCustomSummaryPayload(meeting: MeetingRecord) {
  return {
    title: meeting.title,
    duration: meeting.durationSec,
    recordedAt: formatRecordedAt(meeting.createdAt),
    segments: meeting.segments.map((s) => ({ start: s.start, end: s.end, speaker: s.speaker, text: s.text })),
  };
}

export function recordedAtLabel(meeting: Pick<MeetingRecord, "createdAt">): string {
  return formatRecordedAt(meeting.createdAt);
}

/** Cleans LLM output into WeChat-friendly plain text (no code fences / Markdown emphasis). */
export function normalizeSummaryContent(raw: string): string {
  let text = String(raw || "").replace(/\r\n?/g, "\n").trim();
  text = text.replace(/^```[a-zA-Z]*\s*\n?/, "").replace(/\n?```\s*$/, "");
  const lines = text.split("\n").map((line) => {
    let l = line.replace(/\s+$/, "");
    // "## 课程内容" / "**课程内容**" headings -> 【课程内容】
    const md = l.match(/^\s{0,3}#{1,6}\s+(.+?)\s*#*$/);
    if (md) l = `【${md[1].replace(/^【|】$/g, "").replace(/\*\*/g, "").trim()}】`;
    const boldOnly = l.match(/^\s*\*\*([^*]{1,20})\*\*[:：]?\s*$/);
    if (boldOnly) l = `【${boldOnly[1].trim()}】`;
    l = l.replace(/\*\*(.+?)\*\*/g, "$1").replace(/__(.+?)__/g, "$1");
    l = l.replace(/^\s*[*•·]\s+/, "- ");
    l = l.replace(/^\s*>\s?/, "");
    return l;
  });
  return lines
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

export type SummaryBlock =
  | { type: "heading"; text: string }
  | { type: "para"; text: string }
  | { type: "item"; marker: string; text: string }
  | { type: "gap" };

/** Parses normalized content into display blocks: 【heading】, list items and paragraphs. */
export function parseSummaryBlocks(content: string): SummaryBlock[] {
  const blocks: SummaryBlock[] = [];
  for (const rawLine of String(content || "").split("\n")) {
    const line = rawLine.trim();
    if (!line) {
      if (blocks.length && blocks[blocks.length - 1].type !== "gap") blocks.push({ type: "gap" });
      continue;
    }
    const heading = line.match(/^【([^【】]{1,24})】\s*[:：]?\s*(.*)$/);
    if (heading) {
      blocks.push({ type: "heading", text: heading[1].trim() });
      if (heading[2].trim()) blocks.push({ type: "para", text: heading[2].trim() });
      continue;
    }
    const item = line.match(/^(\d{1,2}[.、)]|[-–])\s*(.+)$/);
    if (item) {
      const marker = /^[-–]$/.test(item[1]) ? "•" : item[1].replace(/[、)]$/, ".");
      blocks.push({ type: "item", marker, text: item[2].trim() });
      continue;
    }
    blocks.push({ type: "para", text: line });
  }
  while (blocks.length && blocks[blocks.length - 1].type === "gap") blocks.pop();
  return blocks;
}

export function customSummaryToPlainText(summary: CustomSummary): string {
  return normalizeSummaryContent(summary.content);
}

export function customSummaryToMarkdown(summary: CustomSummary, headingLevel = 2): string {
  const h = "#".repeat(Math.min(6, Math.max(1, headingLevel)));
  const out: string[] = [];
  for (const b of parseSummaryBlocks(summary.content)) {
    if (b.type === "heading") out.push("", `${h} ${b.text}`, "");
    else if (b.type === "item") out.push(b.marker === "•" ? `- ${b.text}` : `${b.marker} ${b.text}`);
    else if (b.type === "para") out.push(b.text);
    else out.push("");
  }
  return out
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

export function exportCustomSummaryMarkdown(meeting: MeetingRecord, summary: CustomSummary): string {
  const lines = [`# ${meeting.title} · ${summary.templateName}`, ""];
  const when = recordedAtLabel(meeting);
  if (when) lines.push(`> 录音时间：${when}`, "");
  lines.push(customSummaryToMarkdown(summary, 2), "");
  return lines.join("\n");
}

/** Ordered list of saved custom summaries (most recently updated first). */
export function listCustomSummaries(meeting: MeetingRecord): CustomSummary[] {
  return Object.values(meeting.customSummaries || {})
    .filter((s) => s && typeof s.content === "string" && s.content.trim())
    .sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));
}
