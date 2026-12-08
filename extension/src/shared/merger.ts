import type { SpeakerStat, TranscriptSegment } from "./types";

function normalizeText(text: string): string {
  return text
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]/gu, "");
}

function charBigramSimilarity(a: string, b: string): number {
  if (!a || !b) return 0;
  if (a === b) return 1;
  if (a.length < 2 || b.length < 2) {
    return a.includes(b) || b.includes(a) ? 0.8 : 0;
  }
  const bigramsA = new Map<string, number>();
  for (let i = 0; i < a.length - 1; i += 1) {
    const gram = a.slice(i, i + 2);
    bigramsA.set(gram, (bigramsA.get(gram) ?? 0) + 1);
  }
  let overlap = 0;
  for (let i = 0; i < b.length - 1; i += 1) {
    const gram = b.slice(i, i + 2);
    const cnt = bigramsA.get(gram) ?? 0;
    if (cnt > 0) {
      overlap += 1;
      bigramsA.set(gram, cnt - 1);
    }
  }
  return (2 * overlap) / (a.length - 1 + (b.length - 1));
}

function overlapRatio(aStart: number, aEnd: number, bStart: number, bEnd: number): number {
  const inter = Math.max(0, Math.min(aEnd, bEnd) - Math.max(aStart, bStart));
  if (inter <= 0) return 0;
  const dur = Math.max(0.05, aEnd - aStart);
  return inter / dur;
}

export function suppressBrowserEcho(
  micSegments: TranscriptSegment[],
  remoteSegments: TranscriptSegment[]
): { kept: TranscriptSegment[]; droppedCount: number } {
  if (!micSegments.length || !remoteSegments.length) {
    return { kept: micSegments, droppedCount: 0 };
  }

  const kept: TranscriptSegment[] = [];
  let droppedCount = 0;

  for (const m of micSegments) {
    const mNorm = normalizeText(m.text);
    let isEcho = false;

    for (const r of remoteSegments) {
      const ov = overlapRatio(m.start, m.end, r.start - 0.8, r.end + 0.8);
      if (ov < 0.35) continue;
      const rNorm = normalizeText(r.text);
      if (!mNorm || !rNorm) continue;
      const sim = charBigramSimilarity(mNorm, rNorm);
      if (sim >= 0.65) {
        isEcho = true;
        break;
      }
    }

    if (isEcho) {
      droppedCount += 1;
    } else {
      kept.push(m);
    }
  }

  return { kept, droppedCount };
}

export function mergeDualTrackSegments(
  micSegments: TranscriptSegment[],
  remoteSegments: TranscriptSegment[],
  coalesceGapSec = 1.2
): TranscriptSegment[] {
  const combined = [...micSegments, ...remoteSegments]
    .filter((s) => s.text.trim().length > 0)
    .sort((a, b) => a.start - b.start || a.end - b.end);

  const merged: TranscriptSegment[] = [];
  for (const seg of combined) {
    const prev = merged[merged.length - 1];
    if (
      prev &&
      prev.speaker === seg.speaker &&
      prev.source === seg.source &&
      seg.start - prev.end <= coalesceGapSec
    ) {
      prev.end = Math.max(prev.end, seg.end);
      const endsWithPunct = /[。！？.!?]$/.test(prev.text.trim());
      prev.text = `${prev.text.trim()}${endsWithPunct ? "" : "，"}${seg.text.trim()}`;
    } else {
      merged.push({ ...seg, text: seg.text.trim() });
    }
  }
  return merged;
}

export function renameSpeakerInSegments(
  segments: TranscriptSegment[],
  oldSpeaker: string,
  newSpeaker: string
): TranscriptSegment[] {
  const cleanNew = newSpeaker.trim();
  if (!cleanNew || cleanNew === oldSpeaker) return segments;
  return segments.map((seg) =>
    seg.speaker === oldSpeaker ? { ...seg, speaker: cleanNew } : seg
  );
}

export function computeSpeakerStats(segments: TranscriptSegment[]): SpeakerStat[] {
  if (!segments.length) return [];

  const buckets = new Map<string, SpeakerStat>();
  for (const seg of segments) {
    const dur = Math.max(0.2, seg.end - seg.start);
    const existing = buckets.get(seg.speaker);
    if (existing) {
      existing.durationSec += dur;
      existing.segmentCount += 1;
      existing.charCount += seg.text.trim().length;
    } else {
      buckets.set(seg.speaker, {
        speaker: seg.speaker,
        durationSec: dur,
        sharePercent: 0,
        segmentCount: 1,
        charCount: seg.text.trim().length,
        source: seg.source,
      });
    }
  }

  const totalSpeaking = Array.from(buckets.values()).reduce((sum, s) => sum + s.durationSec, 0) || 1;
  return Array.from(buckets.values())
    .map((item) => ({
      ...item,
      durationSec: Math.round(item.durationSec * 10) / 10,
      sharePercent: Math.round((item.durationSec / totalSpeaking) * 1000) / 10,
    }))
    .sort((a, b) => b.durationSec - a.durationSec);
}
