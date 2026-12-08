import { computeSpeakerStats, suppressBrowserEcho, mergeDualTrackSegments } from "./merger";
import type {
  AppSettings,
  CaptureMode,
  MeetingAnalysis,
  MeetingRecord,
  TranscriptSegment,
  VoiceprintItem,
} from "./types";
import { sliceAudioBlobTo16kWavChunks } from "./wav";

export interface ProcessingProgress {
  jobId?: string;
  status: "running" | "done" | "error";
  stage:
    | "preparing"
    | "transcribing_mic"
    | "transcribing_remote"
    | "diarizing"
    | "analyzing"
    | "done"
    | "error";
  stageLabel: string;
  detail: string;
  percent: number;
  elapsedSec: number;
  segmentsFound: number;
  latestText: string;
}

export interface ProcessMeetingInput {
  title: string;
  mode: CaptureMode;
  expectedSpeakers: number | null;
  settings: AppSettings;
  micBlob?: Blob;
  remoteBlob?: Blob;
  singleBlob?: Blob;
  onProgress?: (progress: ProcessingProgress) => void;
}

export interface HealthResponse {
  status: string;
  engine: string;
  modelRepo: string;
  localModelCached: boolean;
  resolvedModelPath: string;
  voiceprintsCount: number;
}

export async function checkLocalEngineHealth(serverUrl: string): Promise<HealthResponse | null> {
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 2500);
    const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/health`, {
      signal: controller.signal,
    });
    clearTimeout(timer);
    if (!resp.ok) return null;
    return (await resp.json()) as HealthResponse;
  } catch {
    return null;
  }
}

export async function transcribeLiveChunk(
  serverUrl: string,
  chunk: Blob,
  source: "mic" | "remote",
  offsetSec: number,
  language = "zh"
): Promise<TranscriptSegment[]> {
  const form = new FormData();
  form.append("audio", chunk, `${source}-live.webm`);
  form.append("source", source);
  form.append("language", language);
  form.append("offset_sec", String(offsetSec));

  const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/api/transcribe-live`, {
    method: "POST",
    body: form,
  });
  if (!resp.ok) return [];
  const data = (await resp.json()) as { segments?: TranscriptSegment[] };
  return data.segments ?? [];
}

async function pollJobUntilComplete<T>(
  serverUrl: string,
  jobId: string,
  onProgress?: (progress: ProcessingProgress) => void
): Promise<T> {
  const base = serverUrl.replace(/\/$/, "");
  while (true) {
    const resp = await fetch(`${base}/api/jobs/${encodeURIComponent(jobId)}`);
    if (!resp.ok) {
      throw new Error(`查询转写进度失败 (${resp.status}): ${await resp.text()}`);
    }
    const snap = (await resp.json()) as ProcessingProgress & {
      result?: T;
      error?: string | null;
    };
    onProgress?.({
      jobId: snap.jobId,
      status: snap.status,
      stage: snap.stage,
      stageLabel: snap.stageLabel,
      detail: snap.detail,
      percent: snap.percent,
      elapsedSec: snap.elapsedSec,
      segmentsFound: snap.segmentsFound,
      latestText: snap.latestText,
    });
    if (snap.status === "done" && snap.result) {
      return snap.result;
    }
    if (snap.status === "error") {
      throw new Error(snap.error || snap.detail || "本地转写分析失败");
    }
    await new Promise((resolve) => setTimeout(resolve, 350));
  }
}

async function processViaLocalEngine(
  input: ProcessMeetingInput
): Promise<Omit<MeetingRecord, "id" | "createdAt" | "updatedAt" | "mode" | "language">> {
  const form = new FormData();
  form.append("title", input.title);
  form.append("mode", input.mode);
  form.append("language", input.settings.language || "zh");
  form.append("my_name", input.settings.myName || "我");
  if (input.expectedSpeakers && input.expectedSpeakers > 0) {
    form.append("expected_speakers", String(input.expectedSpeakers));
  }
  if (input.settings.llm.apiKey.trim()) {
    form.append("llm_config", JSON.stringify(input.settings.llm));
  }
  if (input.settings.engineMode === "cloud" && input.settings.cloudAsr.apiKey.trim()) {
    form.append(
      "asr_config",
      JSON.stringify({ mode: "cloud", ...input.settings.cloudAsr })
    );
  }

  if (input.micBlob && input.micBlob.size > 0) {
    form.append("mic_audio", input.micBlob, "mic.webm");
  }
  if (input.remoteBlob && input.remoteBlob.size > 0) {
    form.append("remote_audio", input.remoteBlob, "remote.webm");
  }
  if (input.singleBlob && input.singleBlob.size > 0) {
    form.append("audio", input.singleBlob, "meeting-audio.webm");
  }

  const base = input.settings.localServerUrl.replace(/\/$/, "");
  const startResp = await fetch(`${base}/api/meetings/process/start`, {
    method: "POST",
    body: form,
  });
  if (startResp.ok) {
    const { jobId } = (await startResp.json()) as { jobId: string };
    return pollJobUntilComplete<
      Omit<MeetingRecord, "id" | "createdAt" | "updatedAt" | "mode" | "language">
    >(base, jobId, input.onProgress);
  }
  if (startResp.status !== 404) {
    const errText = await startResp.text();
    throw new Error(`本地转写分析引擎返回错误 (${startResp.status}): ${errText}`);
  }

  const resp = await fetch(`${base}/api/meetings/process`, {
    method: "POST",
    body: form,
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`本地转写分析引擎返回错误 (${resp.status}): ${errText}`);
  }
  return (await resp.json()) as Omit<
    MeetingRecord,
    "id" | "createdAt" | "updatedAt" | "mode" | "language"
  >;
}

async function callCloudAsrOnWav(
  wavBlob: Blob,
  offsetSec: number,
  speaker: string,
  source: "mic" | "remote",
  settings: AppSettings
): Promise<TranscriptSegment[]> {
  const url = `${settings.cloudAsr.apiBase.replace(/\/$/, "")}/audio/transcriptions`;
  const form = new FormData();
  form.append("file", wavBlob, `${source}.wav`);
  form.append("model", settings.cloudAsr.model);
  form.append("response_format", "verbose_json");
  if (settings.language && settings.language !== "auto") {
    form.append("language", settings.language);
  }

  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${settings.cloudAsr.apiKey}`,
    },
    body: form,
  });
  if (!resp.ok) {
    const msg = await resp.text();
    throw new Error(`云端语音转写失败 (${resp.status}): ${msg}`);
  }
  const data = (await resp.json()) as {
    text?: string;
    segments?: Array<{ start?: number; end?: number; text?: string }>;
  };

  if (Array.isArray(data.segments) && data.segments.length) {
    return data.segments
      .map((seg, idx) => ({
        id: `c-${source}-${idx}-${Math.random().toString(36).slice(2, 6)}`,
        start: Math.round((offsetSec + (seg.start ?? 0)) * 100) / 100,
        end: Math.round((offsetSec + (seg.end ?? (seg.start ?? 0) + 1)) * 100) / 100,
        speaker,
        source,
        text: String(seg.text ?? "").trim(),
      }))
      .filter((s) => s.text.length > 0);
  }

  const fullText = String(data.text ?? "").trim();
  if (!fullText) return [];
  return [
    {
      id: `c-${source}-${Math.random().toString(36).slice(2, 8)}`,
      start: offsetSec,
      end: offsetSec + 5,
      speaker,
      source,
      text: fullText,
    },
  ];
}

export function buildLocalBrowserAnalysis(
  title: string,
  segments: TranscriptSegment[],
  durationSec: number
): MeetingAnalysis {
  if (!segments.length) {
    return {
      provider: "browser-fallback",
      summary: `「${title}」未识别到有效语音文本。`,
      keyDecisions: [],
      actionItems: [],
      topics: [],
      keywords: [],
    };
  }
  const decisions: string[] = [];
  const actions: Array<{ owner: string; task: string; deadline: string }> = [];
  for (const s of segments) {
    if (/(决定|确定|结论|同意|拍板|定下来)/.test(s.text)) {
      decisions.push(s.text);
    }
    if (/(负责|跟进|明天|下周|周[一二三四五六日]|完成|提交|联调)/.test(s.text)) {
      actions.push({ owner: s.speaker, task: s.text, deadline: "待定" });
    }
  }
  const speakers = Array.from(new Set(segments.map((s) => s.speaker)));
  return {
    provider: "browser-fallback",
    summary: `会议「${title}」共记录 ${segments.length} 条发言（参与人：${speakers.join(
      "、"
    )}），总时长约 ${Math.round(durationSec)} 秒。`,
    keyDecisions: decisions.slice(0, 6),
    actionItems: actions.slice(0, 8),
    topics: [],
    keywords: [],
  };
}

async function analyzeViaCloudLlmDirect(
  title: string,
  segments: TranscriptSegment[],
  durationSec: number,
  settings: AppSettings
): Promise<MeetingAnalysis> {
  if (!settings.llm.apiKey.trim() || !settings.llm.apiBase.trim()) {
    return buildLocalBrowserAnalysis(title, segments, durationSec);
  }
  const lines = segments
    .map((s) => `[${Math.floor(s.start)}s] ${s.speaker}: ${s.text}`)
    .join("\n")
    .slice(0, 24000);
  const url = `${settings.llm.apiBase.replace(/\/$/, "")}/chat/completions`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${settings.llm.apiKey}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: settings.llm.model || "deepseek-chat",
      temperature: 0.2,
      messages: [
        {
          role: "system",
          content:
            '输出合法JSON：{"summary":"","keyDecisions":[""],"actionItems":[{"owner":"","task":"","deadline":""}],"topics":[{"timeRange":"","title":"","points":[""]}],"keywords":[""]}',
        },
        {
          role: "user",
          content: `会议主题：${title}\n逐字稿：\n${lines}`,
        },
      ],
    }),
  });
  if (!resp.ok) {
    return buildLocalBrowserAnalysis(title, segments, durationSec);
  }
  const payload = (await resp.json()) as {
    choices?: Array<{ message?: { content?: string } }>;
  };
  const raw = payload.choices?.[0]?.message?.content?.trim() ?? "";
  try {
    const clean = raw.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "");
    const parsed = JSON.parse(clean) as Partial<MeetingAnalysis>;
    return {
      provider: `llm:${settings.llm.model}`,
      summary: parsed.summary || "",
      keyDecisions: parsed.keyDecisions || [],
      actionItems: parsed.actionItems || [],
      topics: parsed.topics || [],
      keywords: parsed.keywords || [],
    };
  } catch {
    return buildLocalBrowserAnalysis(title, segments, durationSec);
  }
}

async function processViaCloudDirect(
  input: ProcessMeetingInput
): Promise<Omit<MeetingRecord, "id" | "createdAt" | "updatedAt" | "mode" | "language">> {
  if (!input.settings.cloudAsr.apiKey.trim()) {
    throw new Error(
      "本地引擎未启动且未配置云端 ASR API Key。请运行 ./scripts/start-server.sh 启动本地引擎，或在「设置」中填入云端 ASR Key。"
    );
  }

  const micSegs: TranscriptSegment[] = [];
  const remoteSegs: TranscriptSegment[] = [];
  let maxDuration = 0;

  if (input.micBlob && input.micBlob.size > 0) {
    const chunks = await sliceAudioBlobTo16kWavChunks(input.micBlob);
    for (const c of chunks) {
      maxDuration = Math.max(maxDuration, c.offsetSec + c.durationSec);
      const segs = await callCloudAsrOnWav(
        c.wavBlob,
        c.offsetSec,
        input.settings.myName || "我",
        "mic",
        input.settings
      );
      micSegs.push(...segs);
    }
  }

  const targetRemote = input.remoteBlob || input.singleBlob;
  if (targetRemote && targetRemote.size > 0) {
    const chunks = await sliceAudioBlobTo16kWavChunks(targetRemote);
    for (const c of chunks) {
      maxDuration = Math.max(maxDuration, c.offsetSec + c.durationSec);
      const segs = await callCloudAsrOnWav(
        c.wavBlob,
        c.offsetSec,
        "腾讯会议参会人",
        "remote",
        input.settings
      );
      remoteSegs.push(...segs);
    }
  }

  const { kept, droppedCount } = suppressBrowserEcho(micSegs, remoteSegs);
  const merged = mergeDualTrackSegments(kept, remoteSegs);
  const speakerStats = computeSpeakerStats(merged);
  const analysis = await analyzeViaCloudLlmDirect(
    input.title,
    merged,
    maxDuration,
    input.settings
  );

  return {
    title: input.title,
    durationSec: Math.round(maxDuration * 10) / 10,
    echoFilteredCount: droppedCount,
    segments: merged,
    speakerStats,
    speakerEmbeddings: {},
    analysis,
  };
}

export async function processMeetingAudio(
  input: ProcessMeetingInput
): Promise<Omit<MeetingRecord, "id" | "createdAt" | "updatedAt" | "mode" | "language">> {
  const health = await checkLocalEngineHealth(input.settings.localServerUrl);
  if (health?.status === "ok") {
    return processViaLocalEngine(input);
  }
  return processViaCloudDirect(input);
}

export async function reanalyzeMeetingRemote(
  meeting: MeetingRecord,
  settings: AppSettings
): Promise<{ speakerStats: MeetingRecord["speakerStats"]; analysis: MeetingAnalysis }> {
  const health = await checkLocalEngineHealth(settings.localServerUrl);
  if (health?.status === "ok") {
    const resp = await fetch(
      `${settings.localServerUrl.replace(/\/$/, "")}/api/meetings/reanalyze`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: meeting.title,
          duration: meeting.durationSec,
          segments: meeting.segments,
          llmConfig: settings.llm.apiKey.trim() ? settings.llm : null,
        }),
      }
    );
    if (resp.ok) {
      return (await resp.json()) as {
        speakerStats: MeetingRecord["speakerStats"];
        analysis: MeetingAnalysis;
      };
    }
  }

  return {
    speakerStats: computeSpeakerStats(meeting.segments),
    analysis: await analyzeViaCloudLlmDirect(
      meeting.title,
      meeting.segments,
      meeting.durationSec,
      settings
    ),
  };
}

export async function fetchVoiceprints(serverUrl: string): Promise<VoiceprintItem[]> {
  const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/api/voiceprints`);
  if (!resp.ok) return [];
  const data = (await resp.json()) as { items?: VoiceprintItem[] };
  return data.items ?? [];
}

export async function upsertVoiceprint(
  serverUrl: string,
  name: string,
  embedding: number[]
): Promise<VoiceprintItem> {
  const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/api/voiceprints`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, embedding }),
  });
  if (!resp.ok) {
    throw new Error(`保存声纹失败: ${await resp.text()}`);
  }
  const data = (await resp.json()) as { item: VoiceprintItem };
  return data.item;
}

export async function deleteVoiceprint(serverUrl: string, id: string): Promise<void> {
  await fetch(`${serverUrl.replace(/\/$/, "")}/api/voiceprints/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

export async function processNativeMeeting(params: {
  sessionId: string;
  title: string;
  mode: CaptureMode;
  expectedSpeakers: number | null;
  settings: AppSettings;
  onProgress?: (progress: ProcessingProgress) => void;
}): Promise<
  Omit<MeetingRecord, "id" | "createdAt" | "updatedAt" | "mode" | "language"> & {
    nativeSessionId: string;
    audioUrl: string;
  }
> {
  const { settings } = params;
  const body: Record<string, unknown> = {
    sessionId: params.sessionId,
    title: params.title,
    mode: params.mode,
    language: settings.language || "zh",
    expectedSpeakers: params.expectedSpeakers,
    myName: settings.myName || "我",
  };
  if (settings.llm.apiKey.trim()) {
    body.llmConfig = settings.llm;
  }
  if (settings.engineMode === "cloud" && settings.cloudAsr.apiKey.trim()) {
    body.asrConfig = { mode: "cloud", ...settings.cloudAsr };
  }

  const base = settings.localServerUrl.replace(/\/$/, "");
  const startResp = await fetch(`${base}/api/meetings/process-native/start`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (startResp.ok) {
    const { jobId } = (await startResp.json()) as { jobId: string };
    return pollJobUntilComplete<
      Omit<MeetingRecord, "id" | "createdAt" | "updatedAt" | "mode" | "language"> & {
        nativeSessionId: string;
        audioUrl: string;
      }
    >(base, jobId, params.onProgress);
  }
  if (startResp.status !== 404) {
    const errText = await startResp.text();
    throw new Error(`本地转写分析引擎返回错误 (${startResp.status}): ${errText}`);
  }

  const resp = await fetch(`${base}/api/meetings/process-native`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`本地转写分析引擎返回错误 (${resp.status}): ${errText}`);
  }
  return (await resp.json()) as Omit<
    MeetingRecord,
    "id" | "createdAt" | "updatedAt" | "mode" | "language"
  > & {
    nativeSessionId: string;
    audioUrl: string;
  };
}

export interface NativeRecordingSummary {
  sessionId: string;
  title: string;
  recordedAt: string;
  mode: CaptureMode;
  hasMic: boolean;
  hasRemote: boolean;
  durationSec: number;
  sizeMb: number;
}

export async function fetchNativeRecordings(serverUrl: string): Promise<NativeRecordingSummary[]> {
  try {
    const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/api/native-recordings`);
    if (!resp.ok) return [];
    const data = (await resp.json()) as { items?: NativeRecordingSummary[] };
    return data.items ?? [];
  } catch {
    return [];
  }
}

export async function transcribeLiveNativeSlice(params: {
  serverUrl: string;
  sessionId: string;
  source: "mic" | "remote";
  startSec: number;
  endSec: number;
  language?: string;
}): Promise<TranscriptSegment[]> {
  try {
    const resp = await fetch(`${params.serverUrl.replace(/\/$/, "")}/api/transcribe-live-native`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sessionId: params.sessionId,
        source: params.source,
        startSec: params.startSec,
        endSec: params.endSec,
        language: params.language || "zh",
      }),
    });
    if (!resp.ok) return [];
    const data = (await resp.json()) as { segments?: TranscriptSegment[] };
    return data.segments ?? [];
  } catch {
    return [];
  }
}
