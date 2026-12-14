import type { MeetingRecord } from "./types";

export function formatMmSs(seconds: number): string {
  const safe = Math.max(0, Math.round(seconds));
  const mm = Math.floor(safe / 60);
  const ss = safe % 60;
  return `${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
}

export function formatSrtTime(seconds: number): string {
  const safeMs = Math.max(0, Math.round(seconds * 1000));
  const hh = Math.floor(safeMs / 3_600_000);
  const mm = Math.floor((safeMs % 3_600_000) / 60_000);
  const ss = Math.floor((safeMs % 60_000) / 1000);
  const ms = safeMs % 1000;
  return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}:${String(ss).padStart(
    2,
    "0"
  )},${String(ms).padStart(3, "0")}`;
}

export function sanitizeFilename(name: string): string {
  return (
    name
      .trim()
      .replace(/[\\/:*?"<>|]/g, "_")
      .replace(/\s+/g, "_")
      .slice(0, 60) || "会议逐字稿"
  );
}

export function exportToMarkdown(meeting: MeetingRecord): string {
  const lines: string[] = [];
  lines.push(`# ${meeting.title}`);
  lines.push("");
  lines.push(`- **记录时间**：${meeting.createdAt}`);
  lines.push(`- **会议时长**：${formatMmSs(meeting.durationSec)}`);
  lines.push(`- **采集模式**：${meeting.mode}`);
  if (meeting.analysis.keywords.length) {
    lines.push(`- **关键词**：${meeting.analysis.keywords.join(" / ")}`);
  }
  lines.push("");

  lines.push("## 一、会议核心摘要");
  lines.push("");
  lines.push(meeting.analysis.summary || "暂无摘要");
  lines.push("");

  if (meeting.speakerStats.length) {
    lines.push("## 二、发言人统计");
    lines.push("");
    lines.push("| 发言人 | 发言时长 | 占比 | 发言次数 | 字数 |");
    lines.push("| --- | --- | --- | --- | --- |");
    for (const stat of meeting.speakerStats) {
      lines.push(
        `| ${stat.speaker} | ${formatMmSs(stat.durationSec)} | ${stat.sharePercent}% | ${
          stat.segmentCount
        } | ${stat.charCount} |`
      );
    }
    lines.push("");
  }

  lines.push("## 三、关键决议");
  lines.push("");
  if (meeting.analysis.keyDecisions.length) {
    meeting.analysis.keyDecisions.forEach((d, idx) => {
      lines.push(`${idx + 1}. ${d}`);
    });
  } else {
    lines.push("- 暂未识别到明确拍板决议");
  }
  lines.push("");

  lines.push("## 四、待办行动项 (Action Items)");
  lines.push("");
  if (meeting.analysis.actionItems.length) {
    lines.push("| 责任人 | 待办事项 | 时间节点 |");
    lines.push("| --- | --- | --- |");
    for (const item of meeting.analysis.actionItems) {
      lines.push(`| ${item.owner} | ${item.task} | ${item.deadline || "待定"} |`);
    }
  } else {
    lines.push("- 暂未识别到待办行动项");
  }
  lines.push("");

  if (meeting.analysis.topics.length) {
    lines.push("## 五、议题讨论脉络");
    lines.push("");
    for (const topic of meeting.analysis.topics) {
      lines.push(`### ${topic.title} (${topic.timeRange})`);
      for (const pt of topic.points) {
        lines.push(`- ${pt}`);
      }
      lines.push("");
    }
  }

  lines.push("## 六、完整分角色逐字稿");
  lines.push("");
  for (const seg of meeting.segments) {
    lines.push(`**[${formatMmSs(seg.start)}] ${seg.speaker}**：${seg.text}`);
    lines.push("");
  }

  return lines.join("\n");
}

export function exportActionItemsForWechat(meeting: MeetingRecord): string {
  const items = meeting.analysis?.actionItems || [];
  if (!items.length) return "";
  const lines: string[] = [`✅ 会议待办｜${meeting.title}`, ""];
  items.forEach((item, idx) => {
    const owner = (item.owner || "待认领").trim();
    const task = (item.task || "").trim();
    const deadline = (item.deadline || "待定").trim();
    lines.push(`${idx + 1}. 【${owner}】${task}（${deadline}）`);
  });
  return lines.join("\n");
}

export function exportSummaryForWechat(meeting: MeetingRecord): string {
  const lines: string[] = [`📋 会议纪要｜${meeting.title}`];
  if (meeting.durationSec > 0) {
    lines.push(`时长：${formatMmSs(meeting.durationSec)}`);
  }
  if (meeting.analysis?.summary) {
    lines.push("", "【核心摘要】", meeting.analysis.summary.trim());
  }
  if (meeting.analysis?.keyDecisions?.length) {
    lines.push("", "【关键决议】");
    meeting.analysis.keyDecisions.forEach((d, idx) => {
      lines.push(`${idx + 1}. ${d.trim()}`);
    });
  }
  if (meeting.analysis?.actionItems?.length) {
    lines.push("", "【待办行动项】");
    meeting.analysis.actionItems.forEach((item, idx) => {
      const owner = (item.owner || "待认领").trim();
      const task = (item.task || "").trim();
      const deadline = (item.deadline || "待定").trim();
      lines.push(`${idx + 1}. 【${owner}】${task}（${deadline}）`);
    });
  }
  return lines.join("\n");
}

export function exportToTxt(meeting: MeetingRecord): string {
  const header = [
    `会议主题：${meeting.title}`,
    `记录时间：${meeting.createdAt}`,
    `会议时长：${formatMmSs(meeting.durationSec)}`,
    "========================================",
    "",
  ];
  const body = meeting.segments.map(
    (seg) => `[${formatMmSs(seg.start)}] ${seg.speaker}：${seg.text}`
  );
  return [...header, ...body, ""].join("\n");
}

export function exportToSrt(meeting: MeetingRecord): string {
  return meeting.segments
    .map((seg, idx) => {
      const start = formatSrtTime(seg.start);
      const end = formatSrtTime(Math.max(seg.end, seg.start + 0.5));
      return `${idx + 1}\n${start} --> ${end}\n[${seg.speaker}] ${seg.text}\n`;
    })
    .join("\n");
}

export function exportToJson(meeting: MeetingRecord): string {
  const { audioBlob: _a, micBlob: _m, remoteBlob: _r, ...serializable } = meeting;
  return JSON.stringify(serializable, null, 2);
}

export function triggerDownload(
  content: string | Blob,
  filename: string,
  mimeType = "text/plain;charset=utf-8"
): void {
  const blob = content instanceof Blob ? content : new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}
