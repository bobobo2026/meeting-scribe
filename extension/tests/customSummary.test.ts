import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CustomSummaryInputError,
  DEFAULT_CLOUD_HUB_URL,
  fetchNativeRecordingResult,
  generateCustomSummaryRemote,
} from "../src/shared/api";
import {
  buildCustomSummaryUserPrompt,
  buildTranscriptText,
  exportCustomSummaryMarkdown,
  normalizeSummaryContent,
  parseSummaryBlocks,
} from "../src/shared/customSummary";
import { exportToMarkdown } from "../src/shared/exporters";
import { TEACHER_PARENT_FEEDBACK_PROMPT } from "../src/shared/professions";
import { DEFAULT_SETTINGS, type AppSettings, type MeetingRecord } from "../src/shared/types";
import { renderSummaryBodyHtml } from "../src/studio/professionUi";

const FEEDBACK = `小明家长您好，以下是今天的课后反馈：
【课程内容】
1. 分数的加减法
2. 应用题练习
【上课时间】12月15日 19:00-20:00
【学生状态】
- 专注度高，回答积极
【课后作业】完成练习册第 12 页
【其他补充】下节课讲小数，继续加油！`;

function makeMeeting(extra: Partial<MeetingRecord> = {}): MeetingRecord {
  return {
    id: "mtg-1",
    title: "五年级数学一对一",
    createdAt: "2026-12-15T11:00:00.000Z",
    updatedAt: "2026-12-15T12:00:00.000Z",
    durationSec: 3600,
    mode: "mic_only",
    language: "zh",
    echoFilteredCount: 0,
    segments: [
      { id: "s1", start: 3, end: 8, speaker: "我", source: "mic", text: "今天我们学习分数的加减法。" },
      { id: "s2", start: 9, end: 12, speaker: "参会人 A", source: "remote", text: "老师我会了！" },
    ],
    speakerStats: [],
    speakerEmbeddings: {},
    analysis: { provider: "llm:deepseek-chat", summary: "数学课", keyDecisions: [], actionItems: [], topics: [], keywords: [] },
    ...extra,
  };
}

const TEMPLATE = { name: "家长课后反馈", prompt: TEACHER_PARENT_FEEDBACK_PROMPT };
const settingsNoLlm: AppSettings = { ...DEFAULT_SETTINGS, llm: { ...DEFAULT_SETTINGS.llm, apiKey: "" } };

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

describe("custom summary content helpers", () => {
  it("normalizes Markdown-ish LLM output into WeChat-ready plain text", () => {
    const raw = "```\n## 课程内容\n**重点**：分数\n* 练习 3 道题\n\n\n\n> 继续加油\n```";
    expect(normalizeSummaryContent(raw)).toBe("【课程内容】\n重点：分数\n- 练习 3 道题\n\n继续加油");
  });

  it("parses 【headings】, numbered / bulleted items and paragraphs", () => {
    const blocks = parseSummaryBlocks(FEEDBACK);
    expect(blocks[0]).toEqual({ type: "para", text: "小明家长您好，以下是今天的课后反馈：" });
    expect(blocks.filter((b) => b.type === "heading").map((b) => (b as { text: string }).text)).toEqual([
      "课程内容",
      "上课时间",
      "学生状态",
      "课后作业",
      "其他补充",
    ]);
    expect(blocks).toContainEqual({ type: "item", marker: "1.", text: "分数的加减法" });
    expect(blocks).toContainEqual({ type: "item", marker: "•", text: "专注度高，回答积极" });
    // Inline value after a heading becomes its own paragraph
    expect(blocks).toContainEqual({ type: "para", text: "12月15日 19:00-20:00" });
  });

  it("renders summary HTML safely (escapes untrusted model output)", () => {
    const html = renderSummaryBodyHtml('【课程内容】\n<img src=x onerror="alert(1)">');
    expect(html).toContain('<h4 class="cs-sec-title">课程内容</h4>');
    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;img");
  });

  it("builds the user prompt with template, recording meta and transcript", () => {
    const meeting = makeMeeting();
    const prompt = buildCustomSummaryUserPrompt({
      title: meeting.title,
      recordedAt: "2026年12月15日（周二）19:00",
      durationSec: meeting.durationSec,
      templateName: TEMPLATE.name,
      templatePrompt: TEMPLATE.prompt,
      transcript: buildTranscriptText(meeting.segments),
    });
    expect(prompt).toContain("【总结模板：家长课后反馈】");
    expect(prompt).toContain("【上课时间】");
    expect(prompt).toContain("录音时长：约 60 分钟");
    expect(prompt).toContain("[00:03] 我: 今天我们学习分数的加减法。");
  });
});

describe("custom summary persistence & export", () => {
  const meeting = makeMeeting({
    customSummaries: {
      "teacher-parent-feedback": {
        templateId: "teacher-parent-feedback",
        templateName: "家长课后反馈",
        professionId: "teacher",
        content: FEEDBACK,
        provider: "cloud:deepseek-chat",
        createdAt: "2026-12-15T12:00:00.000Z",
        updatedAt: "2026-12-15T12:00:00.000Z",
      },
    },
  });

  it("full Markdown export keeps the standard minutes and appends the custom summary", () => {
    const md = exportToMarkdown(meeting);
    expect(md).toContain("## 一、会议核心摘要");
    expect(md).toContain("## 专属总结 · 家长课后反馈");
    expect(md).toContain("### 课后作业");
    expect(md.indexOf("专属总结")).toBeLessThan(md.indexOf("## 六、完整分角色逐字稿"));
  });

  it("standalone custom summary Markdown export", () => {
    const md = exportCustomSummaryMarkdown(meeting, meeting.customSummaries!["teacher-parent-feedback"]);
    expect(md.startsWith("# 五年级数学一对一 · 家长课后反馈")).toBe(true);
    expect(md).toContain("## 课程内容");
    expect(md).toContain("1. 分数的加减法");
    expect(md).toContain("- 专注度高，回答积极");
  });

  it("history reload from the local engine keeps customSummaries", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse(200, meeting)));
    const loaded = await fetchNativeRecordingResult("http://127.0.0.1:8765", "sess-1");
    expect(loaded?.customSummaries?.["teacher-parent-feedback"]?.content).toBe(FEEDBACK);
    expect(loaded?.analysis.summary).toBe("数学课");
  });
});

describe("generateCustomSummaryRemote routing", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("uses the local engine endpoint when available", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push(url);
        if (url.endsWith("/health")) return jsonResponse(200, { status: "ok" });
        if (url.endsWith("/api/custom-summary")) return jsonResponse(200, { content: "## 课程内容\n分数", provider: "llm:qwen" });
        return jsonResponse(404, {});
      })
    );
    const res = await generateCustomSummaryRemote(makeMeeting(), TEMPLATE, settingsNoLlm);
    expect(res).toEqual({ content: "【课程内容】\n分数", provider: "llm:qwen" });
    expect(calls.some((u) => u.startsWith(DEFAULT_CLOUD_HUB_URL))).toBe(false);
  });

  it("falls back to the cloud hub when an older local engine lacks the route (404)", async () => {
    const bodies: Record<string, unknown> = {};
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith("/health")) return jsonResponse(200, { status: "ok" });
        if (url.startsWith("http://127.0.0.1")) return jsonResponse(404, { detail: "Not Found" });
        bodies[url] = JSON.parse(String(init?.body || "{}"));
        return jsonResponse(200, { content: FEEDBACK, provider: "cloud:deepseek-chat" });
      })
    );
    const res = await generateCustomSummaryRemote(makeMeeting(), TEMPLATE, settingsNoLlm);
    expect(res.provider).toBe("cloud:deepseek-chat");
    const sent = bodies[`${DEFAULT_CLOUD_HUB_URL}/api/custom-summary`] as Record<string, unknown>;
    expect(sent.templatePrompt).toBe(TEACHER_PARENT_FEEDBACK_PROMPT);
    expect(sent).not.toHaveProperty("llmConfig");
    expect((sent.segments as unknown[]).length).toBe(2);
  });

  it("surfaces template validation errors without retrying elsewhere", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/health")) return jsonResponse(503, {});
      return jsonResponse(400, { detail: "模板不能超过 4000 字" });
    });
    vi.stubGlobal("fetch", fetchMock);
    await expect(generateCustomSummaryRemote(makeMeeting(), TEMPLATE, settingsNoLlm)).rejects.toBeInstanceOf(
      CustomSummaryInputError
    );
    await expect(
      generateCustomSummaryRemote(makeMeeting(), { name: "x", prompt: "  " }, settingsNoLlm)
    ).rejects.toThrow("模板内容为空");
    await expect(
      generateCustomSummaryRemote(makeMeeting({ segments: [] }), TEMPLATE, settingsNoLlm)
    ).rejects.toThrow("没有可用的逐字稿");
  });

  it("reports a friendly error when every route is down", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => (url.endsWith("/health") ? jsonResponse(500, {}) : jsonResponse(503, { detail: "云端 AI 服务繁忙" })))
    );
    await expect(generateCustomSummaryRemote(makeMeeting(), TEMPLATE, settingsNoLlm)).rejects.toThrow(/AI 服务暂时不可用/);
  });
});
