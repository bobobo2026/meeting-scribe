import { describe, expect, it } from "vitest";
import {
  exportActionItemsForWechat,
  exportSummaryForWechat,
  exportToJson,
  exportToMarkdown,
  exportToSrt,
  exportToTxt,
  extractFilenameFromPath,
  extractFolderLabelFromPath,
  formatMmSs,
  formatSrtTime,
  getRevealButtonLabel,
  sanitizeFilename,
} from "../src/shared/exporters";
import type { MeetingRecord } from "../src/shared/types";

const sampleMeeting: MeetingRecord = {
  id: "mtg-1",
  title: "Q4产品需求评审会",
  createdAt: "2026-12-07T08:00:00Z",
  updatedAt: "2026-12-07T08:30:00Z",
  durationSec: 125,
  mode: "dual",
  language: "zh",
  echoFilteredCount: 1,
  segments: [
    {
      id: "s1",
      start: 1.5,
      end: 6.2,
      speaker: "我",
      source: "mic",
      text: "大家早上好，今天主要评审腾讯会议纪要插件第一版。",
    },
    {
      id: "s2",
      start: 7.0,
      end: 14.5,
      speaker: "王总",
      source: "remote",
      text: "好的，我们决定本周五上线内部试用版，由小李负责测试。",
    },
  ],
  speakerStats: [
    { speaker: "王总", durationSec: 7.5, sharePercent: 61.5, segmentCount: 1, charCount: 27, source: "remote" },
    { speaker: "我", durationSec: 4.7, sharePercent: 38.5, segmentCount: 1, charCount: 25, source: "mic" },
  ],
  speakerEmbeddings: {},
  analysis: {
    provider: "local-heuristic",
    summary: "会议明确了本周五上线内部试用版。",
    keyDecisions: ["本周五上线内部试用版"],
    actionItems: [{ owner: "王总", task: "由小李负责测试", deadline: "本周五" }],
    topics: [{ timeRange: "00:02 - 00:15", title: "上线排期", points: ["确定周五上线"] }],
    keywords: ["上线", "试用版"],
  },
};

describe("exporters", () => {
  it("formats timestamps accurately", () => {
    expect(formatMmSs(125)).toBe("02:05");
    expect(formatSrtTime(7.25)).toBe("00:00:07,250");
    expect(sanitizeFilename("腾讯会议: A/B*测试")).toBe("腾讯会议__A_B_测试");
  });

  it("exports complete markdown report with transcript", () => {
    const md = exportToMarkdown(sampleMeeting);
    expect(md).toContain("# Q4产品需求评审会");
    expect(md).toContain("## 三、关键决议");
    expect(md).toContain("1. 本周五上线内部试用版");
    expect(md).toContain("**[00:02] 我**：大家早上好");
    expect(md).toContain("**[00:07] 王总**：好的，我们决定本周五上线内部试用版");
  });

  it("exports txt, srt, and json without binary blobs", () => {
    const txt = exportToTxt(sampleMeeting);
    expect(txt).toContain("[00:07] 王总：好的");

    const srt = exportToSrt(sampleMeeting);
    expect(srt).toContain("00:00:01,500 --> 00:00:06,200");
    expect(srt).toContain("[王总] 好的");

    const jsonStr = exportToJson({ ...sampleMeeting, audioBlob: new Blob(["abc"]) });
    const parsed = JSON.parse(jsonStr);
    expect(parsed.audioBlob).toBeUndefined();
    expect(parsed.segments).toHaveLength(2);
  });

  it("exports WeChat-ready plain text for action items and summary", () => {
    const actionsText = exportActionItemsForWechat(sampleMeeting);
    expect(actionsText).toContain("✅ 会议待办｜Q4产品需求评审会");
    expect(actionsText).toContain("1. 【王总】由小李负责测试（本周五）");
    expect(actionsText).not.toContain("| --- |");

    const summaryText = exportSummaryForWechat(sampleMeeting);
    expect(summaryText).toContain("📋 会议纪要｜Q4产品需求评审会");
    expect(summaryText).toContain("【核心摘要】");
    expect(summaryText).toContain("【待办行动项】");
    expect(summaryText).toContain("1. 【王总】由小李负责测试（本周五）");
  });

  it("extracts display filenames, folder labels, and platform reveal button labels", () => {
    expect(getRevealButtonLabel("darwin")).toBe("在 Finder 中显示");
    expect(getRevealButtonLabel("win32")).toBe("打开所在文件夹");
    expect(getRevealButtonLabel("chrome")).toBe("打开下载文件夹");

    expect(extractFilenameFromPath("/Users/alice/Downloads/周例会 (1).md", "fallback.md")).toBe("周例会 (1).md");
    expect(extractFilenameFromPath("C:\\Users\\alice\\Downloads\\周例会.txt", "fallback.txt")).toBe("周例会.txt");
    expect(extractFilenameFromPath("", "fallback.md")).toBe("fallback.md");

    expect(extractFolderLabelFromPath("/Users/alice/Downloads/周例会.md")).toBe("下载");
    expect(extractFolderLabelFromPath("C:\\Users\\alice\\Downloads\\周例会.md")).toBe("下载");
    expect(extractFolderLabelFromPath("/Users/alice/Desktop/周例会.md")).toBe("Desktop");
    expect(extractFolderLabelFromPath("/Users/alice/Desktop/周例会.md", "桌面")).toBe("桌面");
  });
});
