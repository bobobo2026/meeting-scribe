import { describe, expect, it } from "vitest";
import {
  computeSpeakerStats,
  mergeDualTrackSegments,
  renameSpeakerInSegments,
  suppressBrowserEcho,
} from "../src/shared/merger";
import type { TranscriptSegment } from "../src/shared/types";

describe("merger and echo suppression", () => {
  it("suppresses acoustic bleed in mic segments matching remote text and time", () => {
    const mic: TranscriptSegment[] = [
      { id: "m1", start: 1.0, end: 4.0, speaker: "我", source: "mic", text: "今天下午三点开始前端代码评审" },
      { id: "m2", start: 6.0, end: 9.0, speaker: "我", source: "mic", text: "收到，我这边已经把代码提交上去了" },
    ];
    const remote: TranscriptSegment[] = [
      { id: "r1", start: 0.9, end: 3.9, speaker: "参会人 A", source: "remote", text: "今天下午三点开始前端代码评审" },
    ];

    const { kept, droppedCount } = suppressBrowserEcho(mic, remote);
    expect(droppedCount).toBe(1);
    expect(kept).toHaveLength(1);
    expect(kept[0].id).toBe("m2");

    const merged = mergeDualTrackSegments(kept, remote);
    expect(merged.map((s) => s.speaker)).toEqual(["参会人 A", "我"]);
  });

  it("coalesces consecutive segments from same speaker and recalculates stats after rename", () => {
    const mic: TranscriptSegment[] = [
      { id: "m1", start: 0.0, end: 2.0, speaker: "我", source: "mic", text: "第一句" },
      { id: "m2", start: 2.5, end: 4.5, speaker: "我", source: "mic", text: "第二句" },
    ];
    const remote: TranscriptSegment[] = [
      { id: "r1", start: 5.0, end: 9.0, speaker: "参会人 A", source: "remote", text: "同意这个方案" },
    ];
    const merged = mergeDualTrackSegments(mic, remote);
    expect(merged).toHaveLength(2);
    expect(merged[0].text).toBe("第一句，第二句");

    const renamed = renameSpeakerInSegments(merged, "参会人 A", "张工");
    const stats = computeSpeakerStats(renamed);
    expect(stats.map((s) => s.speaker)).toContain("张工");
    expect(stats[0].sharePercent).toBeGreaterThan(0);
  });
});
