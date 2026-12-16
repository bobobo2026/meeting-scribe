import { computeSpeakerStats, suppressBrowserEcho, mergeDualTrackSegments } from "./merger";
import {
  buildMultimodalAsrPrompt,
  buildTailContextHint,
  parseLlmAsrSegments,
  resolveChatCompletionsUrl,
  resolveRemoteAsrTarget,
} from "./cloudAsr";
import {
  buildCustomSummaryPayload,
  buildCustomSummaryUserPrompt,
  buildTranscriptText,
  CUSTOM_SUMMARY_SYSTEM_PROMPT,
  normalizeSummaryContent,
} from "./customSummary";
import { PROMPT_MAX_CHARS } from "./professions";
import type {
  AppSettings,
  CaptureMode,
  MeetingAnalysis,
  MeetingRecord,
  TranscriptSegment,
  VoiceprintItem,
} from "./types";
import { sliceAudioBlobTo16kWavChunks } from "./wav";

export class JobCancelledError extends Error {
  constructor(message = "已取消当前转写任务") {
    super(message);
    this.name = "JobCancelledError";
  }
}

export interface ProcessingProgress {
  jobId?: string;
  status: "running" | "paused" | "done" | "error" | "cancelled";
  stage:
    | "preparing"
    | "transcribing_mic"
    | "transcribing_remote"
    | "diarizing"
    | "analyzing"
    | "done"
    | "error"
    | "cancelled";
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
  engineDetail?: string;
  modelRepo: string;
  localModelCached: boolean;
  resolvedModelPath: string;
  voiceprintsCount: number;
  nativeSupport?: boolean;
  llmConfigured?: boolean;
  llmModel?: string;
  llmApiBase?: string;
  llmMaskedKey?: string;
  diarizerModel?: string;
  diarizerModelLabel?: string;
  diarizerModelCached?: boolean;
}

export const DEFAULT_CLOUD_HUB_URL = "https://spacebit.cn/meeting-scribe";

export interface CloudHubHealthResponse {
  status: string;
  service: string;
  latestVersion?: string;
  llmConfigured?: boolean;
  llmModel?: string;
  cloudAsrConfigured?: boolean;
  cloudAsrModel?: string;
}

export async function checkCloudHubHealth(
  cloudUrl = DEFAULT_CLOUD_HUB_URL
): Promise<CloudHubHealthResponse | null> {
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3000);
    const resp = await fetch(`${cloudUrl.replace(/\/$/, "")}/api/health`, {
      signal: controller.signal,
    });
    clearTimeout(timer);
    if (!resp.ok) return null;
    return (await resp.json()) as CloudHubHealthResponse;
  } catch {
    return null;
  }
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
    if (snap.status === "cancelled") {
      throw new JobCancelledError(snap.detail || "已取消当前转写任务");
    }
    if (snap.status === "error") {
      throw new Error(snap.error || snap.detail || "本地转写分析失败");
    }
    await new Promise((resolve) => setTimeout(resolve, 350));
  }
}

export async function pauseServerJob(serverUrl: string, jobId: string): Promise<ProcessingProgress | null> {
  try {
    const resp = await fetch(
      `${serverUrl.replace(/\/$/, "")}/api/jobs/${encodeURIComponent(jobId)}/pause`,
      { method: "POST" }
    );
    if (!resp.ok) return null;
    return (await resp.json()) as ProcessingProgress;
  } catch {
    return null;
  }
}

export async function resumeServerJob(serverUrl: string, jobId: string): Promise<ProcessingProgress | null> {
  try {
    const resp = await fetch(
      `${serverUrl.replace(/\/$/, "")}/api/jobs/${encodeURIComponent(jobId)}/resume`,
      { method: "POST" }
    );
    if (!resp.ok) return null;
    return (await resp.json()) as ProcessingProgress;
  } catch {
    return null;
  }
}

export async function cancelServerJob(serverUrl: string, jobId: string): Promise<ProcessingProgress | null> {
  try {
    const resp = await fetch(
      `${serverUrl.replace(/\/$/, "")}/api/jobs/${encodeURIComponent(jobId)}/cancel`,
      { method: "POST" }
    );
    if (!resp.ok) return null;
    return (await resp.json()) as ProcessingProgress;
  } catch {
    return null;
  }
}

function hasConfiguredLlm(settings: AppSettings): boolean {
  const base = settings.llm.apiBase.trim().toLowerCase();
  if (!base) return false;
  return Boolean(
    settings.llm.apiKey.trim() || base.includes("127.0.0.1") || base.includes("localhost")
  );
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
  if (hasConfiguredLlm(input.settings)) {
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

async function blobToBase64(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    binary += String.fromCharCode(...bytes.subarray(i, i + step));
  }
  return btoa(binary);
}

async function formatCloudAsrHttpError(
  resp: Response,
  protocol: "gemini_native" | "chat_audio" | "whisper_audio",
  model: string
): Promise<string> {
  const raw = await resp.text();
  let detail = raw.slice(0, 240);
  try {
    const parsed = JSON.parse(raw) as
      | { error?: { message?: string } | string; detail?: string }
      | Array<{ error?: { message?: string } }>;
    if (Array.isArray(parsed) && parsed[0]?.error?.message) {
      detail = parsed[0].error.message;
    } else if (!Array.isArray(parsed)) {
      if (typeof parsed?.error === "string") detail = parsed.error;
      else if (parsed?.error?.message) detail = parsed.error.message;
      else if (parsed?.detail) detail = parsed.detail;
    }
  } catch {
    // keep raw snippet
  }
  const label = protocol === "whisper_audio" ? "云端语音转写" : "Google AI Studio / 云端多模态转写";
  if (resp.status === 401 || resp.status === 403) {
    return `${label}失败 (HTTP ${resp.status})：请检查 API Key 及项目权限/赠金状态。${detail}`;
  }
  if (resp.status === 404) {
    return `${label}失败 (HTTP 404)：请检查接口地址与模型名「${model}」是否存在（例如 gemini-2.5-flash）。${detail}`;
  }
  if (resp.status === 429) {
    return `${label}失败 (HTTP 429)：请求频率或额度超限，请稍后重试。${detail}`;
  }
  return `${label}失败 (HTTP ${resp.status})：${detail}`;
}

async function callCloudAsrOnWav(
  wavBlob: Blob,
  offsetSec: number,
  chunkDurationSec: number,
  speaker: string,
  source: "mic" | "remote",
  settings: AppSettings,
  contextHint = ""
): Promise<TranscriptSegment[]> {
  const target = resolveRemoteAsrTarget(settings.cloudAsr.apiBase, settings.cloudAsr.model);
  const apiKey = settings.cloudAsr.apiKey.trim();
  const safeDur = Math.max(0.5, chunkDurationSec || 5);

  if (target.protocol === "chat_audio" || target.protocol === "gemini_native") {
    const b64 = await blobToBase64(wavBlob);
    const prompt = buildMultimodalAsrPrompt(settings.language || "zh", safeDur, contextHint);
    let rawContent: unknown = "";

    if (target.protocol === "chat_audio") {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (apiKey) headers.Authorization = `Bearer ${apiKey}`;
      const body: Record<string, unknown> = {
        model: target.model,
        temperature: 0,
        response_format: { type: "json_object" },
        messages: [
          {
            role: "user",
            content: [
              { type: "text", text: prompt },
              {
                type: "input_audio",
                input_audio: { data: b64, format: "wav" },
              },
            ],
          },
        ],
      };
      let resp = await fetch(target.url, { method: "POST", headers, body: JSON.stringify(body) });
      if (resp.status === 400 && "response_format" in body) {
        delete body.response_format;
        resp = await fetch(target.url, { method: "POST", headers, body: JSON.stringify(body) });
      }
      if (!resp.ok) {
        throw new Error(await formatCloudAsrHttpError(resp, target.protocol, target.model));
      }
      const data = (await resp.json()) as {
        choices?: Array<{ message?: { content?: unknown } }>;
      };
      rawContent = data.choices?.[0]?.message?.content ?? "";
    } else {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (apiKey && !target.url.toLowerCase().includes("key=")) {
        headers["x-goog-api-key"] = apiKey;
      }
      const generationConfig: Record<string, unknown> = {
        temperature: 0,
        responseMimeType: "application/json",
      };
      const body: Record<string, unknown> = {
        contents: [
          {
            role: "user",
            parts: [
              { text: prompt },
              { inline_data: { mime_type: "audio/wav", data: b64 } },
            ],
          },
        ],
        generationConfig,
      };
      let resp = await fetch(target.url, { method: "POST", headers, body: JSON.stringify(body) });
      if (resp.status === 400 && "responseMimeType" in generationConfig) {
        delete generationConfig.responseMimeType;
        resp = await fetch(target.url, { method: "POST", headers, body: JSON.stringify(body) });
      }
      if (!resp.ok) {
        throw new Error(await formatCloudAsrHttpError(resp, target.protocol, target.model));
      }
      const data = (await resp.json()) as {
        candidates?: Array<{ content?: { parts?: unknown } }>;
      };
      rawContent = data.candidates?.[0]?.content?.parts ?? "";
    }

    const parsed = parseLlmAsrSegments(rawContent, safeDur);
    return parsed
      .map((seg, idx) => ({
        id: `c-${source}-${idx}-${Math.random().toString(36).slice(2, 6)}`,
        start: Math.round((offsetSec + seg.start) * 100) / 100,
        end: Math.round((offsetSec + Math.max(seg.start + 0.2, seg.end)) * 100) / 100,
        speaker,
        source,
        text: seg.text,
      }))
      .filter((s) => s.text.length > 0);
  }

  const form = new FormData();
  form.append("file", wavBlob, `${source}.wav`);
  form.append("model", target.model);
  form.append("response_format", "verbose_json");
  if (settings.language && settings.language !== "auto") {
    form.append("language", settings.language);
  }

  const resp = await fetch(target.url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${apiKey}`,
    },
    body: form,
  });
  if (!resp.ok) {
    throw new Error(await formatCloudAsrHttpError(resp, target.protocol, target.model));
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
      end: Math.round((offsetSec + safeDur) * 100) / 100,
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
  const url = resolveChatCompletionsUrl(settings.llm.apiBase);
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
    const chunks = await sliceAudioBlobTo16kWavChunks(input.micBlob, 120);
    for (const c of chunks) {
      maxDuration = Math.max(maxDuration, c.offsetSec + c.durationSec);
      const segs = await callCloudAsrOnWav(
        c.wavBlob,
        c.offsetSec,
        c.durationSec,
        input.settings.myName || "我",
        "mic",
        input.settings,
        buildTailContextHint(micSegs)
      );
      micSegs.push(...segs);
    }
  }

  const targetRemote = input.remoteBlob || input.singleBlob;
  if (targetRemote && targetRemote.size > 0) {
    const chunks = await sliceAudioBlobTo16kWavChunks(targetRemote, 120);
    for (const c of chunks) {
      maxDuration = Math.max(maxDuration, c.offsetSec + c.durationSec);
      const segs = await callCloudAsrOnWav(
        c.wavBlob,
        c.offsetSec,
        c.durationSec,
        "腾讯会议参会人",
        "remote",
        input.settings,
        buildTailContextHint(remoteSegs)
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
          llmConfig: hasConfiguredLlm(settings) ? settings.llm : null,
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

  // Fallback to shared cloud DeepSeek analysis hub when local engine is offline or user has no API key
  if (!hasConfiguredLlm(settings)) {
    try {
      const cloudResp = await fetch(`${DEFAULT_CLOUD_HUB_URL}/api/analyze`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: meeting.title,
          duration: meeting.durationSec,
          segments: meeting.segments,
        }),
      });
      if (cloudResp.ok) {
        return (await cloudResp.json()) as {
          speakerStats: MeetingRecord["speakerStats"];
          analysis: MeetingAnalysis;
        };
      }
    } catch {
      // Fall through to browser-side analyzer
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

// ==================== Profession template summary ====================

export interface CustomSummaryResult {
  content: string;
  provider: string;
}

/** Thrown for problems the user can fix (e.g. template too long); never retried on another route. */
export class CustomSummaryInputError extends Error {}

async function fetchWithTimeout(url: string, init: RequestInit, timeoutMs: number): Promise<Response> {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, { ...init, signal: ctrl.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function readErrorDetail(resp: Response): Promise<string> {
  try {
    const data = (await resp.json()) as { detail?: unknown };
    if (typeof data?.detail === "string") return data.detail;
  } catch {
    // ignore
  }
  return `HTTP ${resp.status}`;
}

function parseCustomSummaryResponse(data: unknown, fallbackProvider: string): CustomSummaryResult | null {
  if (!data || typeof data !== "object") return null;
  const d = data as { content?: unknown; provider?: unknown };
  const content = typeof d.content === "string" ? normalizeSummaryContent(d.content) : "";
  if (!content) return null;
  return { content, provider: typeof d.provider === "string" && d.provider ? d.provider : fallbackProvider };
}

async function customSummaryViaUserLlm(
  meeting: MeetingRecord,
  template: { name: string; prompt: string },
  settings: AppSettings
): Promise<CustomSummaryResult> {
  const payload = buildCustomSummaryPayload(meeting);
  const url = resolveChatCompletionsUrl(settings.llm.apiBase);
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (settings.llm.apiKey.trim()) headers.Authorization = `Bearer ${settings.llm.apiKey.trim()}`;
  const resp = await fetchWithTimeout(
    url,
    {
      method: "POST",
      headers,
      body: JSON.stringify({
        model: settings.llm.model || "deepseek-chat",
        temperature: 0.4,
        messages: [
          { role: "system", content: CUSTOM_SUMMARY_SYSTEM_PROMPT },
          {
            role: "user",
            content: buildCustomSummaryUserPrompt({
              title: payload.title,
              recordedAt: payload.recordedAt,
              durationSec: payload.duration,
              templateName: template.name,
              templatePrompt: template.prompt,
              transcript: buildTranscriptText(meeting.segments),
            }),
          },
        ],
      }),
    },
    120000
  );
  if (!resp.ok) throw new Error(`大模型接口返回错误 (${resp.status})`);
  const data = (await resp.json()) as { choices?: Array<{ message?: { content?: string } }> };
  const parsed = parseCustomSummaryResponse(
    { content: data.choices?.[0]?.message?.content ?? "" },
    `llm:${settings.llm.model || "deepseek-chat"}`
  );
  if (!parsed) throw new Error("大模型没有返回内容");
  return parsed;
}

/**
 * Generates a profession-template summary. Route order (all backward compatible):
 *   1. Local engine `POST /api/custom-summary` (new engines; uses the user's / saved LLM, then cloud hub)
 *   2. User's own OpenAI-compatible LLM straight from the browser (older engines / no engine)
 *   3. Shared cloud hub `POST /api/custom-summary` (DeepSeek proxy; zero setup for old app builds)
 */
export async function generateCustomSummaryRemote(
  meeting: MeetingRecord,
  template: { name: string; prompt: string },
  settings: AppSettings
): Promise<CustomSummaryResult> {
  const prompt = template.prompt.trim();
  if (!prompt) throw new CustomSummaryInputError("模板内容为空，请先写下你想要的总结格式。");
  if (prompt.length > PROMPT_MAX_CHARS) {
    throw new CustomSummaryInputError(`模板不能超过 ${PROMPT_MAX_CHARS} 字，请精简后再试。`);
  }
  if (!meeting.segments.some((s) => String(s.text || "").trim())) {
    throw new CustomSummaryInputError("这场录音没有可用的逐字稿，无法生成总结。");
  }
  const body = JSON.stringify({
    ...buildCustomSummaryPayload(meeting),
    templateName: template.name,
    templatePrompt: prompt,
  });
  const reasons: string[] = [];

  // 1) Local engine
  const health = await checkLocalEngineHealth(settings.localServerUrl);
  if (health?.status === "ok") {
    try {
      const resp = await fetchWithTimeout(
        `${settings.localServerUrl.replace(/\/$/, "")}/api/custom-summary`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            ...JSON.parse(body),
            llmConfig: hasConfiguredLlm(settings) ? settings.llm : null,
          }),
        },
        150000
      );
      if (resp.ok) {
        const parsed = parseCustomSummaryResponse(await resp.json(), "local");
        if (parsed) return parsed;
        reasons.push("本机引擎返回空内容");
      } else if (resp.status === 400 || resp.status === 413 || resp.status === 422) {
        throw new CustomSummaryInputError(await readErrorDetail(resp));
      } else if (resp.status !== 404) {
        reasons.push(await readErrorDetail(resp));
      }
    } catch (err) {
      if (err instanceof CustomSummaryInputError) throw err;
      reasons.push(err instanceof Error ? err.message : String(err));
    }
  }

  // 2) User's own LLM key (browser direct)
  if (hasConfiguredLlm(settings)) {
    try {
      return await customSummaryViaUserLlm(meeting, { name: template.name, prompt }, settings);
    } catch (err) {
      reasons.push(err instanceof Error ? err.message : String(err));
    }
  }

  // 3) Shared cloud hub
  try {
    const resp = await fetchWithTimeout(
      `${DEFAULT_CLOUD_HUB_URL}/api/custom-summary`,
      { method: "POST", headers: { "Content-Type": "application/json" }, body },
      150000
    );
    if (resp.ok) {
      const parsed = parseCustomSummaryResponse(await resp.json(), "cloud");
      if (parsed) return parsed;
      reasons.push("云端返回空内容");
    } else if (resp.status === 400 || resp.status === 413 || resp.status === 422) {
      throw new CustomSummaryInputError(await readErrorDetail(resp));
    } else if (resp.status === 429) {
      throw new Error("生成太频繁了，请稍等 1 分钟再试。");
    } else {
      reasons.push(await readErrorDetail(resp));
    }
  } catch (err) {
    if (err instanceof CustomSummaryInputError) throw err;
    if (err instanceof Error && err.message.startsWith("生成太频繁")) throw err;
    reasons.push(err instanceof Error ? err.message : String(err));
  }

  const hint = reasons.find((r) => r && !/^HTTP \d+$/.test(r));
  throw new Error(
    `AI 服务暂时不可用${hint ? `（${hint.slice(0, 60)}）` : ""}，请稍后重试，或在「设置 → AI 纪要」配置自己的大模型 Key。`
  );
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

export interface VoiceprintSuggestion {
  id: string;
  name: string;
  samplesCount: number;
  updatedAt: string;
  similarity: number | null;
  model?: string;
  compatible?: boolean;
  isHighMatch?: boolean;
}

export async function suggestVoiceprints(
  serverUrl: string,
  embedding?: number[]
): Promise<VoiceprintSuggestion[]> {
  try {
    const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/api/voiceprints/suggest`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ embedding: embedding ?? [] }),
    });
    if (resp.ok) {
      const data = (await resp.json()) as { items?: VoiceprintSuggestion[] };
      return data.items ?? [];
    }
  } catch {
    // Fallback below
  }
  try {
    const all = await fetchVoiceprints(serverUrl);
    return all.map((vp) => ({
      id: vp.id,
      name: vp.name,
      samplesCount: vp.samplesCount,
      updatedAt: vp.updatedAt,
      similarity: null,
    }));
  } catch {
    return [];
  }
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
  if (hasConfiguredLlm(settings)) {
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
  hasResult?: boolean;
  segmentsCount?: number;
  speakersCount?: number;
  summaryPreview?: string;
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

export async function fetchNativeRecordingResult(
  serverUrl: string,
  sessionId: string
): Promise<MeetingRecord | null> {
  try {
    const resp = await fetch(
      `${serverUrl.replace(/\/$/, "")}/api/native-recordings/${encodeURIComponent(sessionId)}/result`
    );
    if (!resp.ok) return null;
    const raw = (await resp.json()) as Partial<MeetingRecord>;
    if (!raw || !Array.isArray(raw.segments)) return null;
    const nowIso = new Date().toISOString();
    return {
      id: raw.id || `mtg-${sessionId}`,
      title: raw.title || sessionId,
      createdAt: raw.createdAt || nowIso,
      updatedAt: raw.updatedAt || nowIso,
      durationSec: Number(raw.durationSec || 0),
      mode: (raw.mode as CaptureMode) || "dual",
      language: raw.language || "zh",
      echoFilteredCount: Number(raw.echoFilteredCount || 0),
      acousticEchoMutedSec: Number(raw.acousticEchoMutedSec || 0),
      segments: raw.segments,
      speakerStats: raw.speakerStats || [],
      speakerEmbeddings: raw.speakerEmbeddings || {},
      analysis: raw.analysis || {
        provider: "local-heuristic",
        summary: "",
        keyDecisions: [],
        actionItems: [],
        topics: [],
        keywords: [],
      },
      audioUrl: raw.audioUrl || `/api/native-recordings/${sessionId}/audio`,
      nativeSessionId: sessionId,
      ...(raw.customSummaries && typeof raw.customSummaries === "object"
        ? { customSummaries: raw.customSummaries }
        : {}),
    };
  } catch {
    return null;
  }
}

export async function saveNativeRecordingResult(
  serverUrl: string,
  sessionId: string,
  record: MeetingRecord
): Promise<boolean> {
  try {
    // Strip non-serializable Blobs before writing JSON to disk
    const { audioBlob: _a, micBlob: _m, remoteBlob: _r, ...serializable } = record;
    const resp = await fetch(
      `${serverUrl.replace(/\/$/, "")}/api/native-recordings/${encodeURIComponent(sessionId)}/result`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(serializable),
      }
    );
    return resp.ok;
  } catch {
    return false;
  }
}

export async function deleteNativeRecordingResult(
  serverUrl: string,
  sessionId: string
): Promise<boolean> {
  try {
    const resp = await fetch(
      `${serverUrl.replace(/\/$/, "")}/api/native-recordings/${encodeURIComponent(sessionId)}/result`,
      { method: "DELETE" }
    );
    return resp.ok;
  } catch {
    return false;
  }
}

export interface LiveNativeBatchResult {
  micCursorSec: number;
  remoteCursorSec: number;
  micSegments: TranscriptSegment[];
  remoteSegments: TranscriptSegment[];
  acousticEchoMutedSec: number;
  availableSec: number;
}

export async function transcribeLiveNativeBatch(params: {
  serverUrl: string;
  sessionId: string;
  mode: CaptureMode;
  micCursorSec: number;
  remoteCursorSec: number;
  language?: string;
  myName?: string;
  isFinal?: boolean;
  asrConfig?: { mode: "cloud"; apiBase: string; apiKey: string; model: string } | null;
  micContext?: string;
  remoteContext?: string;
}): Promise<LiveNativeBatchResult | null> {
  try {
    const resp = await fetch(`${params.serverUrl.replace(/\/$/, "")}/api/transcribe-live-native-batch`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sessionId: params.sessionId,
        mode: params.mode,
        micCursorSec: params.micCursorSec,
        remoteCursorSec: params.remoteCursorSec,
        language: params.language || "zh",
        myName: params.myName || "我",
        isFinal: Boolean(params.isFinal),
        ...(params.asrConfig ? { asrConfig: params.asrConfig } : {}),
        ...(params.micContext ? { micContext: params.micContext } : {}),
        ...(params.remoteContext ? { remoteContext: params.remoteContext } : {}),
      }),
    });
    if (!resp.ok) return null;
    return (await resp.json()) as LiveNativeBatchResult;
  } catch {
    return null;
  }
}

export async function finalizeLiveNativeMeeting(params: {
  sessionId: string;
  title: string;
  mode: CaptureMode;
  expectedSpeakers: number | null;
  settings: AppSettings;
  micCursorSec: number;
  remoteCursorSec: number;
  micSegments: TranscriptSegment[];
  remoteSegments: TranscriptSegment[];
  acousticEchoMutedSec: number;
  onProgress?: (progress: ProcessingProgress) => void;
}): Promise<
  Omit<MeetingRecord, "id" | "createdAt" | "updatedAt" | "mode" | "language"> & {
    nativeSessionId: string;
    audioUrl: string;
    fastFinalized?: boolean;
  }
> {
  const base = params.settings.localServerUrl.replace(/\/$/, "");
  const body = {
    sessionId: params.sessionId,
    title: params.title,
    mode: params.mode,
    language: params.settings.language,
    expectedSpeakers: params.expectedSpeakers,
    myName: params.settings.myName || "我",
    micCursorSec: params.micCursorSec,
    remoteCursorSec: params.remoteCursorSec,
    micSegments: params.micSegments,
    remoteSegments: params.remoteSegments,
    acousticEchoMutedSec: params.acousticEchoMutedSec,
    llmConfig: hasConfiguredLlm(params.settings) ? params.settings.llm : null,
    asrConfig:
      params.settings.engineMode === "cloud" && params.settings.cloudAsr.apiKey
        ? { ...params.settings.cloudAsr, mode: "cloud" }
        : null,
  };

  const startResp = await fetch(`${base}/api/meetings/finalize-live-native/start`, {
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
        fastFinalized?: boolean;
      }
    >(base, jobId, params.onProgress);
  }
  if (startResp.status === 404) {
    return processNativeMeeting({
      sessionId: params.sessionId,
      title: params.title,
      mode: params.mode,
      expectedSpeakers: params.expectedSpeakers,
      settings: params.settings,
      onProgress: params.onProgress,
    });
  }
  const errText = await startResp.text();
  throw new Error(`极速收尾处理失败 (${startResp.status}): ${errText}`);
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

export interface RediarizeNativeResult {
  segments: TranscriptSegment[];
  speakerStats: MeetingRecord["speakerStats"];
  speakerEmbeddings: Record<string, number[]>;
  diarizerModel?: string;
  diarizerModelLabel?: string;
}

export async function rediarizeNativeMeeting(params: {
  serverUrl: string;
  sessionId: string;
  mode: CaptureMode;
  expectedSpeakers: number | null;
  myName: string;
  segments: TranscriptSegment[];
}): Promise<RediarizeNativeResult> {
  const resp = await fetch(`${params.serverUrl.replace(/\/$/, "")}/api/meetings/rediarize-native`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      sessionId: params.sessionId,
      mode: params.mode,
      expectedSpeakers: params.expectedSpeakers,
      myName: params.myName || "我",
      segments: params.segments,
    }),
  });
  if (!resp.ok) {
    throw new Error(`重新声纹分人失败 (${resp.status}): ${await resp.text()}`);
  }
  return (await resp.json()) as RediarizeNativeResult;
}

export async function extractSpeakerEmbeddingFromNative(params: {
  serverUrl: string;
  sessionId: string;
  speaker: string;
  segments: TranscriptSegment[];
}): Promise<number[] | null> {
  try {
    const resp = await fetch(
      `${params.serverUrl.replace(/\/$/, "")}/api/native-recordings/${encodeURIComponent(params.sessionId)}/extract-speaker-embedding`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          speaker: params.speaker,
          segments: params.segments,
        }),
      }
    );
    if (!resp.ok) return null;
    const data = (await resp.json()) as { embedding?: number[] | null };
    return Array.isArray(data.embedding) && data.embedding.length > 0 ? data.embedding : null;
  } catch {
    return null;
  }
}

export interface LocalExportFileResult {
  saved: boolean;
  path?: string;
  filename?: string;
  folderName?: string;
  revealed?: boolean;
}

export async function localExportFile(
  serverUrl: string,
  params: {
    filename: string;
    textContent?: string;
    base64Content?: string;
    sessionId?: string;
    autoReveal?: boolean;
  }
): Promise<LocalExportFileResult> {
  const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/api/local/export-file`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
  });
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const errJson = (await resp.json()) as { detail?: string };
      if (errJson?.detail) detail = errJson.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  return (await resp.json()) as LocalExportFileResult;
}

export async function localRevealFile(serverUrl: string, filePath: string): Promise<boolean> {
  try {
    const resp = await fetch(`${serverUrl.replace(/\/$/, "")}/api/local/reveal-file`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: filePath }),
    });
    if (!resp.ok) return false;
    const data = (await resp.json()) as { revealed?: boolean };
    return Boolean(data.revealed);
  } catch {
    return false;
  }
}
