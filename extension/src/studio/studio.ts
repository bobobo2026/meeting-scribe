import { DualTrackRecorder, MissingSystemAudioError } from "../recorder/dualRecorder";
import {
  getNativePlatform,
  isNativeMacApp,
  nativeApplyStagedUpdate,
  nativeCheckForUpdates,
  nativeGetStatus,
  nativeInstallLocalEngine,
  nativeInstallUpdate,
  nativeListAudioInputs,
  nativePauseRecording,
  nativeResumeRecording,
  nativeRevealInFolder,
  nativeSaveFile,
  nativeSetAudioInput,
  nativeSetAutoRecord,
  nativeSetAutoUpdate,
  nativeSetProcessingProgress,
  nativeSetUpdateFeedUrl,
  nativeStartRecording,
  nativeStopRecording,
  onNativeEvent,
  type NativeAudioInputsResult,
  type NativeLocalEngineState,
  type NativePushEvent,
  type NativeUpdateState,
  type TencentMeetingState,
} from "../native/bridge";
import {
  cancelServerJob,
  checkCloudHubHealth,
  checkLocalEngineHealth,
  deleteNativeRecordingResult,
  deleteVoiceprint,
  extractSpeakerEmbeddingFromNative,
  fetchNativeRecordingResult,
  fetchNativeRecordings,
  fetchVoiceprints,
  finalizeLiveNativeMeeting,
  JobCancelledError,
  localExportFile,
  localRevealFile,
  pauseServerJob,
  processMeetingAudio,
  processNativeMeeting,
  reanalyzeMeetingRemote,
  rediarizeNativeMeeting,
  resumeServerJob,
  saveNativeRecordingResult,
  suggestVoiceprints,
  transcribeLiveChunk,
  transcribeLiveNativeBatch,
  upsertVoiceprint,
  type CloudHubHealthResponse,
  type HealthResponse,
  type ProcessingProgress,
} from "../shared/api";
import {
  deleteMeeting,
  deleteRecordingDraft,
  getLatestRecordingDraft,
  listMeetings,
  saveMeeting,
  saveRecordingDraft,
  type RecordingDraft,
} from "../shared/db";
import {
  blobToBase64,
  exportActionItemsForWechat,
  exportSummaryForWechat,
  exportToJson,
  exportToMarkdown,
  exportToSrt,
  exportToTxt,
  extractFilenameFromPath,
  extractFolderLabelFromPath,
  formatMmSs,
  getRevealButtonLabel,
  revealChromeDownload,
  sanitizeFilename,
  triggerChromeExtensionDownload,
  triggerDownload,
  type ExportPlatform,
} from "../shared/exporters";
import { computeSpeakerStats, renameSpeakerInSegments } from "../shared/merger";
import { initProfessionUi, type ProfessionUi } from "./professionUi";
import { loadDetectedParticipants, loadSettings, saveSettings } from "../shared/storage";
import {
  classifySafeErrorCode,
  telemetry,
  type TelemetryPlatform,
} from "../shared/telemetry";
import type {
  AppSettings,
  CaptureMode,
  MeetingRecord,
  TranscriptSegment,
} from "../shared/types";

let settings: AppSettings;
let recorder: DualTrackRecorder | null = null;
let currentMeeting: MeetingRecord | null = null;
let activeSpeakerFilter: string | null = null;
let searchQuery = "";
let liveLines: TranscriptSegment[] = [];
let currentDraftId: string | null = null;
let renameTargetSpeaker: string | null = null;
let renameTargetSegmentId: string | null = null;
let audioObjectUrl: string | null = null;
let isRecording = false;
let isPaused = false;
let nativeSessionId: string | null = null;
let nativeLiveTimer: number | null = null;
let nativeLatestElapsedSec = 0;
let liveAccumSessionId: string | null = null;
let liveMicCursorSec = 0;
let liveRemoteCursorSec = 0;
let liveMicSegments: TranscriptSegment[] = [];
let liveRemoteSegments: TranscriptSegment[] = [];
let liveAcousticEchoMutedSec = 0;
let liveBatchInFlight: Promise<void> | null = null;
let currentTmState: TencentMeetingState = "not_running";
let isProcessingNativeStop = false;
let lastServerHealth: HealthResponse | null = null;
let lastCloudHealth: CloudHubHealthResponse | null = null;
let latestUpdateState: NativeUpdateState | null = null;
let latestLocalEngineState: NativeLocalEngineState | null = null;
let localEngineWakeGraceTimer: number | null = null;
let localEngineWakeGraceExpired = false;
let updateBannerDismissedVersion: string | null = null;
let restartModalPromptedVersion: string | null = null;
let pendingRestartPromptState: NativeUpdateState | null = null;
let manualUpdateInFlight = false;
let lastBootstrapErrorKey: string | null = null;
let activeRecordTrigger: "manual" | "auto_tm" | "tray" | "menubar" | "quick_banner" = "manual";
let activeRecordPeakMic = 0;
let activeRecordPeakRemote = 0;
let activeMicName = "";
let activeMicIsVirtual = false;
let activeMicMuted = false;
let micAlertDismissedForSession = false;
let lastAudioInputs: NativeAudioInputsResult | null = null;
let lastPlaybackSeekSentAt = 0;
let selectedFeedbackTags = new Set<string>();
const submittedFeedbackMeetings = new Set<string>();
let activeJobId: string | null = null;
let activeJobPaused = false;
let auditionCleanup: (() => void) | null = null;
const processedNativeSessions = new Set<string>();
let professionUi: ProfessionUi | null = null;

function isUnidentifiedSpeaker(name: string): boolean {
  const s = name.trim();
  return /^(参会人\s*[A-Z0-9]+|腾讯会议参会人|未知发言人)$/.test(s);
}

function getUnidentifiedSpeakers(meeting: MeetingRecord | null): string[] {
  if (!meeting) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const seg of meeting.segments) {
    if (isUnidentifiedSpeaker(seg.speaker) && !seen.has(seg.speaker)) {
      seen.add(seg.speaker);
      out.push(seg.speaker);
    }
  }
  return out;
}

async function persistCurrentMeeting(meeting: MeetingRecord): Promise<void> {
  try {
    await saveMeeting(meeting);
  } catch {
    // Non-fatal if WebView IndexedDB quota fails
  }
  if (meeting.nativeSessionId) {
    await saveNativeRecordingResult(settings.localServerUrl, meeting.nativeSessionId, meeting);
  }
}

function stopRenameAudition(): void {
  if (auditionCleanup) {
    auditionCleanup();
    auditionCleanup = null;
  }
  const audio = $<HTMLAudioElement>("audioPlayer");
  if (audio && !audio.paused) {
    audio.pause();
  }
  document.querySelectorAll<HTMLButtonElement>(".audition-play-btn").forEach((btn) => {
    btn.classList.remove("playing");
    btn.textContent = "▶ 试听";
  });
}

const $ = <T extends HTMLElement>(id: string): T => document.getElementById(id) as T;

let statusHideTimer: number | null = null;

function setStatus(message: string, kind: "info" | "error" | "success" = "info"): void {
  const el = $("statusMessage");
  if (statusHideTimer !== null) {
    window.clearTimeout(statusHideTimer);
    statusHideTimer = null;
  }
  if (!message) {
    el.className = "status-banner hidden";
    el.textContent = "";
    return;
  }
  const clean = message.replace(/^[\s✅❌⚠️🔴🟢🆕⏹⚡💡🔍🎧📋💬✨⏳🧬]+/u, "").trim();
  el.className = `status-banner ${kind}`;
  el.textContent = clean || message;
  el.onclick = () => el.classList.add("hidden");
  const ttl = kind === "error" ? 9000 : kind === "success" ? 3600 : 4200;
  statusHideTimer = window.setTimeout(() => {
    el.classList.add("hidden");
    statusHideTimer = null;
  }, ttl);
}

let exportToastHideTimer: number | null = null;
let exportToastActionHandler: (() => void) | null = null;
let exportToastHovering = false;

function hideExportToast(): void {
  if (exportToastHideTimer !== null) {
    window.clearTimeout(exportToastHideTimer);
    exportToastHideTimer = null;
  }
  exportToastActionHandler = null;
  const el = document.getElementById("exportToast");
  if (el) el.classList.add("hidden");
}

function scheduleExportToastDismiss(ms: number): void {
  if (exportToastHideTimer !== null) {
    window.clearTimeout(exportToastHideTimer);
    exportToastHideTimer = null;
  }
  exportToastHideTimer = window.setTimeout(() => {
    if (!exportToastHovering) {
      hideExportToast();
    }
  }, ms);
}

function currentExportPlatform(): ExportPlatform {
  const p = getNativePlatform();
  if (p === "darwin" || p === "win32") return p;
  if (typeof chrome !== "undefined" && Boolean((chrome.runtime as { id?: string } | undefined)?.id)) {
    return "chrome";
  }
  return "web";
}

function showExportToast(opts: {
  kind: "success" | "info" | "error";
  title: string;
  detail: string;
  actionLabel?: string;
  onAction?: () => void;
  durationMs?: number;
}): void {
  // Prevent overlap with generic status banner
  setStatus("");
  const el = document.getElementById("exportToast");
  const iconEl = document.getElementById("exportToastIcon");
  const titleEl = document.getElementById("exportToastTitle");
  const detailEl = document.getElementById("exportToastDetail");
  const actionBtn = document.getElementById("btnExportToastAction") as HTMLButtonElement | null;
  if (!el || !iconEl || !titleEl || !detailEl || !actionBtn) {
    setStatus(`${opts.title} · ${opts.detail}`, opts.kind);
    return;
  }

  const icons: Record<"success" | "info" | "error", string> = {
    success:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
    info:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 16v-4"/><path d="M12 8h.01"/></svg>',
    error:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/></svg>',
  };

  iconEl.innerHTML = icons[opts.kind];
  titleEl.textContent = opts.title;
  titleEl.title = opts.title;
  detailEl.textContent = opts.detail;
  detailEl.title = opts.detail;

  exportToastActionHandler = opts.onAction || null;
  if (opts.actionLabel && opts.onAction) {
    actionBtn.textContent = opts.actionLabel;
    actionBtn.classList.remove("hidden");
  } else {
    actionBtn.classList.add("hidden");
  }

  el.className = `export-toast ${opts.kind}`;
  scheduleExportToastDismiss(opts.durationMs ?? (opts.kind === "error" ? 8500 : 7500));
}

async function revealExportedTarget(target: { path?: string; chromeDownloadId?: number }): Promise<void> {
  if (target.path) {
    let unsupportedByOldShell = false;
    if (isNativeMacApp()) {
      try {
        const res = await nativeRevealInFolder(target.path);
        if (res?.revealed) return;
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        if (msg.includes("未知的原生操作")) {
          unsupportedByOldShell = true;
        }
        // Older v0.4.8 native shell without revealInFolder — try local server fallback below
      }
    }
    const okLocal = await localRevealFile(settings.localServerUrl, target.path);
    if (okLocal) return;
    showExportToast({
      kind: unsupportedByOldShell ? "info" : "error",
      title: unsupportedByOldShell ? "升级桌面端即可一键定位文件夹" : "未能打开目标文件夹",
      detail: unsupportedByOldShell
        ? "文件已保存，点「设置 → 检查更新」升级至最新版即可一键在文件夹中打开"
        : "请检查文件是否已被移动或删除（默认位于「下载」文件夹）",
      durationMs: 6500,
    });
    return;
  }

  if (typeof target.chromeDownloadId === "number") {
    const ok = revealChromeDownload(target.chromeDownloadId);
    if (!ok) {
      showExportToast({
        kind: "info",
        title: "请在浏览器下载列表查看",
        detail: "文件已保存至浏览器默认「下载」文件夹",
        durationMs: 6000,
      });
    }
  }
}

const EMPTY_ICONS: Record<string, string> = {
  mic: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2.5" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v3.5"/></svg>',
  doc: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 13h6"/><path d="M9 17h4"/></svg>',
  spark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>',
};

function emptyStateHtml(icon: keyof typeof EMPTY_ICONS, title: string, desc = "", extraClass = ""): string {
  return `<div class="empty-state ${extraClass}"><div class="empty-icon">${EMPTY_ICONS[icon] || ""}</div><div class="empty-title">${title}</div>${
    desc ? `<div class="empty-desc">${desc}</div>` : ""
  }</div>`;
}

function skeletonHtml(rows = 6): string {
  return `<div class="skeleton">${Array.from({ length: rows }, (_, i) => {
    const w1 = 22 + ((i * 17) % 20);
    const w2 = 55 + ((i * 29) % 40);
    return `<div class="sk-row"><span class="sk-avatar"></span><div class="sk-lines"><span class="sk-line" style="width:${w1}%"></span><span class="sk-line" style="width:${w2}%"></span></div></div>`;
  }).join("")}</div>`;
}

function speakerInitial(name: string): string {
  const s = (name || "?").trim();
  const m = s.match(/参会人\s*([A-Z0-9]+)/);
  if (m) return m[1].slice(0, 1);
  const first = Array.from(s)[0] || "?";
  return first.toUpperCase();
}

function setHeroEyebrow(text: string): void {
  const el = document.getElementById("heroEyebrow");
  if (el) el.textContent = text;
}

function formatMeetingMeta(m: MeetingRecord): string {
  const parts: string[] = [];
  const d = new Date(m.createdAt);
  if (!Number.isNaN(d.getTime())) {
    parts.push(
      `${d.getMonth() + 1}月${d.getDate()}日 ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`
    );
  }
  if (m.durationSec > 0) parts.push(`时长 ${formatMmSs(m.durationSec)}`);
  const n = new Set(m.segments.map((s) => s.speaker)).size;
  if (n > 0) parts.push(`${n} 位发言人`);
  return parts.join("  ·  ");
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below for WKWebView / non-HTTPS contexts
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.style.top = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function defaultMeetingTitle(): string {
  const now = new Date();
  return `${now.getMonth() + 1}月${now.getDate()}日 ${String(now.getHours()).padStart(2, "0")}:${String(
    now.getMinutes()
  ).padStart(2, "0")} 会议`;
}

async function refreshEngineStatus(): Promise<void> {
  const pill = $("enginePill");
  const [health, cloudHealth] = await Promise.all([
    checkLocalEngineHealth(settings.localServerUrl),
    checkCloudHubHealth(),
  ]);
  lastServerHealth = health;
  lastCloudHealth = cloudHealth;
  if (health?.status === "ok") {
    const llmTag = health.llmConfigured
      ? ` · ${health.llmModel || "大模型"} 就绪`
      : cloudHealth?.llmConfigured
      ? ` · 云端 ${cloudHealth.llmModel || "DeepSeek"} 纪要就绪`
      : "";
    if (settings.engineMode === "cloud" && settings.cloudAsr.apiKey.trim()) {
      const modelTag = settings.cloudAsr.model.trim() || "云端模型";
      pill.textContent = `云端识别 (${modelTag})${llmTag} · 声纹 ${health.voiceprintsCount}`;
    } else {
      pill.textContent = health.localModelCached
        ? `本地 Whisper 就绪${llmTag} · 声纹 ${health.voiceprintsCount}`
        : `本地引擎在线（待下模型${llmTag}）`;
    }
    pill.className = "pill ok";
  } else if (isNativeMacApp()) {
    const cloudTag = cloudHealth?.llmConfigured ? " · 云端纪要就绪" : "";
    if (window.location.protocol === "https:") {
      pill.textContent = "请点右侧升级到 v0.4.1 修复本地连接";
      pill.className = "pill warn";
    } else if (latestLocalEngineState?.installing) {
      pill.textContent = `正在安装本机 Whisper (${latestLocalEngineState.percent}%)...`;
      pill.className = "pill warn";
    } else if (settings.cloudAsr.apiKey) {
      pill.textContent = `云端 ASR 模式${cloudTag}`;
      pill.className = "pill ok";
    } else {
      pill.textContent = `待启用本机免费 Whisper${cloudTag}`;
      pill.className = "pill warn";
    }
  } else {
    pill.textContent = settings.cloudAsr.apiKey
      ? "本地引擎未开 · 将用云端 ASR"
      : "本地引擎未开 (请运行 ./scripts/start-server.sh)";
    pill.className = "pill warn";
  }
}

async function refreshHistoryBadge(): Promise<void> {
  const cachedRaw = (() => {
    try {
      return localStorage.getItem("ms_history_count");
    } catch {
      return null;
    }
  })();

  const [all, nativeRecs] = await Promise.all([
    listMeetings(),
    fetchNativeRecordings(settings.localServerUrl),
  ]);

  // While the native local engine is still silently waking up on launch (~1-2s),
  // fetchNativeRecordings() transiently returns []. Avoid flashing a smaller
  // IndexedDB-only count (e.g. 9 -> 21) until the local backend is actually up.
  const waitingForNativeWake =
    isNativeMacApp() &&
    nativeRecs.length === 0 &&
    !latestLocalEngineState?.engineRunning &&
    !(lastServerHealth?.status === "ok" && lastServerHealth?.nativeSupport);
  if (waitingForNativeWake && cachedRaw !== null) {
    $("historyCount").textContent = cachedRaw;
    return;
  }

  const nativeIds = new Set(nativeRecs.map((r) => r.sessionId));
  let extraIdb = 0;
  for (const item of all) {
    if (!item.nativeSessionId || !nativeIds.has(item.nativeSessionId)) {
      extraIdb += 1;
    }
  }
  const total = nativeRecs.length + extraIdb;
  $("historyCount").textContent = String(total);
  try {
    localStorage.setItem("ms_history_count", String(total));
  } catch {
    // ignore storage errors
  }
}

let speakerColorMap = new Map<string, string>();

function rebuildSpeakerColors(segments: TranscriptSegment[], mode?: CaptureMode): void {
  const counts = new Map<string, number>();
  for (const s of segments) {
    if (s.source === "mic" && mode !== "mic_only") continue;
    counts.set(s.speaker, (counts.get(s.speaker) || 0) + 1);
  }
  const ordered = Array.from(counts.entries())
    .sort((a, b) => b[1] - a[1])
    .map(([name]) => name);
  speakerColorMap = new Map();
  ordered.forEach((name, idx) => speakerColorMap.set(name, `remote-${idx % 6}`));
}

function speakerBadgeClass(speaker: string, source: "mic" | "remote"): string {
  const mode = currentMeeting?.mode;
  if (source === "mic" && (mode !== "mic_only" || speaker === (settings.myName || "我"))) {
    return "mic";
  }
  const mapped = speakerColorMap.get(speaker);
  if (mapped) return mapped;
  let hash = 0;
  for (let i = 0; i < speaker.length; i += 1) {
    hash = (hash * 31 + speaker.charCodeAt(i)) >>> 0;
  }
  return `remote-${hash % 6}`;
}

function bindAudioPlayer(blob?: Blob, audioUrl?: string): void {
  const bar = $("audioPlayerBar");
  const audio = $<HTMLAudioElement>("audioPlayer");
  const dlBtn = $("btnDownloadAudio");
  if (audioObjectUrl) {
    URL.revokeObjectURL(audioObjectUrl);
    audioObjectUrl = null;
  }
  if (audioUrl) {
    const base = settings.localServerUrl.replace(/\/$/, "");
    audio.src = audioUrl.startsWith("http") ? audioUrl : `${base}${audioUrl}`;
    dlBtn.textContent = "导出原始录音 (.wav)";
    bar.classList.remove("hidden");
    return;
  }
  if (!blob || blob.size === 0) {
    bar.classList.add("hidden");
    audio.removeAttribute("src");
    return;
  }
  audioObjectUrl = URL.createObjectURL(blob);
  audio.src = audioObjectUrl;
  dlBtn.textContent = "导出原始录音 (.webm)";
  bar.classList.remove("hidden");
}

function renderSpeakerBar(): void {
  const bar = $("speakerFilterBar");
  const unidBar = $("unidentifiedSpeakersBar");
  bar.innerHTML = "";
  if (!currentMeeting || currentMeeting.segments.length === 0) {
    unidBar.classList.add("hidden");
    return;
  }

  const unidSpeakers = getUnidentifiedSpeakers(currentMeeting);
  rebuildSpeakerColors(currentMeeting.segments, currentMeeting.mode);
  if (unidSpeakers.length > 0) {
    $("unidentifiedSpeakersText").textContent =
      unidSpeakers.length === 1
        ? `「${unidSpeakers[0]}」还没有名字，听一下原声就能认出 TA`
        : `有 ${unidSpeakers.length} 位发言人还没有名字，听一下原声就能认出`;
    unidBar.classList.remove("hidden");
  } else {
    unidBar.classList.add("hidden");
  }

  const speakers = Array.from(new Set(currentMeeting.segments.map((s) => s.speaker)));
  const allChip = document.createElement("button");
  allChip.type = "button";
  allChip.className = `speaker-chip ${activeSpeakerFilter === null ? "active" : ""}`;
  allChip.innerHTML = `<span>全部</span><span class="chip-count">${currentMeeting.segments.length}</span>`;
  allChip.onclick = () => {
    activeSpeakerFilter = null;
    renderSpeakerBar();
    renderTranscript();
  };
  bar.appendChild(allChip);

  for (const spk of speakers) {
    const spkSegs = currentMeeting.segments.filter((s) => s.speaker === spk);
    const count = spkSegs.length;
    const dotCls = speakerBadgeClass(spk, spkSegs[0]?.source || "remote");
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = `speaker-chip ${activeSpeakerFilter === spk ? "active" : ""}`;
    chip.innerHTML = `<span class="chip-dot ${dotCls}"></span><span>${escapeHtml(spk)}</span><span class="chip-count">${count}</span><span class="rename-icon" title="修改名字 / 听声认人">✎</span>`;
    chip.onclick = (e) => {
      if ((e.target as HTMLElement).classList.contains("rename-icon")) {
        void openRenameModal(spk);
        return;
      }
      activeSpeakerFilter = activeSpeakerFilter === spk ? null : spk;
      renderSpeakerBar();
      renderTranscript();
    };
    bar.appendChild(chip);
  }
}

function renderTranscript(): void {
  const list = $("transcriptList");
  const badge = $("segmentCountBadge");
  const echoBadge = $("echoBadge");
  const rediarizeBtn = $("btnRediarize") as HTMLButtonElement;
  const canRediarize = Boolean(
    currentMeeting &&
      currentMeeting.nativeSessionId &&
      currentMeeting.segments.length > 0 &&
      !isRecording
  );
  rediarizeBtn.classList.toggle("hidden", !canRediarize);
  rediarizeBtn.disabled = !canRediarize;

  echoBadge.classList.add("hidden");
  if (!currentMeeting || currentMeeting.segments.length === 0) {
    badge.textContent = "0 段";
    list.innerHTML = emptyStateHtml("doc", "暂无逐字稿", "这场会议没有识别到发言内容");
    return;
  }

  badge.textContent = `${currentMeeting.segments.length} 段`;

  const q = searchQuery.trim().toLowerCase();
  const filtered = currentMeeting.segments.filter((seg) => {
    if (activeSpeakerFilter && seg.speaker !== activeSpeakerFilter) return false;
    if (q && !seg.text.toLowerCase().includes(q) && !seg.speaker.toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });

  if (filtered.length === 0) {
    list.innerHTML = emptyStateHtml("search", "没有匹配的内容", "换个关键词或发言人试试");
    return;
  }

  list.innerHTML = "";
  const audio = $<HTMLAudioElement>("audioPlayer");
  let prevSeg: TranscriptSegment | null = null;

  for (const seg of filtered) {
    const row = document.createElement("div");
    const grouped = Boolean(prevSeg && prevSeg.speaker === seg.speaker && seg.start - prevSeg.end < 25);
    row.className = grouped ? "seg-item grouped" : "seg-item";
    row.dataset.segId = seg.id;
    row.dataset.start = String(seg.start);
    row.dataset.end = String(seg.end);
    prevSeg = seg;

    const pillCls = speakerBadgeClass(seg.speaker, seg.source);
    const timeLabel = formatMmSs(seg.start);
    row.innerHTML = grouped
      ? `<div class="seg-side"><button type="button" class="time-btn side" title="从这里播放">${timeLabel}</button></div>
         <div class="seg-body"><div class="seg-text" contenteditable="true" spellcheck="false">${escapeHtml(seg.text)}</div></div>`
      : `<div class="seg-side"><span class="seg-avatar ${pillCls}" title="修改发言人">${escapeHtml(
          speakerInitial(seg.speaker)
        )}</span></div>
         <div class="seg-body">
           <div class="seg-head">
             <span class="speaker-pill ${pillCls}" title="点击修改发言人">${escapeHtml(seg.speaker)}</span>
             <button type="button" class="time-btn" title="从这里播放">${timeLabel}</button>
           </div>
           <div class="seg-text" contenteditable="true" spellcheck="false">${escapeHtml(seg.text)}</div>
         </div>`;

    row.querySelector(".speaker-pill")?.addEventListener("click", () => {
      void openRenameModal(seg.speaker, seg.id);
    });
    row.querySelector(".seg-avatar")?.addEventListener("click", () => {
      void openRenameModal(seg.speaker, seg.id);
    });

    row.querySelector(".time-btn")?.addEventListener("click", () => {
      if (audio.src) {
        audio.currentTime = Math.max(0, seg.start);
        audio.play().catch(() => {});
        const nowMs = Date.now();
        if (currentMeeting && nowMs - lastPlaybackSeekSentAt > 30_000) {
          lastPlaybackSeekSentAt = nowMs;
          telemetry.track("playback_seek", { mode: currentMeeting.mode });
        }
      }
    });

    const textEl = row.querySelector(".seg-text") as HTMLElement;
    textEl.addEventListener("blur", async () => {
      const updated = textEl.innerText.trim();
      if (currentMeeting && updated !== seg.text) {
        seg.text = updated;
        currentMeeting.speakerStats = computeSpeakerStats(currentMeeting.segments);
        currentMeeting.updatedAt = new Date().toISOString();
        await persistCurrentMeeting(currentMeeting);
      }
    });

    list.appendChild(row);
  }
}

function renderAnalysis(): void {
  const container = $("analysisContent");
  const providerBadge = $("analysisProviderBadge");
  const hasMeeting = Boolean(currentMeeting && currentMeeting.segments.length > 0);

  ($("btnReanalyze") as HTMLButtonElement).disabled = !hasMeeting;
  ($("btnDlMd") as HTMLButtonElement).disabled = !hasMeeting;
  ($("btnDlTxt") as HTMLButtonElement).disabled = !hasMeeting;
  ($("btnDlSrt") as HTMLButtonElement).disabled = !hasMeeting;
  ($("btnDlJson") as HTMLButtonElement).disabled = !currentMeeting;
  ($("btnCopyWechat") as HTMLButtonElement).disabled = !hasMeeting;
  ($("btnCopyMd") as HTMLButtonElement).disabled = !hasMeeting;

  if (!currentMeeting) {
    providerBadge.textContent = "等待生成";
    return;
  }

  const meeting = currentMeeting;
  const { analysis, speakerStats } = meeting;
  if (analysis.provider.startsWith("llm:")) {
    providerBadge.textContent = "AI 生成";
    providerBadge.className = "badge ai";
    providerBadge.style.cursor = "default";
    providerBadge.title = analysis.provider.slice(4);
    providerBadge.onclick = null;
  } else {
    providerBadge.textContent = "接入 AI 更精准 →";
    providerBadge.className = "badge link";
    providerBadge.style.cursor = "pointer";
    providerBadge.title = "当前为离线分析，点击配置 DeepSeek 等大模型生成更高质量的纪要";
    providerBadge.onclick = () => openSettingsModal("ai");
  }

  const sourceOf = (name: string): "mic" | "remote" =>
    meeting.segments.find((s) => s.speaker === name)?.source || "remote";
  const avatarHtml = (name: string, size: "sm" | "xs") =>
    `<span class="avatar ${size} ${speakerBadgeClass(name, sourceOf(name))}">${escapeHtml(speakerInitial(name))}</span>`;
  const isSoon = (d: string) => /今天|今晚|今日|明天|明早|尽快|马上|立即|asap/i.test(d);
  const sparkSvg =
    '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2.5l2.2 5.6 5.8 2.1-5.8 2.2L12 18l-2.2-5.6L4 10.2l5.8-2.1z"/></svg>';

  const cards: string[] = [];

  cards.push(`
    <article class="a-card a-summary">
      <div class="a-card-head"><span class="a-icon">${sparkSvg}</span><h3>摘要</h3></div>
      <p class="summary-text">${escapeHtml(analysis.summary || "暂无摘要")}</p>
      ${
        analysis.keywords.length
          ? `<div class="tag-row">${analysis.keywords
              .slice(0, 10)
              .map((k) => `<span class="tag"># ${escapeHtml(k)}</span>`)
              .join("")}</div>`
          : ""
      }
    </article>`);

  const todoHtml = analysis.actionItems.length
    ? `<ul class="todo-list">${analysis.actionItems
        .map((a) => {
          const owner = (a.owner || "待认领").trim();
          const deadline = (a.deadline || "待定").trim();
          return `<li class="todo">
            <span class="todo-check" role="checkbox" title="标记完成"></span>
            <div class="todo-main">
              <div class="todo-task">${escapeHtml(a.task)}</div>
              <div class="todo-meta">
                <span class="owner-chip">${avatarHtml(owner, "xs")}${escapeHtml(owner)}</span>
                <span class="due ${isSoon(deadline) ? "soon" : ""}">${escapeHtml(deadline)}</span>
              </div>
            </div>
          </li>`;
        })
        .join("")}</ul>`
    : `<p class="a-empty">没有识别到明确的待办事项</p>`;

  cards.push(`
    <article class="a-card">
      <div class="a-card-head">
        <h3>待办事项</h3>
        <span class="a-count">${analysis.actionItems.length}</span>
        <span class="spacer"></span>
        ${
          analysis.actionItems.length
            ? `<button id="btnCopyActionsWechat" class="copy-mini-btn" type="button" title="复制为微信纯文本，直接粘贴发送">复制发微信</button>`
            : ""
        }
      </div>
      ${todoHtml}
    </article>`);

  if (analysis.keyDecisions.length) {
    cards.push(`
      <article class="a-card">
        <div class="a-card-head"><h3>关键决议</h3><span class="a-count">${analysis.keyDecisions.length}</span></div>
        <ol class="decision-list">${analysis.keyDecisions
          .map((d, i) => `<li><span class="num">${i + 1}</span><span>${escapeHtml(d)}</span></li>`)
          .join("")}</ol>
      </article>`);
  }

  if (speakerStats.length) {
    cards.push(`
      <article class="a-card">
        <div class="a-card-head"><h3>发言分布</h3></div>
        <div class="stats-list">${speakerStats
          .map((st) => {
            const cls = speakerBadgeClass(st.speaker, st.source);
            return `<div class="stat-row">
              <span class="avatar sm ${cls}">${escapeHtml(speakerInitial(st.speaker))}</span>
              <div class="stat-main">
                <div class="stat-top"><span class="stat-name">${escapeHtml(st.speaker)}</span><span class="stat-meta">${formatMmSs(
                  st.durationSec
                )} · ${st.sharePercent}%</span></div>
                <div class="stat-bar-track"><div class="stat-bar-fill ${cls}" style="width:${Math.min(100, Math.max(2, st.sharePercent))}%"></div></div>
              </div>
            </div>`;
          })
          .join("")}</div>
      </article>`);
  }

  if (analysis.topics.length) {
    cards.push(`
      <article class="a-card">
        <div class="a-card-head"><h3>议题脉络</h3></div>
        <div class="timeline">${analysis.topics
          .map(
            (t) => `<div class="topic-item">
              <span class="topic-dot"></span>
              <div>
                <div class="topic-title">${escapeHtml(t.title)}<span class="topic-time">${escapeHtml(t.timeRange)}</span></div>
                ${
                  t.points.length
                    ? `<ul class="topic-points">${t.points.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}</ul>`
                    : ""
                }
              </div>
            </div>`
          )
          .join("")}</div>
      </article>`);
  }

  container.innerHTML = cards.join("");

  container.querySelectorAll<HTMLElement>(".todo-check").forEach((el) => {
    el.addEventListener("click", () => el.closest(".todo")?.classList.toggle("done"));
  });

  const copyActionsBtn = document.getElementById("btnCopyActionsWechat") as HTMLButtonElement | null;
  if (copyActionsBtn && currentMeeting) {
    copyActionsBtn.addEventListener("click", async () => {
      if (!currentMeeting) return;
      const text = exportActionItemsForWechat(currentMeeting);
      if (!text) return;
      const ok = await copyTextToClipboard(text);
      if (ok) {
        telemetry.track("export_clicked", { format: "wechat_actions" });
        const orig = "复制发微信";
        copyActionsBtn.textContent = "已复制 ✓";
        copyActionsBtn.classList.add("copied");
        setStatus(`已复制 ${currentMeeting.analysis.actionItems.length} 条待办，去微信粘贴即可`, "success");
        window.setTimeout(() => {
          copyActionsBtn.textContent = orig;
          copyActionsBtn.classList.remove("copied");
        }, 2000);
      } else {
        setStatus("复制失败，请手动选中复制。", "error");
      }
    });
  }
  renderFeedbackBar();
}

function resolveTelemetryEngine(): string {
  if (currentMeeting?.telemetryMeta?.engine) return currentMeeting.telemetryMeta.engine;
  if (settings?.engineMode === "cloud" && settings?.cloudAsr?.apiKey) return "cloud";
  if (lastServerHealth?.engineDetail) return lastServerHealth.engineDetail;
  if (lastServerHealth?.engine) return lastServerHealth.engine;
  return "unknown";
}

function renderFeedbackBar(): void {
  const bar = $("meetingFeedbackBar");
  const voteBtns = $("feedbackVoteBtns");
  const doneText = $("feedbackDoneText");
  const detailBox = $("feedbackDetailBox");
  const promptText = $("feedbackPromptText");
  if (!currentMeeting || currentMeeting.segments.length === 0) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  const key = currentMeeting.nativeSessionId || currentMeeting.id;
  const alreadySent =
    submittedFeedbackMeetings.has(key) ||
    (() => {
      try {
        return sessionStorage.getItem(`ms_fb_${key}`) === "1";
      } catch {
        return false;
      }
    })();

  if (alreadySent) {
    voteBtns.classList.add("hidden");
    detailBox.classList.add("hidden");
    promptText.textContent = "本次效果反馈";
    doneText.textContent = "✓ 已收到反馈，感谢帮助我们持续优化";
    doneText.classList.remove("hidden");
    return;
  }

  promptText.textContent = "本次转写与纪要效果如何？";
  voteBtns.classList.remove("hidden");
  doneText.classList.add("hidden");
  detailBox.classList.add("hidden");
  $("btnFeedbackUp").classList.remove("active");
  $("btnFeedbackDown").classList.remove("active");
  selectedFeedbackTags.clear();
  $("feedbackTagsRow")
    .querySelectorAll(".fb-tag")
    .forEach((el) => el.classList.remove("selected"));
  ($("feedbackNoteInput") as HTMLInputElement).value = "";
}

function setupFeedbackBarControls(): void {
  const markSubmitted = (msg: string) => {
    if (!currentMeeting) return;
    const key = currentMeeting.nativeSessionId || currentMeeting.id;
    submittedFeedbackMeetings.add(key);
    try {
      sessionStorage.setItem(`ms_fb_${key}`, "1");
    } catch {
      // ignore
    }
    $("feedbackVoteBtns").classList.add("hidden");
    $("feedbackDetailBox").classList.add("hidden");
    $("feedbackPromptText").textContent = "本次效果反馈";
    $("feedbackDoneText").textContent = msg;
    $("feedbackDoneText").classList.remove("hidden");
  };

  $("btnFeedbackUp").addEventListener("click", () => {
    if (!currentMeeting) return;
    telemetry.track(
      "feedback_submitted",
      {
        rating: "up",
        engine: resolveTelemetryEngine(),
        mode: currentMeeting.mode,
        audio_sec: Math.round(currentMeeting.durationSec || 0),
        speakers_count: currentMeeting.speakerStats.length,
        diarizer: currentMeeting.diarizerModel || lastServerHealth?.diarizerModel || "unknown",
      },
      true
    );
    markSubmitted("✓ 感谢点赞，已记录本次好评");
  });

  $("btnFeedbackDown").addEventListener("click", () => {
    $("btnFeedbackDown").classList.add("active");
    $("btnFeedbackUp").classList.remove("active");
    $("feedbackDetailBox").classList.remove("hidden");
  });

  $("feedbackTagsRow")
    .querySelectorAll<HTMLButtonElement>(".fb-tag")
    .forEach((btn) => {
      btn.addEventListener("click", () => {
        const tag = btn.dataset.tag || "";
        if (!tag) return;
        if (selectedFeedbackTags.has(tag)) {
          selectedFeedbackTags.delete(tag);
          btn.classList.remove("selected");
        } else {
          selectedFeedbackTags.add(tag);
          btn.classList.add("selected");
        }
      });
    });

  $("btnFeedbackSubmit").addEventListener("click", () => {
    if (!currentMeeting) return;
    const note = ($("feedbackNoteInput") as HTMLInputElement).value.trim();
    const tags = Array.from(selectedFeedbackTags);
    if (tags.length === 0 && !note) {
      tags.push("other");
    }
    telemetry.track(
      "feedback_submitted",
      {
        rating: "down",
        tags,
        note,
        engine: resolveTelemetryEngine(),
        mode: currentMeeting.mode,
        audio_sec: Math.round(currentMeeting.durationSec || 0),
        speakers_count: currentMeeting.speakerStats.length,
        diarizer: currentMeeting.diarizerModel || lastServerHealth?.diarizerModel || "unknown",
      },
      true
    );
    markSubmitted("✓ 感谢反馈，我们会针对性优化体验");
  });
}

function clearWorkspaceView(state: "idle" | "recording" | "processing" = "idle"): void {
  document.body.dataset.view = state;
  setHeroEyebrow(state === "recording" ? "正在录音" : state === "processing" ? "正在生成纪要" : "新会议");
  currentMeeting = null;
  activeSpeakerFilter = null;
  searchQuery = "";
  ($("searchTranscript") as HTMLInputElement).value = "";

  stopRenameAudition();
  const audio = $<HTMLAudioElement>("audioPlayer");
  audio.pause();
  bindAudioPlayer(undefined, undefined);

  $("speakerFilterBar").innerHTML = "";
  $("unidentifiedSpeakersBar").classList.add("hidden");
  $("btnRediarize").classList.add("hidden");
  $("segmentCountBadge").textContent = "0 段";
  $("echoBadge").classList.add("hidden");
  $("echoBadge").textContent = "";

  const providerBadge = $("analysisProviderBadge");
  providerBadge.className = "badge subtle";
  providerBadge.style.cursor = "default";
  providerBadge.onclick = null;
  providerBadge.textContent =
    state === "recording" ? "录音中" : state === "processing" ? "生成中" : "等待生成";

  ($("btnReanalyze") as HTMLButtonElement).disabled = true;
  ($("btnDlMd") as HTMLButtonElement).disabled = true;
  ($("btnDlTxt") as HTMLButtonElement).disabled = true;
  ($("btnDlSrt") as HTMLButtonElement).disabled = true;
  ($("btnDlJson") as HTMLButtonElement).disabled = true;
  ($("btnCopyWechat") as HTMLButtonElement).disabled = true;
  ($("btnCopyMd") as HTMLButtonElement).disabled = true;
  $("meetingFeedbackBar").classList.add("hidden");

  if (state === "recording") {
    $("transcriptList").innerHTML = emptyStateHtml(
      "mic",
      "正在聆听…",
      settings?.liveTranscribeEnabled
        ? "说话停顿时，文字会实时出现在这里"
        : "结束录音后自动生成逐字稿与纪要",
      "listening"
    );
    $("analysisContent").innerHTML = emptyStateHtml("spark", "散会即出纪要", "结束录音后自动生成摘要、决议与待办");
  } else if (state === "processing") {
    $("transcriptList").innerHTML = skeletonHtml(7);
    $("analysisContent").innerHTML = skeletonHtml(4);
  } else {
    $("transcriptList").innerHTML = emptyStateHtml("doc", "还没有逐字稿", "开始录音或导入音频后，这里会显示带发言人的逐字稿");
    $("analysisContent").innerHTML = emptyStateHtml("spark", "还没有纪要");
  }
  professionUi?.refresh();
}

function renderMeetingView(meeting: MeetingRecord): void {
  document.body.dataset.view = "meeting";
  setHeroEyebrow(formatMeetingMeta(meeting));
  rebuildSpeakerColors(meeting.segments, meeting.mode);
  currentMeeting = meeting;
  activeSpeakerFilter = null;
  ($("meetingTitle") as HTMLInputElement).value = meeting.title;
  bindAudioPlayer(meeting.audioBlob || meeting.remoteBlob || meeting.micBlob, meeting.audioUrl);
  renderSpeakerBar();
  renderTranscript();
  renderAnalysis();
  professionUi?.refresh();
}

function updateTencentMeetingUi(state: TencentMeetingState, autoRecord: boolean): void {
  currentTmState = state;
  const pill = $("tencentMeetingPill");
  pill.classList.remove("hidden");
  if (state === "in_meeting") {
    pill.textContent = "腾讯会议通话中";
    pill.className = "pill ok";
  } else if (state === "standby") {
    pill.textContent = "腾讯会议已打开";
    pill.className = "pill info";
  } else {
    pill.textContent = "腾讯会议未运行";
    pill.className = "pill subtle";
  }
  ($("autoRecordChk") as HTMLInputElement).checked = autoRecord;
  $("tmCallBanner").classList.toggle("hidden", !(state === "in_meeting" && !isRecording));
}

function resetLiveAccumState(sessionId: string | null): void {
  liveAccumSessionId = sessionId;
  liveMicCursorSec = 0;
  liveRemoteCursorSec = 0;
  liveMicSegments = [];
  liveRemoteSegments = [];
  liveAcousticEchoMutedSec = 0;
}

function renderLiveFormalTranscript(): void {
  const combined = [...liveMicSegments, ...liveRemoteSegments].sort(
    (a, b) => a.start - b.start || a.end - b.end
  );
  rebuildSpeakerColors(combined);
  const badge = $("segmentCountBadge");
  const echoBadge = $("echoBadge");
  const rediarizeBtn = $("btnRediarize") as HTMLButtonElement;
  const canRediarize = Boolean(
    currentMeeting &&
      currentMeeting.nativeSessionId &&
      currentMeeting.segments.length > 0 &&
      !isRecording
  );
  rediarizeBtn.classList.toggle("hidden", !canRediarize);
  rediarizeBtn.disabled = !canRediarize;
  const list = $("transcriptList");

  badge.textContent = `${combined.length} 段`;
  const syncedTo = Math.max(liveMicCursorSec, liveRemoteCursorSec);
  echoBadge.textContent = syncedTo > 0 ? `实时转写 · ${formatMmSs(syncedTo)}` : "实时转写中";
  echoBadge.classList.remove("hidden");

  if (combined.length === 0) {
    return;
  }

  const wasNearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 90;
  list.innerHTML = "";
  let prevSeg: TranscriptSegment | null = null;
  for (const seg of combined) {
    const row = document.createElement("div");
    const grouped = Boolean(prevSeg && prevSeg.speaker === seg.speaker && seg.start - prevSeg.end < 25);
    row.className = grouped ? "seg-item grouped" : "seg-item";
    prevSeg = seg;
    const pillCls = speakerBadgeClass(seg.speaker, seg.source);
    row.innerHTML = grouped
      ? `<div class="seg-side"><span class="time-btn side">${formatMmSs(seg.start)}</span></div>
         <div class="seg-body"><div class="seg-text">${escapeHtml(seg.text)}</div></div>`
      : `<div class="seg-side"><span class="seg-avatar ${pillCls}">${escapeHtml(speakerInitial(seg.speaker))}</span></div>
         <div class="seg-body">
           <div class="seg-head">
             <span class="speaker-pill ${pillCls}">${escapeHtml(seg.speaker)}</span>
             <span class="seg-time">${formatMmSs(seg.start)}</span>
           </div>
           <div class="seg-text">${escapeHtml(seg.text)}</div>
         </div>`;
    list.appendChild(row);
  }
  if (wasNearBottom) {
    list.scrollTop = list.scrollHeight;
  }
}

function stopNativeLivePolling(): void {
  if (nativeLiveTimer !== null) {
    clearInterval(nativeLiveTimer);
    nativeLiveTimer = null;
  }
}

function startNativeLivePolling(sessionId: string): void {
  stopNativeLivePolling();
  if (liveAccumSessionId !== sessionId) {
    resetLiveAccumState(sessionId);
  }
  if (!settings.liveTranscribeEnabled) return;

  renderLiveFormalTranscript();

  const runLiveBatchTick = async () => {
    if (!settings.liveTranscribeEnabled || isPaused || nativeSessionId !== sessionId) return;
    if (liveBatchInFlight) return;
    const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;
    const minCursor =
      mode === "dual"
        ? Math.min(liveMicCursorSec, liveRemoteCursorSec)
        : mode === "mic_only"
        ? liveMicCursorSec
        : liveRemoteCursorSec;
    if (nativeLatestElapsedSec - minCursor < 10) return;

    const job = (async () => {
      const activeAsrConfig =
        settings.engineMode === "cloud" && settings.cloudAsr.apiKey.trim()
          ? { mode: "cloud" as const, ...settings.cloudAsr }
          : null;
      const tailCtx = (segs: TranscriptSegment[]): string =>
        segs
          .slice(-5)
          .map((s) => s.text.trim())
          .filter(Boolean)
          .join(" ")
          .slice(-200);
      const res = await transcribeLiveNativeBatch({
        serverUrl: settings.localServerUrl,
        sessionId,
        mode,
        micCursorSec: liveMicCursorSec,
        remoteCursorSec: liveRemoteCursorSec,
        language: settings.language,
        myName: settings.myName || "我",
        isFinal: false,
        asrConfig: activeAsrConfig,
        micContext: activeAsrConfig ? tailCtx(liveMicSegments) : undefined,
        remoteContext: activeAsrConfig ? tailCtx(liveRemoteSegments) : undefined,
      });
      if (!res || liveAccumSessionId !== sessionId) return;
      liveMicCursorSec = Math.max(liveMicCursorSec, res.micCursorSec);
      liveRemoteCursorSec = Math.max(liveRemoteCursorSec, res.remoteCursorSec);
      liveAcousticEchoMutedSec += res.acousticEchoMutedSec || 0;
      if (res.micSegments.length > 0) {
        liveMicSegments.push(...res.micSegments);
      }
      if (res.remoteSegments.length > 0) {
        liveRemoteSegments.push(...res.remoteSegments);
      }
      if (nativeSessionId === sessionId) {
        renderLiveFormalTranscript();
      }
    })();

    liveBatchInFlight = job;
    try {
      await job;
    } finally {
      if (liveBatchInFlight === job) {
        liveBatchInFlight = null;
      }
    }
  };

  nativeLiveTimer = window.setInterval(() => {
    void runLiveBatchTick();
  }, 6000);
}

function showProcessingProgress(progress: ProcessingProgress): void {
  setStatus("");
  const panel = $("progressPanel");
  panel.classList.remove("hidden");

  if (progress.jobId) {
    activeJobId = progress.jobId;
  }
  const isPausedState = progress.status === "paused";
  activeJobPaused = isPausedState;
  panel.classList.toggle("paused", isPausedState);

  const canControl = Boolean(activeJobId && (progress.status === "running" || progress.status === "paused"));
  const pauseBtn = $("btnJobPause") as HTMLButtonElement;
  const cancelBtn = $("btnJobCancel") as HTMLButtonElement;
  pauseBtn.classList.toggle("hidden", !canControl);
  cancelBtn.classList.toggle("hidden", !canControl);
  pauseBtn.textContent = isPausedState ? "继续" : "暂停";

  const pct = Math.max(0, Math.min(100, Math.round(progress.percent || 0)));
  $("progressStageLabel").textContent = progress.stageLabel || (isPausedState ? "⏸ 转写已暂停" : "正在转写分析...");
  $("progressElapsed").textContent = `已耗时 ${formatMmSs(progress.elapsedSec || 0)}`;
  $("progressPercent").textContent = `${pct}%`;
  $("progressBarFill").style.width = `${pct}%`;
  $("progressDetail").textContent = progress.detail || "正在处理音频...";

  const latestEl = $("progressLatestText");
  if (progress.latestText && progress.latestText.trim()) {
    latestEl.textContent = `最新识别：「${progress.latestText.trim()}」`;
    latestEl.classList.remove("hidden");
  } else {
    latestEl.classList.add("hidden");
  }

  const stageOrder: Record<string, number> = {
    preparing: 0,
    transcribing_mic: 1,
    transcribing_remote: 1,
    diarizing: 2,
    analyzing: 3,
    done: 4,
  };
  const stepKeys = ["preparing", "transcribing", "diarizing", "analyzing"];
  const curIdx = stageOrder[progress.stage] ?? 0;
  document.querySelectorAll<HTMLElement>("#progressSteps .p-step").forEach((el) => {
    const key = el.dataset.step || "";
    const idx = stepKeys.indexOf(key);
    el.classList.remove("active", "done");
    if (idx >= 0) {
      if (idx < curIdx) el.classList.add("done");
      else if (idx === curIdx && curIdx < 4) el.classList.add("active");
    }
  });

  if (isNativeMacApp()) {
    void nativeSetProcessingProgress({
      active: progress.status === "running" || progress.status === "paused",
      percent: pct,
      label: isPausedState ? "已暂停" : progress.stageLabel || "转写中",
    });
  }
}

function hideProcessingProgress(): void {
  activeJobId = null;
  activeJobPaused = false;
  $("progressPanel").classList.add("hidden");
  $("progressPanel").classList.remove("paused");
  $("progressLatestText").classList.add("hidden");
  $("btnJobPause").classList.add("hidden");
  $("btnJobCancel").classList.add("hidden");
  if (isNativeMacApp()) {
    void nativeSetProcessingProgress({ active: false, percent: 0, label: "" });
  }
  maybeShowPendingRestartPrompt();
}

async function waitForLocalEngineReady(timeoutMs = 600000): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const h = await checkLocalEngineHealth(settings.localServerUrl);
    if (h?.status === "ok" && h.nativeSupport) return true;
    if (latestLocalEngineState?.error && !latestLocalEngineState.installing) {
      throw new Error(latestLocalEngineState.error);
    }
    await new Promise((r) => setTimeout(r, 1200));
  }
  return false;
}

async function processAndSaveNativeResult(params: {
  sessionId: string;
  durationSec: number;
  title: string;
  mode: CaptureMode;
}): Promise<void> {
  if (processedNativeSessions.has(params.sessionId)) return;
  processedNativeSessions.add(params.sessionId);

  const curHealth = await checkLocalEngineHealth(settings.localServerUrl);
  if (curHealth?.status !== "ok") {
    showProcessingProgress({
      status: "running",
      stage: "preparing",
      stageLabel: "录音已安全保存 · 正在自动启用本机免费 Whisper",
      detail: "检测到本机尚未启动免费语音引擎，正在一键自动配置，完成后将自动转写本次会议...",
      percent: 5,
      elapsedSec: 0,
      segmentsFound: 0,
      latestText: "",
    });
    try {
      await nativeInstallLocalEngine(false);
      const ready = await waitForLocalEngineReady();
      if (!ready) {
        throw new Error("本机免费语音引擎启动超时，请点击上方「一键安装本机免费 Whisper」后从历史记录中一键重转本次录音。");
      }
      await refreshEngineStatus();
    } catch (err) {
      hideProcessingProgress();
      clearWorkspaceView("idle");
      processedNativeSessions.delete(params.sessionId);
      setStatus(
        `⚠️ 录音已保存在本机，但本地引擎未就绪：${err instanceof Error ? err.message : String(err)}`,
        "error"
      );
      return;
    }
  }

  if (liveBatchInFlight) {
    await liveBatchInFlight.catch(() => {});
  }

  const useFastFinalize =
    settings.liveTranscribeEnabled &&
    liveAccumSessionId === params.sessionId &&
    (liveMicCursorSec > 0 || liveRemoteCursorSec > 0);

  showProcessingProgress({
    status: "running",
    stage: useFastFinalize ? "diarizing" : "preparing",
    stageLabel: useFastFinalize ? "正在极速收尾（复用已转写文字）" : "正在提交转写任务",
    detail: useFastFinalize
      ? `已实时转写 ${liveMicSegments.length + liveRemoteSegments.length} 段文字，正在补转尾音、识别参会人身份并生成纪要...`
      : "正在加载双轨录音并进行语音活动检测...",
    percent: useFastFinalize ? 10 : 2,
    elapsedSec: 0,
    segmentsFound: useFastFinalize ? liveMicSegments.length + liveRemoteSegments.length : 0,
    latestText: "",
  });
  const expectedVal = ($("expectedSpeakers") as HTMLSelectElement).value;
  const expectedSpeakers = expectedVal ? Number(expectedVal) : null;
  const startedAtMs = Date.now();

  try {
    const result = useFastFinalize
      ? await finalizeLiveNativeMeeting({
          sessionId: params.sessionId,
          title: params.title,
          mode: params.mode,
          expectedSpeakers,
          settings,
          micCursorSec: liveMicCursorSec,
          remoteCursorSec: liveRemoteCursorSec,
          micSegments: liveMicSegments,
          remoteSegments: liveRemoteSegments,
          acousticEchoMutedSec: liveAcousticEchoMutedSec,
          onProgress: showProcessingProgress,
        })
      : await processNativeMeeting({
          sessionId: params.sessionId,
          title: params.title,
          mode: params.mode,
          expectedSpeakers,
          settings,
          onProgress: showProcessingProgress,
        });

    if (liveAccumSessionId === params.sessionId) {
      resetLiveAccumState(null);
    }

    const totalElapsedSec = Math.max(0.1, (Date.now() - startedAtMs) / 1000);
    const meta = result.telemetryMeta;
    const nowIso = new Date().toISOString();
    const record: MeetingRecord = {
      id: `mtg-${Date.now()}`,
      title: result.title || params.title,
      createdAt: nowIso,
      updatedAt: nowIso,
      durationSec: result.durationSec || params.durationSec,
      mode: params.mode,
      language: settings.language,
      echoFilteredCount: result.echoFilteredCount || 0,
      acousticEchoMutedSec: result.acousticEchoMutedSec || 0,
      segments: result.segments,
      speakerStats: result.speakerStats,
      speakerEmbeddings: result.speakerEmbeddings || {},
      analysis: result.analysis,
      audioUrl: result.audioUrl,
      nativeSessionId: result.nativeSessionId,
      diarizerModel: result.diarizerModel,
      telemetryMeta: meta,
    };

    const audioSec = Math.max(0, meta?.audioSec ?? record.durationSec ?? 0);
    const transSec = meta?.transcribeElapsedSec ?? totalElapsedSec;
    const rtf = meta?.rtf ?? (audioSec > 0.5 ? Number((transSec / audioSec).toFixed(3)) : 0);
    const engineTag =
      meta?.engine ||
      (settings.engineMode === "cloud" && settings.cloudAsr.apiKey
        ? "cloud"
        : lastServerHealth?.engineDetail || lastServerHealth?.engine || "unknown");
    const diarizerTag = meta?.diarizerModel || record.diarizerModel || lastServerHealth?.diarizerModel || "unknown";

    telemetry.track("transcribe_complete", {
      mode: params.mode,
      engine: engineTag,
      diarizer: diarizerTag,
      audio_sec: audioSec,
      elapsed_sec: transSec,
      rtf,
      segments_count: record.segments.length,
      speakers_count: record.speakerStats.length,
      echo_filtered: record.echoFilteredCount,
      fast_finalized: Boolean(useFastFinalize),
    });

    if ((meta?.vpAutoHitCount ?? 0) > 0) {
      telemetry.track("voiceprint_auto_hit", {
        vp_hits: meta!.vpAutoHitCount,
        speakers_count: record.speakerStats.length,
        diarizer: diarizerTag,
      });
    }

    if (record.segments.length > 0 && record.analysis) {
      telemetry.track("summary_generated", {
        provider: record.analysis.provider || "unknown",
        summary_elapsed_sec: meta?.summaryElapsedSec,
        action_items_count: record.analysis.actionItems?.length ?? 0,
        decisions_count: record.analysis.keyDecisions?.length ?? 0,
      });
    }

    await persistCurrentMeeting(record);
    await refreshHistoryBadge();
    hideProcessingProgress();
    renderMeetingView(record);
    professionUi?.autoGenerateFor(record);
    setStatus(
      useFastFinalize
        ? `⚡ 极速纪要生成完成！共识别 ${record.segments.length} 段发言、${record.speakerStats.length} 位说话人（复用了实时逐字稿，未重跑整场转写）。`
        : `✅ 分析完成！共识别 ${record.segments.length} 段发言、${record.speakerStats.length} 位说话人，可直接导出逐字稿或点击回听。`,
      "success"
    );
  } catch (err) {
    hideProcessingProgress();
    processedNativeSessions.delete(params.sessionId);
    if (err instanceof JobCancelledError) {
      telemetry.track("transcribe_failed", {
        mode: params.mode,
        stage: "cancelled",
        error_code: "cancelled",
        engine: lastServerHealth?.engineDetail || lastServerHealth?.engine || "unknown",
      });
      if (!currentMeeting) clearWorkspaceView("idle");
      setStatus("⏹ 已取消当前转写任务（原始录音已安全保留在「📚 历史记录」中，可随时重新打开）。", "info");
      return;
    }
    telemetry.track(
      "transcribe_failed",
      {
        mode: params.mode,
        stage: "transcribing",
        error_code: classifySafeErrorCode(err),
        engine: lastServerHealth?.engineDetail || lastServerHealth?.engine || "unknown",
      },
      true
    );
    clearWorkspaceView("idle");
    setStatus(
      `❌ 处理失败：${err instanceof Error ? err.message : String(err)}（录音文件已安全保存，可点右上角「📚 历史记录」一键重转）`,
      "error"
    );
  }
}

function hideMicLowAlert(): void {
  const el = document.getElementById("micLowAlertBanner");
  if (el) el.classList.add("hidden");
}

function updateMicDeviceHintUi(): void {
  const hint = document.getElementById("micDeviceHint");
  if (!hint) return;
  if (activeMicMuted) {
    hint.textContent = "系统已静音";
    hint.className = "mic-device-hint warn";
  } else if (activeMicIsVirtual) {
    hint.textContent = "虚拟设备（若无声请切回真实麦克风）";
    hint.className = "mic-device-hint warn";
  } else if (activeMicName) {
    hint.textContent = "智能回声消除 · 人声增益";
    hint.className = "mic-device-hint";
  } else {
    hint.textContent = "";
    hint.className = "mic-device-hint";
  }
}

function populateMicSelect(selectEl: HTMLSelectElement | null, info: NativeAudioInputsResult): void {
  if (!selectEl) return;
  const defDev = info.devices.find((d) => d.isDefault);
  const defLabel = defDev ? `跟随系统默认（${defDev.name}）` : "跟随系统默认麦克风";
  const opts: Array<{ value: string; label: string }> = [{ value: "", label: defLabel }];
  for (const d of info.devices) {
    const tags: string[] = [];
    if (d.isDefault) tags.push("默认");
    if (d.isVirtual) tags.push("虚拟");
    if (d.isMuted) tags.push("已静音");
    const suffix = tags.length ? `（${tags.join(" · ")}）` : "";
    opts.push({ value: d.uid, label: `${d.name}${suffix}` });
  }
  selectEl.innerHTML = opts
    .map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`)
    .join("");
  selectEl.value = info.selectedUid || "";
  if (selectEl.value !== (info.selectedUid || "")) {
    selectEl.value = "";
  }
}

async function refreshNativeAudioInputs(): Promise<void> {
  if (!isNativeMacApp()) return;
  try {
    const info = await nativeListAudioInputs();
    lastAudioInputs = info;
    activeMicName = info.activeName || "";
    activeMicIsVirtual = Boolean(info.activeIsVirtual);
    activeMicMuted = Boolean(info.activeMuted);
    populateMicSelect(document.getElementById("micDeviceSelect") as HTMLSelectElement | null, info);
    populateMicSelect(document.getElementById("cfgMicDeviceSelect") as HTMLSelectElement | null, info);
    document.getElementById("micDeviceBar")?.classList.remove("hidden");
    document.getElementById("cfgMicDeviceRow")?.classList.remove("hidden");
    updateMicDeviceHintUi();
  } catch {
    // Older desktop shell without listAudioInputs — degrade silently
  }
}

async function handleSelectAudioInput(uid: string): Promise<void> {
  if (!isNativeMacApp()) return;
  try {
    const info = await nativeSetAudioInput(uid);
    lastAudioInputs = info;
    activeMicName = info.activeName || "";
    activeMicIsVirtual = Boolean(info.activeIsVirtual);
    activeMicMuted = Boolean(info.activeMuted);
    activeRecordPeakMic = 0;
    micAlertDismissedForSession = false;
    hideMicLowAlert();
    populateMicSelect(document.getElementById("micDeviceSelect") as HTMLSelectElement | null, info);
    populateMicSelect(document.getElementById("cfgMicDeviceSelect") as HTMLSelectElement | null, info);
    updateMicDeviceHintUi();
    setStatus(`🎤 已切换麦克风：${info.activeName || "系统默认麦克风"}`, "success");
  } catch (err) {
    setStatus(`切换麦克风失败：${err instanceof Error ? err.message : String(err)}`, "error");
    void refreshNativeAudioInputs();
  }
}

function evaluateLowMicAlert(elapsedSec: number, micLevel: number, isPausedNow: boolean): void {
  if (isPausedNow) return;
  const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;
  if (mode === "system_only") {
    hideMicLowAlert();
    return;
  }
  if (micLevel >= 0.08) {
    hideMicLowAlert();
    return;
  }
  if (micAlertDismissedForSession) return;

  const banner = document.getElementById("micLowAlertBanner");
  const textEl = document.getElementById("micLowAlertText");
  if (!banner || !textEl) return;

  const devLabel = activeMicName ? `「${activeMicName}」` : "";
  if (activeMicMuted) {
    textEl.textContent = `⚠️ 当前麦克风${devLabel}处于系统静音状态，请取消静音或在上方切换输入麦克风。`;
    banner.classList.remove("hidden");
    return;
  }
  if (activeMicIsVirtual && elapsedSec >= 4 && activeRecordPeakMic < 0.04) {
    textEl.textContent = `⚠️ 当前正在采集虚拟音频设备${devLabel}且未检测到声音，请在上方切换为真实麦克风。`;
    banner.classList.remove("hidden");
    return;
  }
  if (elapsedSec >= 6 && activeRecordPeakMic < 0.04) {
    textEl.textContent = `⚠️ 当前麦克风${devLabel}几乎未检测到人声：请检查上方是否选错输入设备、系统输入音量过低或系统麦克风权限。`;
    banner.classList.remove("hidden");
  }
}

function updateRecordingUiState(recording: boolean, paused: boolean): void {
  isRecording = recording;
  isPaused = paused;
  if (!recording) {
    hideMicLowAlert();
    micAlertDismissedForSession = false;
  }
  $("btnStart").classList.toggle("hidden", recording);
  $("btnPause").classList.toggle("hidden", !recording);
  $("btnStop").classList.toggle("hidden", !recording);
  $("btnPause").textContent = paused ? "继续" : "暂停";
  ($("captureMode") as HTMLSelectElement).disabled = recording;
  document.body.classList.toggle("is-recording", recording);
  document.body.classList.toggle("is-paused", recording && paused);
  if (recording) {
    setHeroEyebrow(paused ? "已暂停" : "正在录音");
  }

  const dot = $("recStateDot");
  dot.className = "state-dot " + (!recording ? "idle" : paused ? "paused" : "recording");
}

function appendLiveLine(seg: TranscriptSegment): void {
  liveLines.push(seg);
  const box = $("liveLines");
  const line = document.createElement("div");
  line.innerHTML = `<strong>[${formatMmSs(seg.start)}] ${escapeHtml(
    seg.speaker
  )}：</strong>${escapeHtml(seg.text)}`;
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}

async function runProcessingPipeline(params: {
  title: string;
  mode: CaptureMode;
  micBlob?: Blob;
  remoteBlob?: Blob;
  singleBlob?: Blob;
  durationSec: number;
  isImport?: boolean;
}): Promise<void> {
  showProcessingProgress({
    status: "running",
    stage: "preparing",
    stageLabel: "正在上传并标准化音频",
    detail: "正在将音视频文件转换为 16kHz 语音标准格式...",
    percent: 3,
    elapsedSec: 0,
    segmentsFound: 0,
    latestText: "",
  });
  const expectedVal = ($("expectedSpeakers") as HTMLSelectElement).value;
  const expectedSpeakers = expectedVal ? Number(expectedVal) : null;
  const startedAtMs = Date.now();
  const telemetryMode = params.isImport ? "import" : params.mode;

  try {
    const result = await processMeetingAudio({
      title: params.title,
      mode: params.mode,
      expectedSpeakers,
      settings,
      micBlob: params.micBlob,
      remoteBlob: params.remoteBlob,
      singleBlob: params.singleBlob,
      onProgress: showProcessingProgress,
    });

    const totalElapsedSec = Math.max(0.1, (Date.now() - startedAtMs) / 1000);
    const meta = result.telemetryMeta;
    const nowIso = new Date().toISOString();
    const record: MeetingRecord = {
      id: `mtg-${Date.now()}`,
      title: result.title || params.title,
      createdAt: nowIso,
      updatedAt: nowIso,
      durationSec: result.durationSec || params.durationSec,
      mode: params.mode,
      language: settings.language,
      echoFilteredCount: result.echoFilteredCount || 0,
      acousticEchoMutedSec: result.acousticEchoMutedSec || 0,
      segments: result.segments,
      speakerStats: result.speakerStats,
      speakerEmbeddings: result.speakerEmbeddings || {},
      analysis: result.analysis,
      audioBlob: params.singleBlob || params.remoteBlob || params.micBlob,
      micBlob: params.micBlob,
      remoteBlob: params.remoteBlob,
      diarizerModel: result.diarizerModel,
      telemetryMeta: meta,
    };

    const audioSec = Math.max(0, meta?.audioSec ?? record.durationSec ?? 0);
    const transSec = meta?.transcribeElapsedSec ?? totalElapsedSec;
    const rtf = meta?.rtf ?? (audioSec > 0.5 ? Number((transSec / audioSec).toFixed(3)) : 0);
    const engineTag =
      meta?.engine ||
      (settings.engineMode === "cloud" && settings.cloudAsr.apiKey
        ? "cloud"
        : lastServerHealth?.engineDetail || lastServerHealth?.engine || "unknown");
    const diarizerTag = meta?.diarizerModel || record.diarizerModel || lastServerHealth?.diarizerModel || "unknown";

    telemetry.track("transcribe_complete", {
      mode: telemetryMode,
      engine: engineTag,
      diarizer: diarizerTag,
      audio_sec: audioSec,
      elapsed_sec: transSec,
      rtf,
      segments_count: record.segments.length,
      speakers_count: record.speakerStats.length,
      echo_filtered: record.echoFilteredCount,
      fast_finalized: false,
    });
    if ((meta?.vpAutoHitCount ?? 0) > 0) {
      telemetry.track("voiceprint_auto_hit", {
        vp_hits: meta!.vpAutoHitCount,
        speakers_count: record.speakerStats.length,
        diarizer: diarizerTag,
      });
    }
    if (record.segments.length > 0 && record.analysis) {
      telemetry.track("summary_generated", {
        provider: record.analysis.provider || "unknown",
        summary_elapsed_sec: meta?.summaryElapsedSec,
        action_items_count: record.analysis.actionItems?.length ?? 0,
        decisions_count: record.analysis.keyDecisions?.length ?? 0,
      });
    }

    await saveMeeting(record);
    await refreshHistoryBadge();
    hideProcessingProgress();
    renderMeetingView(record);
    professionUi?.autoGenerateFor(record);
    setStatus(
      `✅ 分析完成！共识别 ${record.segments.length} 段发言、${record.speakerStats.length} 位说话人，可直接点击右上角导出逐字稿。`,
      "success"
    );
  } catch (err) {
    hideProcessingProgress();
    if (err instanceof JobCancelledError) {
      telemetry.track("transcribe_failed", {
        mode: telemetryMode,
        stage: "cancelled",
        error_code: "cancelled",
      });
      if (!currentMeeting) clearWorkspaceView("idle");
      setStatus("⏹ 已取消当前转写任务。", "info");
      return;
    }
    telemetry.track(
      "transcribe_failed",
      {
        mode: telemetryMode,
        stage: "transcribing",
        error_code: classifySafeErrorCode(err),
      },
      true
    );
    setStatus(`❌ 处理失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function stopAndProcess(): Promise<void> {
  if (isNativeMacApp() && nativeSessionId) {
    isProcessingNativeStop = true;
    const activeSid = nativeSessionId;
    stopNativeLivePolling();
    updateRecordingUiState(false, false);
    updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
    $("livePreviewCard").classList.add("hidden");
    $("micMeterFill").style.width = "0%";
    $("remoteMeterFill").style.width = "0%";
    $("micDbText").textContent = "待机";
    $("remoteDbText").textContent = "待机";
    try {
      const stopRes = await nativeStopRecording();
      nativeSessionId = null;
      const micSilent = (stopRes.mode === "dual" || stopRes.mode === "mic_only") && activeRecordPeakMic < 0.015;
      const remoteSilent = (stopRes.mode === "dual" || stopRes.mode === "system_only") && activeRecordPeakRemote < 0.015;
      const silentWarning = stopRes.durationSec >= 8 && (micSilent || remoteSilent);
      telemetry.track("record_stop", {
        mode: stopRes.mode,
        trigger: activeRecordTrigger,
        elapsed_sec: stopRes.durationSec,
        mic_silent: micSilent,
        remote_silent: remoteSilent,
        silent_warning: silentWarning,
      });
      await processAndSaveNativeResult(stopRes);
    } catch (err) {
      nativeSessionId = null;
      setStatus(`停止录音异常：${err instanceof Error ? err.message : String(err)}`, "error");
    } finally {
      if (nativeSessionId === activeSid) nativeSessionId = null;
      isProcessingNativeStop = false;
    }
    return;
  }

  if (!recorder) return;
  const currentRecorder = recorder;
  recorder = null;
  updateRecordingUiState(false, false);
  $("livePreviewCard").classList.add("hidden");
  $("micMeterFill").style.width = "0%";
  $("remoteMeterFill").style.width = "0%";
  $("micDbText").textContent = "待机";
  $("remoteDbText").textContent = "待机";

  const title = ($("meetingTitle") as HTMLInputElement).value.trim() || defaultMeetingTitle();
  const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;

  try {
    const recResult = await currentRecorder.stop();
    const micSilent = (mode === "dual" || mode === "mic_only") && activeRecordPeakMic < 0.015;
    const remoteSilent = (mode === "dual" || mode === "system_only") && activeRecordPeakRemote < 0.015;
    telemetry.track("record_stop", {
      mode,
      trigger: activeRecordTrigger,
      elapsed_sec: recResult.durationSec,
      mic_silent: micSilent,
      remote_silent: remoteSilent,
      silent_warning: recResult.durationSec >= 8 && (micSilent || remoteSilent),
    });
    if (currentDraftId) {
      await deleteRecordingDraft(currentDraftId);
      currentDraftId = null;
    }
    await runProcessingPipeline({
      title,
      mode,
      micBlob: recResult.micBlob,
      remoteBlob: recResult.remoteBlob,
      singleBlob: recResult.mixedBlob,
      durationSec: recResult.durationSec,
    });
  } catch (err) {
    setStatus(`停止录音异常：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function startRecording(trigger: "manual" | "quick_banner" = "manual"): Promise<void> {
  if (isRecording) return;
  activeRecordTrigger = trigger;
  activeRecordPeakMic = 0;
  activeRecordPeakRemote = 0;
  micAlertDismissedForSession = false;
  hideMicLowAlert();
  if (isNativeMacApp()) {
    void refreshNativeAudioInputs();
  }
  const titleInput = $("meetingTitle") as HTMLInputElement;
  if (!titleInput.value.trim() || (currentMeeting && titleInput.value.trim() === currentMeeting.title)) {
    titleInput.value = defaultMeetingTitle();
  }
  const title = titleInput.value.trim();
  const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;
  liveLines = [];
  $("liveLines").innerHTML = "";
  $("livePreviewCard").classList.add("hidden");
  clearWorkspaceView("recording");

  if (isNativeMacApp()) {
    try {
      const res = await nativeStartRecording({ mode, title });
      nativeSessionId = res.sessionId;
      updateRecordingUiState(true, false);
      updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
      startNativeLivePolling(res.sessionId);
      telemetry.track("record_start", {
        mode,
        trigger,
        live_mode: settings.liveTranscribeEnabled,
      });
      setStatus("🔴 正在本机纯音频直录中（我的麦克风 + 腾讯会议系统音，零录屏）...", "success");
    } catch (err) {
      updateRecordingUiState(false, false);
      telemetry.track(
        "transcribe_failed",
        {
          mode,
          stage: "recording",
          error_code: classifySafeErrorCode(err),
          permission_error: classifySafeErrorCode(err) === "permission_denied",
        },
        true
      );
      setStatus(
        `无法启动录音：${err instanceof Error ? err.message : String(err)}`,
        "error"
      );
    }
    return;
  }

  currentDraftId = `draft-${Date.now()}`;
  setStatus("请在浏览器弹窗中授权麦克风，并在共享弹窗底部勾选「同时共享系统音频」...", "info");

  const nextRecorder = new DualTrackRecorder(mode, {
    onLevels: (micLv, remLv) => {
      if (micLv > activeRecordPeakMic) activeRecordPeakMic = micLv;
      if (remLv > activeRecordPeakRemote) activeRecordPeakRemote = remLv;
      $("micMeterFill").style.width = `${Math.round(micLv * 100)}%`;
      $("remoteMeterFill").style.width = `${Math.round(remLv * 100)}%`;
      $("micDbText").textContent = micLv > 0.08 ? "有声" : "安静";
      $("remoteDbText").textContent = remLv > 0.06 ? "有声" : "安静";
    },
    onTick: (sec) => {
      $("recTimer").textContent = formatMmSs(sec);
    },
    onChunksSaved: (chunks) => {
      if (!currentDraftId) return;
      saveRecordingDraft({
        id: currentDraftId,
        title,
        mode,
        createdAt: new Date().toISOString(),
        ...chunks,
      }).catch(() => {});
    },
    onLiveChunk: async (source, chunk, offsetSec) => {
      if (!settings.liveTranscribeEnabled) return;
      const health = await checkLocalEngineHealth(settings.localServerUrl);
      if (health?.status !== "ok") return;
      const segs = await transcribeLiveChunk(
        settings.localServerUrl,
        chunk,
        source,
        offsetSec,
        settings.language
      );
      if (segs.length) {
        $("livePreviewCard").classList.remove("hidden");
        segs.forEach(appendLiveLine);
      }
    },
    onUnexpectedStop: (reason) => {
      setStatus(reason, "info");
      stopAndProcess();
    },
  });

  try {
    await nextRecorder.start();
    recorder = nextRecorder;
    updateRecordingUiState(true, false);
    telemetry.track("record_start", {
      mode,
      trigger,
      live_mode: settings.liveTranscribeEnabled,
    });
    setStatus("🔴 正在双轨录制中（左声道=我，右声道=腾讯会议系统音）...", "success");
  } catch (err) {
    updateRecordingUiState(false, false);
    const errCode = err instanceof MissingSystemAudioError ? "missing_system_audio" : classifySafeErrorCode(err);
    telemetry.track(
      "transcribe_failed",
      {
        mode,
        stage: "recording",
        error_code: errCode,
        permission_error: errCode === "permission_denied",
      },
      true
    );
    if (err instanceof MissingSystemAudioError) {
      setStatus(err.message, "error");
    } else {
      setStatus(
        `无法启动录音：${err instanceof Error ? err.message : String(err)}`,
        "error"
      );
    }
  }
}

function pickAuditionSamples(meeting: MeetingRecord, speaker: string): TranscriptSegment[] {
  const segs = meeting.segments.filter((s) => s.speaker === speaker && s.text.trim().length > 0);
  if (segs.length <= 3) return segs;
  const scored = segs.map((s) => {
    const dur = Math.max(0.2, s.end - s.start);
    const idealScore = dur >= 2.0 && dur <= 12.0 ? 100 + Math.min(dur, 8) * 5 : dur * 4;
    return { seg: s, score: idealScore + Math.min(s.text.length, 40) * 0.5 };
  });
  scored.sort((a, b) => b.score - a.score);
  return scored
    .slice(0, 3)
    .map((x) => x.seg)
    .sort((a, b) => a.start - b.start);
}

function playAuditionSegment(seg: TranscriptSegment, btn: HTMLButtonElement): void {
  const alreadyPlaying = btn.classList.contains("playing");
  stopRenameAudition();
  if (alreadyPlaying) return;

  const audio = $<HTMLAudioElement>("audioPlayer");
  if (!audio.src && currentMeeting) {
    bindAudioPlayer(
      currentMeeting.audioBlob || currentMeeting.remoteBlob || currentMeeting.micBlob,
      currentMeeting.audioUrl
    );
  }
  if (!audio.src) {
    setStatus("当前会议记录没有可回放的音频文件。", "error");
    return;
  }

  btn.classList.add("playing");
  btn.textContent = "⏹ 停止";

  const endTime = Math.max(seg.start + 0.6, seg.end + 0.25);
  const onTimeUpdate = () => {
    if (audio.currentTime >= endTime) {
      stopRenameAudition();
    }
  };
  const onEnded = () => {
    stopRenameAudition();
  };

  auditionCleanup = () => {
    audio.removeEventListener("timeupdate", onTimeUpdate);
    audio.removeEventListener("ended", onEnded);
  };
  audio.addEventListener("timeupdate", onTimeUpdate);
  audio.addEventListener("ended", onEnded);

  const startPlay = () => {
    try {
      audio.currentTime = Math.max(0, seg.start);
    } catch {
      // Ignore if metadata still loading
    }
    audio.play().catch(() => {
      stopRenameAudition();
    });
  };

  if (audio.readyState >= 1) {
    startPlay();
  } else {
    const onLoaded = () => {
      audio.removeEventListener("loadedmetadata", onLoaded);
      startPlay();
    };
    audio.addEventListener("loadedmetadata", onLoaded);
    audio.load();
  }
}

function showRenameModalError(msg: string): void {
  const errEl = $("renameModalError");
  const input = $("renameInput") as HTMLInputElement;
  if (!msg) {
    errEl.classList.add("hidden");
    errEl.textContent = "";
    input.classList.remove("input-error-ring");
    return;
  }
  errEl.textContent = msg;
  errEl.classList.remove("hidden");
  input.classList.add("input-error-ring");
  input.focus();
}

function syncRenameNextButtonLabel(): void {
  if (!currentMeeting || !renameTargetSpeaker) return;
  const remainingUnid = getUnidentifiedSpeakers(currentMeeting).filter((s) => s !== renameTargetSpeaker);
  const nextBtn = $("btnConfirmRenameNext");
  nextBtn.classList.toggle("hidden", remainingUnid.length === 0);
  const hasName = ($("renameInput") as HTMLInputElement).value.trim().length > 0;
  nextBtn.textContent = hasName ? "保存并认下一位 →" : "先跳过，认下一位 →";
}

async function openRenameModal(oldSpeaker: string, segmentId: string | null = null): Promise<void> {
  if (!currentMeeting) return;
  stopRenameAudition();
  renameTargetSpeaker = oldSpeaker;
  renameTargetSegmentId = segmentId;
  $("renameOldLabel").textContent = oldSpeaker;

  const input = $("renameInput") as HTMLInputElement;
  input.value = isUnidentifiedSpeaker(oldSpeaker) ? "" : oldSpeaker;
  showRenameModalError("");
  input.oninput = () => {
    showRenameModalError("");
    syncRenameNextButtonLabel();
  };

  const spkCount = currentMeeting.segments.filter((s) => s.speaker === oldSpeaker).length;
  const scopeRow = $("renameScopeRow");
  const batchRadio = $("renameScopeBatch") as HTMLInputElement;
  const singleRadio = $("renameScopeSingle") as HTMLInputElement;
  batchRadio.checked = true;
  singleRadio.checked = false;
  $("renameScopeBatchLabel").textContent = `修改整场（${spkCount} 段）`;
  scopeRow.classList.toggle("hidden", !segmentId || spkCount <= 1);

  let emb = currentMeeting.speakerEmbeddings?.[oldSpeaker];
  let hasEmb = Boolean(emb?.length);
  const spkSegments = currentMeeting.segments.filter((s) => s.speaker === oldSpeaker);
  const isMicOnlySpeaker =
    spkSegments.length > 0 && spkSegments.every((s) => s.source === "mic") && currentMeeting.mode !== "mic_only";
  let isExtractingEmb = !hasEmb && Boolean(currentMeeting.nativeSessionId && spkSegments.length > 0);
  const chk = $("saveVoiceprintChk") as HTMLInputElement;
  const chkLabel = $("saveVoiceprintLabel");
  const chkHint = $("saveVoiceprintHint");
  const syncScopeUi = (autoToggleChecked = true) => {
    const isSingle = Boolean(segmentId && singleRadio.checked);
    $("renameInputTitle").textContent = isSingle
      ? "这一句实际是谁说的？"
      : "或输入名字";
    chk.disabled = !hasEmb || isSingle;
    if (autoToggleChecked) {
      chk.checked = hasEmb && !isSingle;
    } else if (chk.disabled) {
      chk.checked = false;
    }
    chkLabel.classList.toggle("is-disabled", chk.disabled);
    if (isSingle) {
      chkHint.textContent = "仅在「修改整场」时可同步保存到声纹库。";
      chkHint.classList.remove("hidden");
    } else if (!hasEmb && isExtractingEmb) {
      chkHint.textContent = "正在提取该发言人的声纹特征…";
      chkHint.classList.remove("hidden");
    } else if (!hasEmb && isMicOnlySpeaker) {
      chkHint.textContent = "本机麦克风已独立分轨，默认始终识别为你自己；升级到新版后也可保存自己声纹。";
      chkHint.classList.remove("hidden");
    } else if (!hasEmb) {
      chkHint.textContent = "该发言人暂无可用声纹（音频过短或未在本地引擎提取）。";
      chkHint.classList.remove("hidden");
    } else {
      chkHint.textContent = "";
      chkHint.classList.add("hidden");
    }
  };
  batchRadio.onchange = () => syncScopeUi(true);
  singleRadio.onchange = () => syncScopeUi(true);
  syncScopeUi(true);

  // 1) Render voice audition clips right inside the modal (put clicked segment first when single-sentence clicked)
  const sampleList = $("renameSampleList");
  sampleList.innerHTML = "";
  let samples = pickAuditionSamples(currentMeeting, oldSpeaker);
  if (segmentId) {
    const clickedSeg = currentMeeting.segments.find((s) => s.id === segmentId);
    if (clickedSeg) {
      samples = [clickedSeg, ...samples.filter((s) => s.id !== clickedSeg.id)].slice(0, 3);
    }
  }
  const hasAudio = Boolean(
    currentMeeting.audioUrl || currentMeeting.audioBlob || currentMeeting.remoteBlob || currentMeeting.micBlob
  );
  if (samples.length === 0) {
    sampleList.innerHTML = `<p class="modal-hint">暂无可试听的发言片段。</p>`;
  } else {
    for (const seg of samples) {
      const item = document.createElement("div");
      item.className = "audition-item";
      item.innerHTML = `
        <div class="audition-text" title="${escapeHtml(seg.text)}">
          <span class="audition-time">${formatMmSs(seg.start)}-${formatMmSs(seg.end)}</span>
          ${escapeHtml(seg.text)}
        </div>
        <button type="button" class="sm-ghost-btn audition-play-btn">${hasAudio ? "▶ 试听" : "无音频"}</button>
      `;
      const playBtn = item.querySelector(".audition-play-btn") as HTMLButtonElement;
      if (!hasAudio) {
        playBtn.disabled = true;
      } else {
        playBtn.addEventListener("click", () => playAuditionSegment(seg, playBtn));
      }
      sampleList.appendChild(item);
    }
  }

  // 2) Render saved team voiceprint library sorted by voiceprint similarity
  const vpRow = $("renameVoiceprintMatches");
  vpRow.innerHTML = `<span class="modal-hint">正在匹配本地声纹库...</span>`;

  // 3) Render other speakers in this meeting (for merging split clusters)
  const otherSpeakers = Array.from(new Set(currentMeeting.segments.map((s) => s.speaker))).filter(
    (s) => s !== oldSpeaker
  );
  const meetingWrap = $("renameMeetingSpeakersWrap");
  const meetingRow = $("renameMeetingSpeakersRow");
  meetingRow.innerHTML = "";
  if (otherSpeakers.length > 0) {
    meetingWrap.classList.remove("hidden");
    for (const spk of otherSpeakers) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "vp-match-chip";
      btn.textContent = `并入「${spk}」`;
      btn.onclick = () => {
        input.value = spk;
        showRenameModalError("");
        syncRenameNextButtonLabel();
        vpRow.querySelectorAll(".vp-match-chip").forEach((el) => el.classList.remove("selected"));
        meetingRow.querySelectorAll(".vp-match-chip").forEach((el) => el.classList.remove("selected"));
        btn.classList.add("selected");
      };
      meetingRow.appendChild(btn);
    }
  } else {
    meetingWrap.classList.add("hidden");
  }

  syncRenameNextButtonLabel();

  const row = $("detectedNamesRow");
  row.innerHTML = "";
  const detected = await loadDetectedParticipants();
  if (detected?.names?.length) {
    for (const name of detected.names) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sm-ghost-btn";
      btn.textContent = name;
      btn.onclick = () => {
        input.value = name;
        showRenameModalError("");
        syncRenameNextButtonLabel();
      };
      row.appendChild(btn);
    }
  }

  $("renameModal").classList.remove("hidden");
  input.focus();

  if (!hasEmb && currentMeeting.nativeSessionId && spkSegments.length > 0) {
    const extracted = await extractSpeakerEmbeddingFromNative({
      serverUrl: settings.localServerUrl,
      sessionId: currentMeeting.nativeSessionId,
      speaker: oldSpeaker,
      segments: spkSegments,
    });
    if (renameTargetSpeaker !== oldSpeaker) return;
    isExtractingEmb = false;
    if (extracted && extracted.length > 0) {
      emb = extracted;
      hasEmb = true;
      currentMeeting.speakerEmbeddings = {
        ...(currentMeeting.speakerEmbeddings || {}),
        [oldSpeaker]: extracted,
      };
    }
    syncScopeUi(true);
  }

  const suggestions = await suggestVoiceprints(settings.localServerUrl, emb);
  if (renameTargetSpeaker !== oldSpeaker) return;
  vpRow.innerHTML = "";
  if (suggestions.length === 0) {
    vpRow.innerHTML = `<span class="modal-hint">团队声纹库暂无成员。在下方输入姓名并勾选「保存声纹」后，下次这里即可一键点选。</span>`;
  } else {
    for (const vp of suggestions) {
      const btn = document.createElement("button");
      btn.type = "button";
      const simPct = vp.similarity !== null ? Math.round(vp.similarity * 100) : null;
      const highMatch = typeof vp.isHighMatch === "boolean" ? vp.isHighMatch : simPct !== null && simPct >= 52;
      btn.className = `vp-match-chip ${highMatch ? "high-match" : ""}`;
      const tagHtml =
        simPct !== null
          ? `<span class="vp-sim-tag">相似度 ${simPct}%</span>`
          : vp.compatible === false
          ? `<span class="vp-sim-tag legacy">旧版声纹 · 点击升级</span>`
          : `<span class="vp-sim-tag">${vp.samplesCount} 次样本</span>`;
      btn.innerHTML = `<span class="avatar xs remote-0">${escapeHtml(speakerInitial(vp.name))}</span><span>${escapeHtml(vp.name)}</span>${tagHtml}`;
      btn.title =
        vp.compatible === false
          ? `点击将「${oldSpeaker}」绑定为「${vp.name}」并升级为高精度 CAM++ 声纹`
          : `点击将「${oldSpeaker}」归属为已配置声纹的「${vp.name}」并融合校准声纹`;
      btn.onclick = () => {
        input.value = vp.name;
        showRenameModalError("");
        syncRenameNextButtonLabel();
        vpRow.querySelectorAll(".vp-match-chip").forEach((el) => el.classList.remove("selected"));
        meetingRow.querySelectorAll(".vp-match-chip").forEach((el) => el.classList.remove("selected"));
        btn.classList.add("selected");
        if (hasEmb && !($("renameScopeSingle") as HTMLInputElement).checked) {
          chk.checked = true;
        }
      };
      vpRow.appendChild(btn);
    }
  }
}

function mergeEmbeddingsAvg(a: number[], b: number[]): number[] {
  if (a.length !== b.length || a.length === 0) return a;
  const sum = a.map((v, idx) => (v + b[idx]) * 0.5);
  const norm = Math.sqrt(sum.reduce((acc, v) => acc + v * v, 0));
  return norm > 1e-6 ? sum.map((v) => Number((v / norm).toFixed(6))) : sum;
}

async function confirmRename(continueNext = false): Promise<void> {
  if (!currentMeeting || !renameTargetSpeaker) return;
  const newName = ($("renameInput") as HTMLInputElement).value.trim();
  const oldName = renameTargetSpeaker;
  if (!newName) {
    if (continueNext) {
      const allUnid = getUnidentifiedSpeakers(currentMeeting);
      if (allUnid.length > 1) {
        const curIdx = allUnid.indexOf(oldName);
        const nextSpeaker = allUnid[(curIdx + 1) % allUnid.length];
        if (nextSpeaker && nextSpeaker !== oldName) {
          stopRenameAudition();
          await openRenameModal(nextSpeaker);
          return;
        }
      }
    }
    showRenameModalError("⚠️ 请先点选上方一位声纹库成员，或在下方输入框填写姓名后再确认绑定。");
    return;
  }
  showRenameModalError("");

  stopRenameAudition();
  const isSingleScope = Boolean(
    renameTargetSegmentId && ($("renameScopeSingle") as HTMLInputElement).checked
  );

  let vpSaved = false;
  if (isSingleScope && renameTargetSegmentId) {
    currentMeeting.segments = currentMeeting.segments.map((seg) =>
      seg.id === renameTargetSegmentId ? { ...seg, speaker: newName } : seg
    );
    currentMeeting.speakerStats = computeSpeakerStats(currentMeeting.segments);
  } else {
    currentMeeting.segments = renameSpeakerInSegments(
      currentMeeting.segments,
      oldName,
      newName
    );
    currentMeeting.speakerStats = computeSpeakerStats(currentMeeting.segments);

    const emb = currentMeeting.speakerEmbeddings?.[oldName];
    if (emb && oldName !== newName) {
      const existingTargetEmb = currentMeeting.speakerEmbeddings?.[newName];
      currentMeeting.speakerEmbeddings[newName] = existingTargetEmb?.length
        ? mergeEmbeddingsAvg(existingTargetEmb, emb)
        : emb;
      delete currentMeeting.speakerEmbeddings[oldName];
    }

    const saveVp = ($("saveVoiceprintChk") as HTMLInputElement).checked;
    if (saveVp && emb?.length) {
      try {
        const existingBefore = Boolean(currentMeeting.speakerEmbeddings?.[newName] && oldName !== newName);
        await upsertVoiceprint(settings.localServerUrl, newName, emb);
        vpSaved = true;
        await refreshEngineStatus();
        const isMicSpk = currentMeeting.segments.some((s) => s.speaker === newName && s.source === "mic");
        telemetry.track("voiceprint_save", {
          vp_source: isMicSpk ? "mic" : "remote",
          vp_is_merge: existingBefore,
          vp_total_saved: lastServerHealth?.voiceprintsCount ?? 0,
        });
      } catch {
        // Non-fatal if local engine is offline
      }
    }
  }

  renameTargetSegmentId = null;
  currentMeeting.updatedAt = new Date().toISOString();
  await persistCurrentMeeting(currentMeeting);
  renderSpeakerBar();
  renderTranscript();
  renderAnalysis();

  const nextUnid = continueNext && !isSingleScope ? getUnidentifiedSpeakers(currentMeeting)[0] : undefined;
  if (nextUnid) {
    setStatus(
      `✅ 已将「${oldName}」绑定为「${newName}」${vpSaved ? "并融合校准声纹" : ""}，继续识别下一位「${nextUnid}」...`,
      "success"
    );
    await openRenameModal(nextUnid);
    return;
  }

  $("renameModal").classList.add("hidden");
  setStatus(
    isSingleScope
      ? `✅ 已仅修正该句发言人为「${newName}」（其余段落保持不变）。`
      : `✅ 已将「${oldName}」批量替换为「${newName}」${vpSaved ? "，并已融合保存到高精度团队声纹库" : ""}。`,
    "success"
  );
}

async function openHistoryModal(): Promise<void> {
  const list = $("historyList");
  list.innerHTML = `<p class="modal-hint">正在加载历史记录...</p>`;
  $("historyModal").classList.remove("hidden");

  const [allIdb, nativeRecs] = await Promise.all([
    listMeetings(),
    fetchNativeRecordings(settings.localServerUrl),
  ]);

  list.innerHTML = "";

  const idbBySessionId = new Map<string, MeetingRecord>();
  for (const item of allIdb) {
    if (item.nativeSessionId && !idbBySessionId.has(item.nativeSessionId)) {
      idbBySessionId.set(item.nativeSessionId, item);
    }
  }

  interface CompletedHistoryEntry {
    key: string;
    title: string;
    timeLabel: string;
    durationSec: number;
    segmentsCount: number;
    summaryPreview: string;
    sessionId?: string;
    mode: CaptureMode;
    idbRecord?: MeetingRecord;
    hasDiskResult?: boolean;
  }

  const completedEntries: CompletedHistoryEntry[] = [];
  const untranscribedNative: typeof nativeRecs = [];
  const seenIdbIds = new Set<string>();

  for (const rec of nativeRecs) {
    const idb = idbBySessionId.get(rec.sessionId);
    if (rec.hasResult || idb) {
      if (idb) seenIdbIds.add(idb.id);
      completedEntries.push({
        key: rec.sessionId,
        title: idb?.title || rec.title,
        timeLabel: rec.recordedAt,
        durationSec: idb?.durationSec || rec.durationSec,
        segmentsCount: idb ? idb.segments.length : rec.segmentsCount || 0,
        summaryPreview:
          (idb?.analysis?.summary ? idb.analysis.summary.slice(0, 75) + (idb.analysis.summary.length > 75 ? "…" : "") : "") ||
          rec.summaryPreview ||
          "",
        sessionId: rec.sessionId,
        mode: rec.mode,
        idbRecord: idb,
        hasDiskResult: Boolean(rec.hasResult),
      });
    } else {
      untranscribedNative.push(rec);
    }
  }

  for (const item of allIdb) {
    if (seenIdbIds.has(item.id)) continue;
    completedEntries.push({
      key: item.id,
      title: item.title,
      timeLabel: item.createdAt.slice(0, 16).replace("T", " "),
      durationSec: item.durationSec,
      segmentsCount: item.segments.length,
      summaryPreview: item.analysis?.summary
        ? item.analysis.summary.slice(0, 75) + (item.analysis.summary.length > 75 ? "…" : "")
        : "",
      sessionId: item.nativeSessionId,
      mode: item.mode,
      idbRecord: item,
      hasDiskResult: false,
    });
  }

  const savedTitle = document.createElement("h4");
  savedTitle.textContent = `已生成纪要 · ${completedEntries.length}`;
  list.appendChild(savedTitle);

  if (completedEntries.length === 0) {
    const empty = document.createElement("p");
    empty.className = "modal-hint";
    empty.textContent = "还没有会议纪要。完成一次录音后，就能在这里随时查看。";
    list.appendChild(empty);
  } else {
    for (const entry of completedEntries) {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML = `
        <div style="min-width:0;flex:1;">
          <div class="list-row-title">${escapeHtml(entry.title)}</div>
          <div class="list-row-sub">${escapeHtml(entry.timeLabel)} · 时长 ${formatMmSs(
        entry.durationSec
      )} · ${entry.segmentsCount} 段</div>
          ${
            entry.summaryPreview
              ? `<div class="history-summary-preview">${escapeHtml(entry.summaryPreview)}</div>`
              : ""
          }
        </div>
        <div class="banner-actions">
          <button type="button" class="sm-primary-btn open-btn">打开</button>
          ${entry.sessionId ? `<button type="button" class="sm-ghost-btn retrans-btn" title="用原始录音重新转写">重新转写</button>` : ""}
          <button type="button" class="sm-ghost-btn del-btn">删除</button>
        </div>
      `;

      const openDetail = async () => {
        let record: MeetingRecord | null = null;
        if (entry.sessionId && entry.hasDiskResult) {
          record = await fetchNativeRecordingResult(settings.localServerUrl, entry.sessionId);
        }
        if (!record && entry.idbRecord) {
          record = entry.idbRecord;
          if (entry.sessionId) {
            if (!record.audioUrl) {
              record.audioUrl = `/api/native-recordings/${encodeURIComponent(entry.sessionId)}/audio`;
            }
            if (!entry.hasDiskResult) {
              await saveNativeRecordingResult(settings.localServerUrl, entry.sessionId, record);
              // Re-fetch from backend so legacy records transparently auto-upgrade to CAM++ on first open
              const upgraded = await fetchNativeRecordingResult(settings.localServerUrl, entry.sessionId);
              if (upgraded) {
                record = upgraded;
              }
            }
          }
        }
        if (!record) {
          setStatus("未能读取该条会议纪要详情，请尝试点击「重转」。", "error");
          return;
        }
        if (record.nativeSessionId && !record.audioUrl) {
          record.audioUrl = `/api/native-recordings/${encodeURIComponent(record.nativeSessionId)}/audio`;
        }
        // Keep IndexedDB synchronized with any auto-upgraded disk result
        if (record.id) {
          await saveMeeting(record);
        }
        void refreshEngineStatus();
        renderMeetingView(record);
        $("historyModal").classList.add("hidden");
        setStatus(`已加载会议纪要「${record.title}」。`, "info");
      };

      const titleArea = row.firstElementChild as HTMLElement | null;
      if (titleArea) {
        titleArea.style.cursor = "pointer";
        titleArea.title = "点击直接查看纪要详情";
        titleArea.addEventListener("click", () => {
          void openDetail();
        });
      }
      row.querySelector(".open-btn")?.addEventListener("click", () => {
        void openDetail();
      });

      row.querySelector(".retrans-btn")?.addEventListener("click", () => {
        if (!entry.sessionId) return;
        if (
          !window.confirm(
            `确定要重新转写「${entry.title}」吗？\n\n重新转写会覆盖当前逐字稿与纪要（过程支持随时暂停或取消）。`
          )
        ) {
          return;
        }
        $("historyModal").classList.add("hidden");
        processedNativeSessions.delete(entry.sessionId);
        resetLiveAccumState(null);
        clearWorkspaceView("processing");
        ($("meetingTitle") as HTMLInputElement).value = entry.title;
        ($("captureMode") as HTMLSelectElement).value = entry.mode;
        void processAndSaveNativeResult({
          sessionId: entry.sessionId,
          durationSec: entry.durationSec,
          title: entry.title,
          mode: entry.mode,
        });
      });

      row.querySelector(".del-btn")?.addEventListener("click", async () => {
        if (entry.idbRecord) {
          await deleteMeeting(entry.idbRecord.id);
        }
        if (entry.sessionId && entry.hasDiskResult) {
          await deleteNativeRecordingResult(settings.localServerUrl, entry.sessionId);
        }
        await refreshHistoryBadge();
        await openHistoryModal();
      });
      list.appendChild(row);
    }
  }

  if (untranscribedNative.length > 0) {
    const hr = document.createElement("hr");
    hr.className = "divider";
    list.appendChild(hr);

    const rawTitle = document.createElement("h4");
    rawTitle.textContent = `未转写的录音 · ${untranscribedNative.length}`;
    list.appendChild(rawTitle);

    for (const rec of untranscribedNative) {
      const row = document.createElement("div");
      row.className = "list-row";
      const trackLabel =
        rec.hasMic && rec.hasRemote
          ? "我 + 会议"
          : rec.hasMic
          ? "仅麦克风"
          : "仅会议声音";
      row.innerHTML = `
        <div>
          <div class="list-row-title">${escapeHtml(rec.title)}</div>
          <div class="list-row-sub">${escapeHtml(rec.recordedAt)} · 时长 ${formatMmSs(
        rec.durationSec
      )} · ${trackLabel}</div>
        </div>
        <div class="banner-actions">
          <button type="button" class="sm-ghost-btn listen-raw-btn">试听</button>
          <button type="button" class="sm-primary-btn start-trans-btn">生成纪要</button>
        </div>
      `;
      row.querySelector(".listen-raw-btn")?.addEventListener("click", () => {
        $("historyModal").classList.add("hidden");
        bindAudioPlayer(undefined, `/api/native-recordings/${encodeURIComponent(rec.sessionId)}/audio`);
        const audio = $<HTMLAudioElement>("audioPlayer");
        audio.play().catch(() => {});
        setStatus(`🎧 正在试听未转写原始录音「${rec.title}」（可在历史记录中点「开始转写」生成纪要）。`, "info");
      });
      row.querySelector(".start-trans-btn")?.addEventListener("click", () => {
        $("historyModal").classList.add("hidden");
        processedNativeSessions.delete(rec.sessionId);
        resetLiveAccumState(null);
        clearWorkspaceView("processing");
        ($("meetingTitle") as HTMLInputElement).value = rec.title;
        ($("captureMode") as HTMLSelectElement).value = rec.mode;
        void processAndSaveNativeResult({
          sessionId: rec.sessionId,
          durationSec: rec.durationSec,
          title: rec.title,
          mode: rec.mode,
        });
      });
      list.appendChild(row);
    }
  }
}

async function openVoiceprintsModal(): Promise<void> {
  const list = $("voiceprintList");
  list.innerHTML = `<p class="modal-hint">加载中...</p>`;
  $("voiceprintModal").classList.remove("hidden");

  try {
    const items = await fetchVoiceprints(settings.localServerUrl);
    list.innerHTML = "";
    if (!items.length) {
      list.innerHTML = `<p class="modal-hint">声纹库还是空的。在纪要里点击发言人名字命名一次，就会自动记住 TA 的声音。</p>`;
      return;
    }
    for (const vp of items) {
      const row = document.createElement("div");
      row.className = "list-row";
      const isCampp = vp.model === "campplus-192" || vp.embeddingDim === 192;
      const modelBadge = isCampp
        ? `<span class="vp-model-tag">已校准</span>`
        : `<span class="vp-model-tag legacy">待重新校准</span>`;
      row.innerHTML = `
        <div>
          <div class="list-row-title">${escapeHtml(vp.name)}${modelBadge}</div>
          <div class="list-row-sub">累计校准样本 ${vp.samplesCount} 次 · 更新于 ${
        vp.updatedAt ? vp.updatedAt.slice(0, 16).replace("T", " ") : "刚刚"
      }</div>
        </div>
        <button type="button" class="sm-ghost-btn">删除</button>
      `;
      row.querySelector("button")?.addEventListener("click", async () => {
        await deleteVoiceprint(settings.localServerUrl, vp.id);
        await refreshEngineStatus();
        await openVoiceprintsModal();
      });
      list.appendChild(row);
    }
  } catch {
    list.innerHTML = `<p class="modal-hint">无法连接本地引擎 (${escapeHtml(
      settings.localServerUrl
    )})，请先启动本地服务。</p>`;
  }
}

function renderLocalEngineGuide(state: NativeLocalEngineState): void {
  const prevRunning = latestLocalEngineState?.engineRunning ?? false;
  latestLocalEngineState = state;
  const card = $("whisperGuideCard");
  const stepRuntime = $("wgStepRuntime");
  const stepModel = $("wgStepModel");
  const msgEl = $("whisperGuideMsg");
  const track = $("whisperProgressTrack");
  const fill = $("whisperProgressFill");
  const btn = $("btnInstallWhisper") as HTMLButtonElement;

  const clearWakeGrace = () => {
    if (localEngineWakeGraceTimer !== null) {
      window.clearTimeout(localEngineWakeGraceTimer);
      localEngineWakeGraceTimer = null;
    }
  };

  const allReady = state.runtimeInstalled && state.engineRunning && state.modelCached && !state.installing;
  if (allReady) {
    clearWakeGrace();
    localEngineWakeGraceExpired = false;
    card.classList.add("hidden");
    if (!prevRunning) {
      void refreshEngineStatus();
      void refreshHistoryBadge();
    }
    return;
  }

  // Hide guide if user explicitly opted into Cloud ASR and isn't installing local Whisper
  if (settings?.engineMode === "cloud" && settings?.cloudAsr?.apiKey && !state.installing) {
    clearWakeGrace();
    card.classList.add("hidden");
    return;
  }

  // Runtime & Whisper model are both already installed locally, and the Mac app is silently
  // waking up the background engine (~1-2s on launch). Suppress the banner during a short
  // grace window so the UI never flashes and jumps vertically every time the app opens.
  const isSilentStartupWake =
    state.runtimeInstalled &&
    state.modelCached &&
    !state.engineRunning &&
    !state.installing &&
    !state.error;
  if (isSilentStartupWake && !localEngineWakeGraceExpired) {
    card.classList.add("hidden");
    if (localEngineWakeGraceTimer === null) {
      localEngineWakeGraceTimer = window.setTimeout(() => {
        localEngineWakeGraceTimer = null;
        localEngineWakeGraceExpired = true;
        if (latestLocalEngineState && !latestLocalEngineState.engineRunning) {
          renderLocalEngineGuide(latestLocalEngineState);
        }
      }, 10_000);
    }
    return;
  }

  clearWakeGrace();
  card.classList.remove("hidden");
  stepRuntime.textContent = state.runtimeInstalled
    ? state.engineRunning
      ? "① 本地引擎环境：✅ 已运行"
      : "① 本地引擎环境：✅ 已安装"
    : "① 本地引擎环境：待配置（约 1 分钟）";
  stepRuntime.classList.toggle("ready", state.runtimeInstalled);

  const isWin = getNativePlatform() === "win32";
  stepModel.textContent = state.modelCached
    ? "② Whisper 语音模型：✅ 已就绪"
    : isWin
    ? "② Whisper 语音模型（约 490 MB）：待下载"
    : "② Whisper Turbo 语音模型（约 1.6 GB）：待下载";
  stepModel.classList.toggle("ready", state.modelCached);

  if (state.installing) {
    track.classList.remove("hidden");
    fill.style.width = `${Math.max(4, Math.min(100, state.percent || 5))}%`;
    msgEl.textContent = state.message || "正在安装本机免费 Whisper 语音引擎，请稍候...";
    btn.disabled = true;
    btn.textContent = `⏳ 正在安装 (${state.percent || 0}%)...`;
  } else if (state.error) {
    track.classList.add("hidden");
    msgEl.textContent = `⚠️ ${state.error}`;
    btn.disabled = false;
    btn.textContent = "🔄 重试安装本机 Whisper";
    const errCode = classifySafeErrorCode(state.error);
    if (lastBootstrapErrorKey !== `${errCode}:${state.runtimeInstalled}:${state.modelCached}`) {
      lastBootstrapErrorKey = `${errCode}:${state.runtimeInstalled}:${state.modelCached}`;
      telemetry.track(
        "bootstrap_failed",
        {
          stage: "bootstrap",
          error_code: errCode,
          has_local_engine: state.runtimeInstalled,
          model_cached: state.modelCached,
        },
        true
      );
    }
  } else {
    track.classList.add("hidden");
    if (state.runtimeInstalled && !state.modelCached) {
      msgEl.textContent = "本地引擎已就绪，点击右侧按钮一键预下载 Whisper 语音模型（国内加速镜像，下完永久免费离线可用）。";
      btn.textContent = isWin ? "⬇️ 一键下载 Whisper 模型 (约 490 MB)" : "⬇️ 一键下载 Whisper 模型 (1.6 GB)";
    } else if (state.runtimeInstalled && !state.engineRunning) {
      msgEl.textContent = "本机免费 Whisper 已安装，点击右侧按钮即可立即唤醒本地引擎。";
      btn.textContent = "▶ 启动本机免费 Whisper";
    } else {
      msgEl.textContent =
        "当前已可直接开始双轨录音；点右侧按钮即可一键自动配置本机免费 Whisper 语音转写（国内镜像加速，仅首次需要）。";
      btn.textContent = "⬇️ 一键安装本机免费 Whisper";
    }
    btn.disabled = false;
  }

  if (state.engineRunning !== prevRunning) {
    void refreshEngineStatus();
    void refreshHistoryBadge();
  }
}

function isAppBusyWithMeeting(): boolean {
  const progressVisible = !$("progressPanel").classList.contains("hidden");
  return isRecording || isProcessingNativeStop || progressVisible;
}

function openUpdateRestartModal(state: NativeUpdateState): void {
  const ver = state.readyVersion || state.latestVersion || "";
  $("updateRestartTitle").textContent = ver ? `新版本 v${ver} 已更新完成` : "新版本已更新完成";
  $("updateRestartDesc").textContent =
    "新版本已在后台静默下载并完成安全校验。点击「确认并立即重启」将立刻应用更新（约 2 秒，您的录音、声纹与配置均完整保留）。";
  const notesEl = $("updateRestartNotes");
  const notes = (state.notes || "").trim();
  if (notes) {
    notesEl.textContent = notes;
    notesEl.classList.remove("hidden");
  } else {
    notesEl.classList.add("hidden");
  }
  $("updateRestartModal").classList.remove("hidden");
}

function maybeShowPendingRestartPrompt(): void {
  if (!pendingRestartPromptState) return;
  if (isAppBusyWithMeeting()) return;
  const st = pendingRestartPromptState;
  pendingRestartPromptState = null;
  const readyVer = st.readyVersion || st.latestVersion || "";
  if (st.phase === "ready_to_restart" && readyVer && restartModalPromptedVersion !== readyVer) {
    restartModalPromptedVersion = readyVer;
    openUpdateRestartModal(st);
  }
}

function renderNativeUpdateUi(state: NativeUpdateState): void {
  latestUpdateState = state;
  const btn = $("btnCheckUpdate");
  const banner = $("updateBanner");
  const textEl = $("updateBannerText");
  const notesEl = $("updateBannerNotes");
  const trackEl = $("updateProgressTrack");
  const fillEl = $("updateProgressFill");
  const installBtn = $("btnInstallUpdate") as HTMLButtonElement;
  const enableAutoBtn = $("btnEnableAutoUpdate") as HTMLButtonElement;
  const dismissBtn = $("btnDismissUpdate");
  const autoChk = document.getElementById("cfgAutoUpdateEnabled") as HTMLInputElement | null;

  if (autoChk && typeof state.autoUpdateEnabled === "boolean") {
    autoChk.checked = state.autoUpdateEnabled;
  }

  btn.classList.remove("hidden", "update-ready");
  if (state.phase === "ready_to_restart") {
    const ver = state.readyVersion || state.latestVersion || "";
    btn.textContent = `✨ 重启更新 v${ver}`;
    btn.classList.add("update-ready");
  } else if (state.phase === "available" && state.latestVersion) {
    btn.textContent = `⬆️ 新版本 v${state.latestVersion}`;
    btn.classList.add("update-ready");
  } else if (state.phase === "checking") {
    btn.textContent = "🔄 检查中...";
  } else if (state.phase === "downloading") {
    btn.textContent = `⬇️ 下载 ${state.downloadProgress}%`;
    btn.classList.add("update-ready");
  } else if (state.phase === "verifying" || state.phase === "installing") {
    btn.textContent = "⚙️ 正在升级...";
    btn.classList.add("update-ready");
  } else {
    btn.textContent = "检查更新";
  }
  const verEl = document.getElementById("cfgAppVersionText");
  if (verEl && state.currentVersion) verEl.textContent = `v${state.currentVersion}`;

  if (state.phase === "ready_to_restart") {
    manualUpdateInFlight = false;
    const readyVer = state.readyVersion || state.latestVersion || "";
    if (readyVer && restartModalPromptedVersion !== readyVer) {
      if (isAppBusyWithMeeting()) {
        pendingRestartPromptState = state;
      } else {
        restartModalPromptedVersion = readyVer;
        openUpdateRestartModal(state);
      }
    }
  } else if (state.phase === "error" || state.phase === "up_to_date") {
    manualUpdateInFlight = false;
  }

  const isSilentAutoBackground =
    Boolean(state.autoUpdateEnabled) &&
    !manualUpdateInFlight &&
    (state.phase === "downloading" || state.phase === "verifying");

  const activeTransfer =
    state.phase === "downloading" || state.phase === "verifying" || state.phase === "installing";

  const targetVer = state.readyVersion || state.latestVersion || "";
  const shouldShowBanner =
    state.phase === "installing" ||
    (activeTransfer && !isSilentAutoBackground) ||
    (state.phase === "ready_to_restart" && targetVer !== updateBannerDismissedVersion) ||
    (state.phase === "available" && !state.autoUpdateEnabled && targetVer !== updateBannerDismissedVersion);

  if (!shouldShowBanner) {
    banner.classList.add("hidden");
    return;
  }

  banner.classList.remove("hidden");
  if (state.phase === "ready_to_restart") {
    textEl.textContent = state.message || `新版本 v${targetVer} 已更新完成，确认后立即重启生效`;
  } else {
    textEl.textContent = state.message || `发现新版本 v${targetVer}`;
  }

  const notes = (state.notes || "").trim();
  if (notes && (state.phase === "available" || state.phase === "ready_to_restart")) {
    notesEl.textContent = notes;
    notesEl.classList.remove("hidden");
  } else {
    notesEl.classList.add("hidden");
  }

  trackEl.classList.toggle("hidden", !activeTransfer);
  fillEl.style.width = `${Math.max(0, Math.min(100, state.downloadProgress || 0))}%`;
  installBtn.textContent = state.phase === "ready_to_restart" ? "确认并立即重启" : "更新并重启";
  installBtn.classList.toggle("hidden", activeTransfer);
  installBtn.disabled = activeTransfer;
  enableAutoBtn.classList.toggle(
    "hidden",
    activeTransfer || state.phase !== "available" || Boolean(state.autoUpdateEnabled)
  );
  dismissBtn.classList.toggle("hidden", activeTransfer);
}

type ThemePref = "system" | "dark" | "light";

function getThemePref(): ThemePref {
  try {
    const q = new URLSearchParams(window.location.search).get("theme");
    const v = q || localStorage.getItem("ms_theme");
    return v === "dark" || v === "light" ? v : "system";
  } catch {
    return "system";
  }
}

function applyAppearance(): void {
  const pref = getThemePref();
  const dark = pref === "dark" || (pref === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  let accent = "emerald";
  try {
    accent = new URLSearchParams(window.location.search).get("accent") || localStorage.getItem("ms_accent") || "emerald";
  } catch {
    // ignore
  }
  document.documentElement.dataset.accent = accent;
}

function syncAppearanceControls(): void {
  const pref = getThemePref();
  document.querySelectorAll<HTMLInputElement>('input[name="msTheme"]').forEach((r) => {
    r.checked = r.value === pref;
  });
  const accent = document.documentElement.dataset.accent || "emerald";
  document.querySelectorAll<HTMLElement>(".swatch").forEach((s) => {
    s.classList.toggle("active", s.dataset.accent === accent);
  });
}

function setupAppearanceControls(): void {
  applyAppearance();
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (getThemePref() === "system") applyAppearance();
  });
  document.querySelectorAll<HTMLInputElement>('input[name="msTheme"]').forEach((r) => {
    r.addEventListener("change", () => {
      if (!r.checked) return;
      try {
        localStorage.setItem("ms_theme", r.value);
      } catch {
        // ignore
      }
      applyAppearance();
    });
  });
  document.querySelectorAll<HTMLElement>(".swatch").forEach((s) => {
    s.addEventListener("click", () => {
      try {
        localStorage.setItem("ms_accent", s.dataset.accent || "emerald");
      } catch {
        // ignore
      }
      applyAppearance();
      syncAppearanceControls();
    });
  });
  syncAppearanceControls();
}

const SETTINGS_TAB_TITLES: Record<string, string> = {
  general: "通用",
  record: "录音",
  ai: "AI 纪要",
  asr: "语音识别",
  about: "关于",
};

function switchSettingsTab(tab: string): void {
  const key = SETTINGS_TAB_TITLES[tab] ? tab : "general";
  document.querySelectorAll<HTMLElement>(".settings-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === key);
  });
  document.querySelectorAll<HTMLElement>(".settings-pane").forEach((p) => {
    p.classList.toggle("active", p.dataset.pane === key);
  });
  $("settingsPaneTitle").textContent = SETTINGS_TAB_TITLES[key];
}

function setupRecordPrefs(): void {
  const cm = $("captureMode") as HTMLSelectElement;
  const es = $("expectedSpeakers") as HTMLSelectElement;
  try {
    const savedMode = localStorage.getItem("ms_capture_mode");
    if (savedMode && ["dual", "system_only", "mic_only"].includes(savedMode)) cm.value = savedMode;
    const savedSp = localStorage.getItem("ms_expected_speakers");
    if (savedSp !== null) es.value = savedSp;
  } catch {
    // ignore
  }
  cm.addEventListener("change", () => {
    try {
      localStorage.setItem("ms_capture_mode", cm.value);
    } catch {
      // ignore
    }
  });
  es.addEventListener("change", () => {
    try {
      localStorage.setItem("ms_expected_speakers", es.value);
    } catch {
      // ignore
    }
  });
}

function setupChromeInteractions(): void {
  // Close dropdown menus on outside click or after choosing an item
  document.addEventListener("click", (e) => {
    const target = e.target as HTMLElement;
    document.querySelectorAll<HTMLDetailsElement>("details.menu[open]").forEach((d) => {
      if (!d.contains(target) || target.closest(".menu-item")) d.open = false;
    });
  });
  // Click backdrop to close modals
  document.querySelectorAll<HTMLElement>(".modal").forEach((modal) => {
    modal.addEventListener("mousedown", (e) => {
      if (e.target === modal) {
        if (modal.id === "renameModal") stopRenameAudition();
        modal.classList.add("hidden");
      }
    });
  });
  // Esc closes the top-most modal / menus
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    document.querySelectorAll<HTMLDetailsElement>("details.menu[open]").forEach((d) => (d.open = false));
    const open = Array.from(document.querySelectorAll<HTMLElement>(".modal:not(.hidden)"));
    const top = open[open.length - 1];
    if (top) {
      if (top.id === "renameModal") stopRenameAudition();
      top.classList.add("hidden");
    }
  });
  document.querySelectorAll<HTMLElement>(".settings-tab").forEach((b) => {
    b.addEventListener("click", () => switchSettingsTab(b.dataset.tab || "general"));
  });
  $("btnWelcomeHistory").addEventListener("click", () => {
    void openHistoryModal();
  });
}

function openSettingsModal(tab?: unknown): void {
  ($("cfgServerUrl") as HTMLInputElement).value = settings.localServerUrl;
  ($("cfgEngineMode") as HTMLSelectElement).value = settings.engineMode;
  ($("cfgMyName") as HTMLInputElement).value = settings.myName;
  ($("cfgLanguage") as HTMLSelectElement).value = settings.language;
  ($("cfgLiveTranscribe") as HTMLInputElement).checked = settings.liveTranscribeEnabled;
  ($("cfgTelemetryEnabled") as HTMLInputElement).checked = settings.telemetryEnabled !== false;
  const llmBaseEl = $("cfgLlmBase") as HTMLInputElement;
  const llmKeyEl = $("cfgLlmKey") as HTMLInputElement;
  const llmModelEl = $("cfgLlmModel") as HTMLInputElement;
  llmBaseEl.value = settings.llm.apiBase || lastServerHealth?.llmApiBase || "";
  llmKeyEl.value = settings.llm.apiKey;
  llmModelEl.value = settings.llm.model || lastServerHealth?.llmModel || "deepseek-chat";
  if (!settings.llm.apiKey && lastServerHealth?.llmConfigured) {
    const mask = lastServerHealth.llmMaskedKey ? ` (${lastServerHealth.llmMaskedKey})` : "";
    llmKeyEl.placeholder = `已由本机安全配置启用 ${lastServerHealth.llmModel || "DeepSeek"}${mask}，留空即默认使用`;
  } else {
    llmKeyEl.placeholder = "sk-...（填好后点「重新分析」立即可用）";
  }
  ($("cfgAsrBase") as HTMLInputElement).value = settings.cloudAsr.apiBase;
  ($("cfgAsrKey") as HTMLInputElement).value = settings.cloudAsr.apiKey;
  ($("cfgAsrModel") as HTMLInputElement).value = settings.cloudAsr.model;
  if (isNativeMacApp()) {
    void refreshNativeAudioInputs();
    $("nativeUpdateSettingsBlock").classList.remove("hidden");
    $("cfgAppVersionText").textContent = `v${latestUpdateState?.currentVersion || "0.3.0"}`;
    ($("cfgAutoUpdateEnabled") as HTMLInputElement).checked = Boolean(latestUpdateState?.autoUpdateEnabled);
    const curFeed = latestUpdateState?.feedUrl || "";
    const isOfficialFeed =
      !curFeed ||
      curFeed === "https://spacebit.cn/meeting-scribe/releases/latest.json" ||
      curFeed === "https://spacebit.cn/meeting-scribe/releases/latest-win.json";
    ($("cfgUpdateFeedUrl") as HTMLInputElement).value = isOfficialFeed ? "" : curFeed;
    if (!latestUpdateState) {
      void nativeGetStatus()
        .then((st) => {
          if (st.updateState) renderNativeUpdateUi(st.updateState);
        })
        .catch(() => {
          // Ignore if host is unavailable
        });
    }
  }
  switchSettingsTab(typeof tab === "string" ? tab : "general");
  syncAppearanceControls();
  $("settingsModal").classList.remove("hidden");
}

async function handleSaveSettings(): Promise<void> {
  settings = {
    localServerUrl: ($("cfgServerUrl") as HTMLInputElement).value.trim() || "http://127.0.0.1:8765",
    engineMode: ($("cfgEngineMode") as HTMLSelectElement).value as AppSettings["engineMode"],
    myName: ($("cfgMyName") as HTMLInputElement).value.trim() || "我",
    language: ($("cfgLanguage") as HTMLSelectElement).value,
    liveTranscribeEnabled: ($("cfgLiveTranscribe") as HTMLInputElement).checked,
    telemetryEnabled: ($("cfgTelemetryEnabled") as HTMLInputElement).checked,
    llm: {
      apiBase: ($("cfgLlmBase") as HTMLInputElement).value.trim(),
      apiKey: ($("cfgLlmKey") as HTMLInputElement).value.trim(),
      model: ($("cfgLlmModel") as HTMLInputElement).value.trim() || "deepseek-chat",
    },
    cloudAsr: (() => {
      const apiBase = ($("cfgAsrBase") as HTMLInputElement).value.trim();
      const apiKey = ($("cfgAsrKey") as HTMLInputElement).value.trim();
      const fallbackModel = apiBase.toLowerCase().includes("generativelanguage.googleapis.com")
        ? "gemini-2.5-flash"
        : "FunAudioLLM/SenseVoiceSmall";
      const model = ($("cfgAsrModel") as HTMLInputElement).value.trim() || fallbackModel;
      return { apiBase, apiKey, model };
    })(),
  };
  await saveSettings(settings);
  telemetry.configure({ enabled: settings.telemetryEnabled !== false });
  ($("liveModeChk") as HTMLInputElement).checked = settings.liveTranscribeEnabled;
  if (isNativeMacApp()) {
    const customFeed = ($("cfgUpdateFeedUrl") as HTMLInputElement).value.trim();
    try {
      const upd = await nativeSetUpdateFeedUrl(customFeed);
      renderNativeUpdateUi(upd);
    } catch {
      // Ignore if older host
    }
  }
  if (isNativeMacApp() && nativeSessionId) {
    if (!settings.liveTranscribeEnabled) {
      stopNativeLivePolling();
    } else if (nativeLiveTimer === null) {
      startNativeLivePolling(nativeSessionId);
    }
  }
  $("settingsModal").classList.add("hidden");
  await refreshEngineStatus();
  const hasLlm = Boolean(
    settings.llm.apiKey.trim() ||
      settings.llm.apiBase.includes("127.0.0.1") ||
      settings.llm.apiBase.includes("localhost")
  );
  if (currentMeeting && hasLlm) {
    setStatus("设置已保存！点击右侧「✨ 重新分析」即可立即用大模型重新提炼当前会议纪要。", "success");
  } else {
    setStatus("设置已保存。", "success");
  }
}

async function checkDraftRecovery(): Promise<void> {
  const draft: RecordingDraft | undefined = await getLatestRecordingDraft();
  if (!draft || (!draft.mixedChunks.length && !draft.remoteChunks.length && !draft.micChunks.length)) {
    return;
  }
  $("recoveryTitle").textContent = draft.title;
  $("recoveryBanner").classList.remove("hidden");

  $("btnRecoverDraft").onclick = async () => {
    $("recoveryBanner").classList.add("hidden");
    const micBlob = draft.micChunks.length ? new Blob(draft.micChunks, { type: "audio/webm" }) : undefined;
    const remoteBlob = draft.remoteChunks.length
      ? new Blob(draft.remoteChunks, { type: "audio/webm" })
      : undefined;
    const singleBlob = draft.mixedChunks.length
      ? new Blob(draft.mixedChunks, { type: "audio/webm" })
      : undefined;
    await deleteRecordingDraft(draft.id);
    await runProcessingPipeline({
      title: draft.title,
      mode: draft.mode,
      micBlob,
      remoteBlob,
      singleBlob,
      durationSec: 0,
    });
  };

  $("btnDiscardDraft").onclick = async () => {
    await deleteRecordingDraft(draft.id);
    $("recoveryBanner").classList.add("hidden");
  };
}

async function initStudio(): Promise<void> {
  setupAppearanceControls();
  setupChromeInteractions();
  setupRecordPrefs();
  setupFeedbackBarControls();
  try {
    const cachedCount = localStorage.getItem("ms_history_count");
    if (cachedCount !== null) {
      $("historyCount").textContent = cachedCount;
    }
  } catch {
    // ignore
  }
  const params = new URLSearchParams(window.location.search);
  const queryTitle = params.get("title");
  const queryMode = params.get("mode") as CaptureMode | null;
  ($("meetingTitle") as HTMLInputElement).value = queryTitle || defaultMeetingTitle();
  if (queryMode && ["dual", "system_only", "mic_only"].includes(queryMode)) {
    ($("captureMode") as HTMLSelectElement).value = queryMode;
  }

  settings = await loadSettings();
  const detectPlatform = (): TelemetryPlatform => {
    const p = getNativePlatform();
    if (p === "darwin") return "macos";
    if (p === "win32") return "windows";
    if (typeof chrome !== "undefined" && Boolean((chrome.runtime as { id?: string } | undefined)?.id)) {
      return "chrome";
    }
    return "web";
  };
  const isDevSession = (() => {
    try {
      return (
        params.get("dev") === "1" ||
        localStorage.getItem("ms_telemetry_dev") === "1"
      );
    } catch {
      return false;
    }
  })();
  telemetry.configure({
    enabled: settings.telemetryEnabled !== false,
    platform: detectPlatform(),
    isDev: isDevSession,
  });
  ($("cfgTelemetryEnabled") as HTMLInputElement).checked = settings.telemetryEnabled !== false;
  $("cfgTelemetryEnabled").addEventListener("change", async (e) => {
    settings.telemetryEnabled = (e.target as HTMLInputElement).checked;
    telemetry.configure({ enabled: settings.telemetryEnabled });
    await saveSettings(settings);
  });
  ($("liveModeChk") as HTMLInputElement).checked = settings.liveTranscribeEnabled;
  $("liveModeChk").addEventListener("change", async (e) => {
    settings.liveTranscribeEnabled = (e.target as HTMLInputElement).checked;
    await saveSettings(settings);
    if (isNativeMacApp() && nativeSessionId) {
      if (settings.liveTranscribeEnabled) {
        startNativeLivePolling(nativeSessionId);
        setStatus("⚡ 已开启边录边转：将在说话停顿处实时上屏，散会后秒出纪要。", "success");
      } else {
        stopNativeLivePolling();
        setStatus("已切换为「会后统一转写」省电模式。", "info");
      }
    }
  });
  await refreshEngineStatus();
  await refreshHistoryBadge();
  await checkDraftRecovery();

  $("btnStart").addEventListener("click", () => void startRecording("manual"));
  $("btnQuickStartTm").addEventListener("click", () => void startRecording("quick_banner"));
  $("btnPause").addEventListener("click", async () => {
    if (isNativeMacApp() && nativeSessionId) {
      if (isPaused) {
        await nativeResumeRecording();
        updateRecordingUiState(true, false);
      } else {
        await nativePauseRecording();
        updateRecordingUiState(true, true);
      }
      return;
    }
    if (!recorder) return;
    if (isPaused) {
      recorder.resume();
      updateRecordingUiState(true, false);
    } else {
      recorder.pause();
      updateRecordingUiState(true, true);
    }
  });
  $("btnStop").addEventListener("click", stopAndProcess);

  $("autoRecordChk").addEventListener("change", async (e) => {
    if (!isNativeMacApp()) return;
    const enabled = (e.target as HTMLInputElement).checked;
    try {
      await nativeSetAutoRecord(enabled);
      setStatus(
        enabled
          ? "⚡ 已开启：检测到腾讯会议通话时将自动双轨录音。"
          : "已关闭进腾讯会议自动开录。",
        "info"
      );
    } catch (err) {
      setStatus(`切换自动录音失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  });

  $("importFileInput").addEventListener("change", async (e) => {
    const file = (e.target as HTMLInputElement).files?.[0];
    if (!file) return;
    const titleInput = $("meetingTitle") as HTMLInputElement;
    if (!titleInput.value.trim() || (currentMeeting && titleInput.value.trim() === currentMeeting.title)) {
      titleInput.value = file.name.replace(/\.[^.]+$/, "");
    }
    const title = titleInput.value.trim() || file.name.replace(/\.[^.]+$/, "");
    const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;
    clearWorkspaceView("processing");
    await runProcessingPipeline({
      title,
      mode,
      singleBlob: file,
      durationSec: 0,
      isImport: true,
    });
    (e.target as HTMLInputElement).value = "";
  });

  $("searchTranscript").addEventListener("input", (e) => {
    searchQuery = (e.target as HTMLInputElement).value;
    renderTranscript();
  });

  $("btnRefreshMicDevices").addEventListener("click", () => {
    void refreshNativeAudioInputs();
  });
  $("micDeviceSelect").addEventListener("change", (e) => {
    void handleSelectAudioInput((e.target as HTMLSelectElement).value);
  });
  $("cfgMicDeviceSelect").addEventListener("change", (e) => {
    void handleSelectAudioInput((e.target as HTMLSelectElement).value);
  });
  $("btnDismissMicAlert").addEventListener("click", () => {
    micAlertDismissedForSession = true;
    hideMicLowAlert();
  });
  $("btnRefreshEngine").addEventListener("click", refreshEngineStatus);
  $("btnCheckUpdate").addEventListener("click", async () => {
    if (!isNativeMacApp()) return;
    if (latestUpdateState?.phase === "ready_to_restart") {
      openUpdateRestartModal(latestUpdateState);
      return;
    }
    if (latestUpdateState?.phase === "available") {
      updateBannerDismissedVersion = null;
      renderNativeUpdateUi(latestUpdateState);
      return;
    }
    try {
      setStatus("正在检查应用更新...", "info");
      const snap = await nativeCheckForUpdates();
      updateBannerDismissedVersion = null;
      renderNativeUpdateUi(snap);
      if (snap.phase === "up_to_date") {
        setStatus(`✅ ${snap.message}`, "success");
      } else if (snap.phase === "ready_to_restart") {
        openUpdateRestartModal(snap);
      } else if (snap.phase === "available") {
        setStatus(
          snap.autoUpdateEnabled
            ? `⬇️ 发现新版本 v${snap.latestVersion || ""}，正在后台静默下载准备中...`
            : `🆕 ${snap.message}，点击上方「更新并重启」即可自动升级。`,
          "success"
        );
      } else if (snap.phase === "error") {
        setStatus(`⚠️ ${snap.message}`, "error");
      }
    } catch (err) {
      setStatus(`检查更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  });
  $("btnInstallUpdate").addEventListener("click", async () => {
    if (!isNativeMacApp()) return;
    try {
      if (latestUpdateState?.phase === "ready_to_restart") {
        await nativeApplyStagedUpdate();
      } else {
        manualUpdateInFlight = true;
        await nativeInstallUpdate();
      }
    } catch (err) {
      manualUpdateInFlight = false;
      setStatus(`启动更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  });
  $("btnEnableAutoUpdate").addEventListener("click", () => {
    $("autoUpdateConsentModal").classList.remove("hidden");
  });
  $("cfgAutoUpdateEnabled").addEventListener("change", async (e) => {
    const chk = e.target as HTMLInputElement;
    if (!isNativeMacApp()) {
      chk.checked = false;
      return;
    }
    if (chk.checked) {
      // Require explicit first-time consent confirmation before enabling silent auto-updates
      chk.checked = false;
      $("autoUpdateConsentModal").classList.remove("hidden");
      return;
    }
    try {
      const snap = await nativeSetAutoUpdate(false);
      renderNativeUpdateUi(snap);
      setStatus("已关闭自动静默更新（仍会每 2 小时提醒新版本）。", "info");
    } catch (err) {
      chk.checked = Boolean(latestUpdateState?.autoUpdateEnabled);
      setStatus(`切换自动更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  });
  $("btnCancelAutoUpdateConsent").addEventListener("click", () => {
    $("autoUpdateConsentModal").classList.add("hidden");
  });
  $("btnConfirmAutoUpdateConsent").addEventListener("click", async () => {
    $("autoUpdateConsentModal").classList.add("hidden");
    if (!isNativeMacApp()) return;
    try {
      const snap = await nativeSetAutoUpdate(true);
      renderNativeUpdateUi(snap);
      setStatus(
        snap.phase === "available" || snap.phase === "downloading"
          ? "✅ 已开启自动静默更新！正在后台静默下载新版本，完成后将提醒您确认重启。"
          : "✅ 已开启自动静默更新：此后每 2 小时自动检测并在后台静默更新，就绪后仅提醒确认重启。",
        "success"
      );
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setStatus(
        msg.includes("未知的原生操作")
          ? "当前为旧版桌面端壳，请先点「更新并重启」升级一次即可启用自动静默更新。"
          : `开启自动更新失败：${msg}`,
        "error"
      );
    }
  });
  $("btnDeferRestartUpdate").addEventListener("click", () => {
    $("updateRestartModal").classList.add("hidden");
    setStatus("已保留更新包，随时可点击顶部横幅或菜单栏「确认并立即重启」生效。", "info");
  });
  $("btnConfirmRestartUpdate").addEventListener("click", async () => {
    $("updateRestartModal").classList.add("hidden");
    if (!isNativeMacApp()) return;
    try {
      await nativeApplyStagedUpdate();
    } catch (err) {
      setStatus(`重启应用更新失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  });
  $("btnDismissUpdate").addEventListener("click", () => {
    const ver = latestUpdateState?.readyVersion || latestUpdateState?.latestVersion;
    if (ver) {
      updateBannerDismissedVersion = ver;
    }
    $("updateBanner").classList.add("hidden");
  });
  $("btnInstallWhisper").addEventListener("click", async () => {
    if (!isNativeMacApp()) return;
    try {
      const snap = await nativeInstallLocalEngine(true);
      renderLocalEngineGuide(snap);
    } catch (err) {
      setStatus(`启动本机 Whisper 安装失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  });
  $("btnOpenCloudAsrCfg").addEventListener("click", () => openSettingsModal("asr"));
  $("btnHistory").addEventListener("click", openHistoryModal);
  $("btnVoiceprints").addEventListener("click", openVoiceprintsModal);
  $("btnSettings").addEventListener("click", () => openSettingsModal("general"));
  $("btnSaveSettings").addEventListener("click", handleSaveSettings);
  $("btnConfirmRename").addEventListener("click", () => {
    void confirmRename(false);
  });
  $("btnConfirmRenameNext").addEventListener("click", () => {
    void confirmRename(true);
  });
  $("btnStartVoiceMatch").addEventListener("click", () => {
    const first = getUnidentifiedSpeakers(currentMeeting)[0];
    if (first) void openRenameModal(first);
  });
  $("btnJobPause").addEventListener("click", async () => {
    if (!activeJobId) return;
    const btn = $("btnJobPause") as HTMLButtonElement;
    btn.disabled = true;
    try {
      const snap = activeJobPaused
        ? await resumeServerJob(settings.localServerUrl, activeJobId)
        : await pauseServerJob(settings.localServerUrl, activeJobId);
      if (snap) showProcessingProgress(snap);
    } finally {
      btn.disabled = false;
    }
  });
  $("btnJobCancel").addEventListener("click", async () => {
    if (!activeJobId) return;
    const btn = $("btnJobCancel") as HTMLButtonElement;
    btn.disabled = true;
    try {
      await cancelServerJob(settings.localServerUrl, activeJobId);
    } finally {
      btn.disabled = false;
    }
  });

  $("btnRediarize").addEventListener("click", async () => {
    if (!currentMeeting || !currentMeeting.nativeSessionId) return;
    const btn = $("btnRediarize") as HTMLButtonElement;
    const origLabel = btn.textContent || "🧬 重新声纹分人";
    btn.disabled = true;
    btn.textContent = "🧬 分人中...";
    setStatus("正在用 3D-Speaker CAM++ 深度声纹模型重新分离本场说话人（约 1 秒，不重转文字）...", "info");
    try {
      const expectedVal = ($("expectedSpeakers") as HTMLSelectElement).value;
      const expectedSpeakers = expectedVal ? Number(expectedVal) : null;
      const res = await rediarizeNativeMeeting({
        serverUrl: settings.localServerUrl,
        sessionId: currentMeeting.nativeSessionId,
        mode: currentMeeting.mode,
        expectedSpeakers,
        myName: settings.myName || "我",
        segments: currentMeeting.segments,
      });
      currentMeeting.segments = res.segments;
      currentMeeting.speakerStats = res.speakerStats;
      currentMeeting.speakerEmbeddings = res.speakerEmbeddings || {};
      currentMeeting.updatedAt = new Date().toISOString();
      activeSpeakerFilter = null;
      await persistCurrentMeeting(currentMeeting);
      renderSpeakerBar();
      renderTranscript();
      renderAnalysis();
      const speakerNames = Array.from(new Set(res.segments.map((s) => s.speaker)));
      setStatus(
        `✅ 已使用 ${res.diarizerModelLabel || "CAM++ 深度声纹"} 重新分人：共识别 ${speakerNames.length} 位说话人（${speakerNames.join("、")}）。`,
        "success"
      );
    } catch (err) {
      setStatus(`❌ 重新声纹分人失败：${err instanceof Error ? err.message : String(err)}`, "error");
    } finally {
      btn.textContent = origLabel;
      btn.disabled = false;
    }
  });

  $("btnReanalyze").addEventListener("click", async () => {
    if (!currentMeeting) return;
    setStatus("正在重新分析会议纪要...", "info");
    const t0 = Date.now();
    try {
      const res = await reanalyzeMeetingRemote(currentMeeting, settings);
      currentMeeting.speakerStats = res.speakerStats;
      currentMeeting.analysis = res.analysis;
      currentMeeting.updatedAt = new Date().toISOString();
      await persistCurrentMeeting(currentMeeting);
      renderAnalysis();
      telemetry.track("summary_generated", {
        provider: res.analysis.provider || "unknown",
        summary_elapsed_sec: (Date.now() - t0) / 1000,
        action_items_count: res.analysis.actionItems?.length ?? 0,
        decisions_count: res.analysis.keyDecisions?.length ?? 0,
      });
      setStatus("重新分析完成。", "success");
    } catch (err) {
      telemetry.track("summary_failed", {
        stage: "analyzing",
        error_code: classifySafeErrorCode(err),
      });
      setStatus(`重新分析失败：${err instanceof Error ? err.message : String(err)}`, "error");
    }
  });

  const exportToastEl = document.getElementById("exportToast");
  exportToastEl?.addEventListener("mouseenter", () => {
    exportToastHovering = true;
    if (exportToastHideTimer !== null) {
      window.clearTimeout(exportToastHideTimer);
      exportToastHideTimer = null;
    }
  });
  exportToastEl?.addEventListener("mouseleave", () => {
    exportToastHovering = false;
    if (!exportToastEl.classList.contains("hidden")) {
      scheduleExportToastDismiss(2800);
    }
  });
  document.getElementById("btnExportToastAction")?.addEventListener("click", () => {
    if (exportToastActionHandler) {
      exportToastActionHandler();
    }
  });
  document.getElementById("btnExportToastClose")?.addEventListener("click", () => {
    hideExportToast();
  });

  const presentExportSaved = (opts: {
    savedFilename: string;
    savedPath?: string;
    folderName?: string;
    revealed?: boolean;
    chromeDownloadId?: number;
  }) => {
    const plat = currentExportPlatform();
    const folderLabel = extractFolderLabelFromPath(opts.savedPath, opts.folderName);
    const canReveal = Boolean(opts.savedPath || typeof opts.chromeDownloadId === "number");
    const revealedSuffix = opts.revealed
      ? plat === "darwin"
        ? " · 已在 Finder 中打开"
        : " · 已打开所在文件夹"
      : "";
    const detail = opts.savedPath
      ? `已保存至「${folderLabel}」文件夹${revealedSuffix}`
      : `已保存至浏览器默认「${folderLabel}」文件夹`;

    showExportToast({
      kind: "success",
      title: `已导出：${opts.savedFilename}`,
      detail,
      actionLabel: canReveal ? getRevealButtonLabel(plat) : undefined,
      onAction: canReveal
        ? () => {
            void revealExportedTarget({
              path: opts.savedPath,
              chromeDownloadId: opts.chromeDownloadId,
            });
          }
        : undefined,
      durationMs: 7500,
    });
  };

  const saveTextExport = async (content: string, filename: string, mimeType: string) => {
    if (isNativeMacApp()) {
      try {
        const res = await nativeSaveFile({
          filename,
          textContent: content,
          directToDownloads: true,
          autoReveal: true,
        });
        if (!res.saved) {
          showExportToast({
            kind: "info",
            title: "已取消导出",
            detail: `未保存「${filename}」`,
            durationMs: 4200,
          });
          return;
        }
        let revealed = Boolean(res.revealed);
        if (!revealed && res.path && lastServerHealth?.status === "ok") {
          revealed = await localRevealFile(settings.localServerUrl, res.path);
        }
        presentExportSaved({
          savedFilename: res.filename || extractFilenameFromPath(res.path, filename),
          savedPath: res.path,
          folderName: res.folderName,
          revealed,
        });
      } catch (err) {
        showExportToast({
          kind: "error",
          title: "导出失败",
          detail: err instanceof Error ? err.message : String(err),
          durationMs: 8500,
        });
      }
      return;
    }

    try {
      const extDl = await triggerChromeExtensionDownload(content, filename, mimeType);
      if (extDl) {
        presentExportSaved({
          savedFilename: filename,
          folderName: "下载",
          chromeDownloadId: extDl.downloadId,
        });
        return;
      }
      triggerDownload(content, filename, mimeType);
      presentExportSaved({ savedFilename: filename, folderName: "下载" });
    } catch (err) {
      showExportToast({
        kind: "error",
        title: "导出失败",
        detail: err instanceof Error ? err.message : String(err),
        durationMs: 8500,
      });
    }
  };

  try {
    professionUi = await initProfessionUi({
      getMeeting: () => currentMeeting,
      getSettings: () => settings,
      persistMeeting: (meeting) => persistCurrentMeeting(meeting),
      setStatus,
      copyText: copyTextToClipboard,
      saveTextExport,
      isBusyRecording: () => isRecording || isProcessingNativeStop,
    });
  } catch (err) {
    console.warn("[profession] init failed", err);
  }

  $("btnDlMd").addEventListener("click", () => {
    if (!currentMeeting) return;
    telemetry.track("export_clicked", { format: "md" });
    saveTextExport(
      exportToMarkdown(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}_纪要逐字稿.md`,
      "text/markdown;charset=utf-8"
    );
  });

  $("btnDlTxt").addEventListener("click", () => {
    if (!currentMeeting) return;
    telemetry.track("export_clicked", { format: "txt" });
    saveTextExport(
      exportToTxt(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}_逐字稿.txt`,
      "text/plain;charset=utf-8"
    );
  });

  $("btnDlSrt").addEventListener("click", () => {
    if (!currentMeeting) return;
    telemetry.track("export_clicked", { format: "srt" });
    saveTextExport(
      exportToSrt(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}.srt`,
      "text/plain;charset=utf-8"
    );
  });

  $("btnDlJson").addEventListener("click", () => {
    if (!currentMeeting) return;
    telemetry.track("export_clicked", { format: "json" });
    saveTextExport(
      exportToJson(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}.json`,
      "application/json;charset=utf-8"
    );
  });

  $("btnCopyWechat").addEventListener("click", async () => {
    if (!currentMeeting) return;
    const text = exportSummaryForWechat(currentMeeting);
    const ok = await copyTextToClipboard(text);
    if (ok) {
      telemetry.track("export_clicked", { format: "wechat_summary" });
      const btn = $("btnCopyWechat") as HTMLButtonElement;
      const orig = btn.textContent || "💬 复制微信纪要";
      btn.textContent = "✅ 已复制微信纪要";
      window.setTimeout(() => {
        btn.textContent = orig;
      }, 2000);
      setStatus("✅ 已复制微信版纪要（摘要 + 决议 + 待办），可直接粘贴发到微信。", "success");
    } else {
      setStatus("复制失败，请手动选中复制。", "error");
    }
  });

  $("btnCopyMd").addEventListener("click", async () => {
    if (!currentMeeting) return;
    const ok = await copyTextToClipboard(exportToMarkdown(currentMeeting));
    if (ok) telemetry.track("export_clicked", { format: "copy_all" });
    setStatus(
      ok ? "已复制完整 Markdown 会议纪要与逐字稿到剪贴板。" : "复制失败，请手动选中复制。",
      ok ? "success" : "error"
    );
  });

  $("btnDownloadAudio").addEventListener("click", async () => {
    if (!currentMeeting) return;
    telemetry.track("export_clicked", { format: "wav" });
    const wavFilename = `${sanitizeFilename(currentMeeting.title)}_录音.wav`;

    if (isNativeMacApp() && currentMeeting.nativeSessionId) {
      try {
        const res = await nativeSaveFile({
          filename: wavFilename,
          sessionId: currentMeeting.nativeSessionId,
          directToDownloads: true,
          autoReveal: true,
        });
        if (!res.saved) {
          showExportToast({
            kind: "info",
            title: "已取消导出录音",
            detail: `未保存「${wavFilename}」`,
            durationMs: 4200,
          });
          return;
        }
        let revealed = Boolean(res.revealed);
        if (!revealed && res.path && lastServerHealth?.status === "ok") {
          revealed = await localRevealFile(settings.localServerUrl, res.path);
        }
        presentExportSaved({
          savedFilename: res.filename || extractFilenameFromPath(res.path, wavFilename),
          savedPath: res.path,
          folderName: res.folderName,
          revealed,
        });
      } catch (err) {
        showExportToast({
          kind: "error",
          title: "导出录音失败",
          detail: err instanceof Error ? err.message : String(err),
          durationMs: 8500,
        });
      }
      return;
    }

    try {
      let audioBlob = currentMeeting.audioBlob || currentMeeting.remoteBlob || currentMeeting.micBlob;
      let audioFilename = `${sanitizeFilename(currentMeeting.title)}_录音.webm`;

      if (!audioBlob && currentMeeting.audioUrl) {
        const base = settings.localServerUrl.replace(/\/$/, "");
        const url = currentMeeting.audioUrl.startsWith("http")
          ? currentMeeting.audioUrl
          : `${base}${currentMeeting.audioUrl}`;
        const resp = await fetch(url);
        if (!resp.ok) throw new Error(`读取原始录音失败 (HTTP ${resp.status})`);
        audioBlob = await resp.blob();
        audioFilename = wavFilename;
      } else if (audioBlob && audioBlob.type.includes("wav")) {
        audioFilename = wavFilename;
      }

      if (!audioBlob) {
        showExportToast({
          kind: "error",
          title: "无法导出录音",
          detail: "当前会议记录未附带原始音频文件",
          durationMs: 6500,
        });
        return;
      }

      if (isNativeMacApp()) {
        const base64Content = await blobToBase64(audioBlob);
        let res;
        try {
          res = await nativeSaveFile({
            filename: audioFilename,
            base64Content,
            directToDownloads: true,
            autoReveal: true,
          });
        } catch (nativeErr) {
          // Compatibility fallback for older v0.4.8 shells without base64Content support
          if (lastServerHealth?.status === "ok") {
            res = await localExportFile(settings.localServerUrl, {
              filename: audioFilename,
              base64Content,
              autoReveal: true,
            });
          } else {
            throw nativeErr;
          }
        }
        if (!res.saved) {
          showExportToast({
            kind: "info",
            title: "已取消导出录音",
            detail: `未保存「${audioFilename}」`,
            durationMs: 4200,
          });
          return;
        }
        presentExportSaved({
          savedFilename: res.filename || extractFilenameFromPath(res.path, audioFilename),
          savedPath: res.path,
          folderName: res.folderName,
          revealed: Boolean(res.revealed),
        });
        return;
      }

      const extDl = await triggerChromeExtensionDownload(
        audioBlob,
        audioFilename,
        audioBlob.type || "audio/webm"
      );
      if (extDl) {
        presentExportSaved({
          savedFilename: audioFilename,
          folderName: "下载",
          chromeDownloadId: extDl.downloadId,
        });
        return;
      }
      triggerDownload(audioBlob, audioFilename, audioBlob.type || "audio/webm");
      presentExportSaved({ savedFilename: audioFilename, folderName: "下载" });
    } catch (err) {
      showExportToast({
        kind: "error",
        title: "导出录音失败",
        detail: err instanceof Error ? err.message : String(err),
        durationMs: 8500,
      });
    }
  });

  // Highlight active transcript segment during playback
  const audio = $<HTMLAudioElement>("audioPlayer");
  audio.addEventListener("timeupdate", () => {
    const t = audio.currentTime;
    document.querySelectorAll<HTMLElement>(".seg-item").forEach((el) => {
      const s = Number(el.dataset.start || 0);
      const e = Number(el.dataset.end || 0);
      el.classList.toggle("playing", t >= s && t <= e + 0.3);
    });
  });

  document.querySelectorAll<HTMLElement>(".llm-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const base = btn.dataset.base || "";
      const model = btn.dataset.model || "";
      if (base) ($("cfgLlmBase") as HTMLInputElement).value = base;
      if (model) ($("cfgLlmModel") as HTMLInputElement).value = model;
      ($("cfgLlmKey") as HTMLInputElement).focus();
    });
  });

  document.querySelectorAll<HTMLElement>(".asr-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const base = btn.dataset.base || "";
      const model = btn.dataset.model || "";
      if (base) ($("cfgAsrBase") as HTMLInputElement).value = base;
      if (model) ($("cfgAsrModel") as HTMLInputElement).value = model;
      ($("cfgEngineMode") as HTMLSelectElement).value = "cloud";
      ($("cfgAsrKey") as HTMLInputElement).focus();
    });
  });

  document.querySelectorAll<HTMLElement>(".modal-close").forEach((btn) => {
    btn.addEventListener("click", () => {
      const modalId = btn.dataset.close;
      if (modalId === "renameModal") {
        stopRenameAudition();
      }
      if (modalId) $(modalId).classList.add("hidden");
    });
  });

  if (isNativeMacApp()) {
    $("tencentMeetingPill").classList.remove("hidden");
    $("autoRecordWrap").classList.remove("hidden");
    const trayHint = getNativePlatform() === "win32" ? "右下角系统托盘图标" : "菜单栏图标";
    $("guideNote").textContent =
      `点击「开始录音」或${trayHint}即可开始，同时录下你的麦克风与会议中所有人的声音——不录屏、无弹窗，戴耳机也能录全。`;

    const handleNativeEvent = async (evt: NativePushEvent) => {
      if (evt.type === "recorder_state") {
        nativeLatestElapsedSec = evt.elapsedSec;
        if (typeof evt.activeMicName === "string") activeMicName = evt.activeMicName;
        if (typeof evt.activeMicIsVirtual === "boolean") activeMicIsVirtual = evt.activeMicIsVirtual;
        if (typeof evt.activeMicMuted === "boolean") activeMicMuted = evt.activeMicMuted;
        updateMicDeviceHintUi();
        updateRecordingUiState(evt.isRecording, evt.isPaused);
        $("recTimer").textContent = formatMmSs(evt.elapsedSec);
        if (evt.isRecording) {
          nativeSessionId = evt.sessionId;
          if (evt.micLevel > activeRecordPeakMic) activeRecordPeakMic = evt.micLevel;
          if (evt.remoteLevel > activeRecordPeakRemote) activeRecordPeakRemote = evt.remoteLevel;
          $("micMeterFill").style.width = `${Math.round(evt.micLevel * 100)}%`;
          $("remoteMeterFill").style.width = `${Math.round(evt.remoteLevel * 100)}%`;
          $("micDbText").textContent = evt.micLevel > 0.08 ? "有声" : "安静";
          $("remoteDbText").textContent = evt.remoteLevel > 0.06 ? "有声" : "安静";
          evaluateLowMicAlert(evt.elapsedSec, evt.micLevel, evt.isPaused);
        } else {
          $("micMeterFill").style.width = "0%";
          $("remoteMeterFill").style.width = "0%";
          $("micDbText").textContent = "待机";
          $("remoteDbText").textContent = "待机";
        }
        return;
      }
      if (evt.type === "tencent_meeting_status") {
        updateTencentMeetingUi(evt.state, evt.autoRecord);
        return;
      }
      if (evt.type === "recording_started") {
        activeRecordTrigger =
          currentTmState === "in_meeting" && ($("autoRecordChk") as HTMLInputElement).checked
            ? "auto_tm"
            : getNativePlatform() === "win32"
            ? "tray"
            : "menubar";
        activeRecordPeakMic = 0;
        activeRecordPeakRemote = 0;
        ($("meetingTitle") as HTMLInputElement).value = evt.title;
        ($("captureMode") as HTMLSelectElement).value = evt.mode;
        nativeSessionId = evt.sessionId;
        liveLines = [];
        $("liveLines").innerHTML = "";
        $("livePreviewCard").classList.add("hidden");
        clearWorkspaceView("recording");
        updateRecordingUiState(true, false);
        updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
        startNativeLivePolling(evt.sessionId);
        telemetry.track("record_start", {
          mode: evt.mode,
          trigger: activeRecordTrigger,
          live_mode: settings.liveTranscribeEnabled,
        });
        setStatus("🔴 正在本机纯音频直录中（我的麦克风 + 腾讯会议系统音，零录屏）...", "success");
        return;
      }
      if (evt.type === "recording_stopped") {
        if (isProcessingNativeStop) return;
        stopNativeLivePolling();
        nativeSessionId = null;
        updateRecordingUiState(false, false);
        updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
        $("livePreviewCard").classList.add("hidden");
        const micSilent = (evt.mode === "dual" || evt.mode === "mic_only") && activeRecordPeakMic < 0.015;
        const remoteSilent = (evt.mode === "dual" || evt.mode === "system_only") && activeRecordPeakRemote < 0.015;
        telemetry.track("record_stop", {
          mode: evt.mode,
          trigger: activeRecordTrigger,
          elapsed_sec: evt.durationSec,
          mic_silent: micSilent,
          remote_silent: remoteSilent,
          silent_warning: evt.durationSec >= 8 && (micSilent || remoteSilent),
        });
        await processAndSaveNativeResult(evt);
        return;
      }
      if (evt.type === "recorder_error") {
        stopNativeLivePolling();
        nativeSessionId = null;
        updateRecordingUiState(false, false);
        updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
        telemetry.track(
          "transcribe_failed",
          {
            stage: "recording",
            error_code: classifySafeErrorCode(evt.message),
            permission_error: classifySafeErrorCode(evt.message) === "permission_denied",
          },
          true
        );
        setStatus(`❌ 录音异常：${evt.message}`, "error");
        return;
      }
      if (evt.type === "update_status") {
        renderNativeUpdateUi(evt);
        if (evt.phase === "error" && evt.message) {
          setStatus(`⚠️ ${evt.message}`, "error");
        }
        return;
      }
      if (evt.type === "local_engine_state") {
        renderLocalEngineGuide(evt);
        return;
      }
      if (evt.type === "web_ui_updated") {
        if (!isAppBusyWithMeeting()) {
          showExportToast({
            kind: "info",
            title: "工作台界面已同步到最新版",
            detail: "点击右侧按钮立即刷新，即可体验最新功能与体验优化",
            actionLabel: "立即刷新",
            onAction: () => window.location.reload(),
            durationMs: 12000,
          });
        }
      }
    };

    onNativeEvent((evt) => {
      void handleNativeEvent(evt);
    });

    try {
      const status = await nativeGetStatus();
      telemetry.configure({
        appVersion: status.appVersion || "",
      });
      updateRecordingUiState(status.isRecording, status.isPaused);
      if (typeof status.activeMicName === "string") activeMicName = status.activeMicName;
      if (typeof status.activeMicIsVirtual === "boolean") activeMicIsVirtual = status.activeMicIsVirtual;
      if (typeof status.activeMicMuted === "boolean") activeMicMuted = status.activeMicMuted;
      void refreshNativeAudioInputs();
      updateTencentMeetingUi(status.tencentMeetingState, status.autoRecord);
      if (status.updateState) {
        renderNativeUpdateUi(status.updateState);
      }
      if (status.localEngineState) {
        renderLocalEngineGuide(status.localEngineState);
      }
      telemetry.track("studio_open", {
        has_local_engine: Boolean(status.localEngineState?.runtimeInstalled),
        model_cached: Boolean(status.localEngineState?.modelCached),
        live_mode: settings.liveTranscribeEnabled,
        auto_record: Boolean(status.autoRecord),
        theme: document.documentElement.dataset.theme || "dark",
        accent: document.documentElement.dataset.accent || "emerald",
      });
      if (status.isRecording && status.sessionId) {
        nativeSessionId = status.sessionId;
        nativeLatestElapsedSec = status.elapsedSec;
        clearWorkspaceView("recording");
        ($("meetingTitle") as HTMLInputElement).value = status.title || defaultMeetingTitle();
        ($("captureMode") as HTMLSelectElement).value = status.mode;
        $("recTimer").textContent = formatMmSs(status.elapsedSec);
        startNativeLivePolling(status.sessionId);
      } else {
        clearWorkspaceView("idle");
      }
    } catch {
      clearWorkspaceView("idle");
    }
  } else {
    clearWorkspaceView("idle");
    telemetry.track("studio_open", {
      has_local_engine: Boolean(lastServerHealth?.status === "ok"),
      model_cached: Boolean(lastServerHealth?.localModelCached),
      live_mode: settings.liveTranscribeEnabled,
      theme: document.documentElement.dataset.theme || "dark",
      accent: document.documentElement.dataset.accent || "emerald",
    });
  }

  // Deep link: studio.html?open=<sessionId> opens a saved meeting directly
  const openSid = params.get("open");
  if (openSid && !isRecording) {
    try {
      const rec = await fetchNativeRecordingResult(settings.localServerUrl, openSid);
      if (rec) {
        if (rec.nativeSessionId && !rec.audioUrl) {
          rec.audioUrl = `/api/native-recordings/${encodeURIComponent(rec.nativeSessionId)}/audio`;
        }
        renderMeetingView(rec);
      }
    } catch {
      // ignore invalid deep links
    }
  }
}

initStudio();
