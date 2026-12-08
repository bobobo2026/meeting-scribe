import { DualTrackRecorder, MissingSystemAudioError } from "../recorder/dualRecorder";
import {
  isNativeMacApp,
  nativeGetStatus,
  nativePauseRecording,
  nativeResumeRecording,
  nativeSaveFile,
  nativeSetAutoRecord,
  nativeSetProcessingProgress,
  nativeStartRecording,
  nativeStopRecording,
  onNativeEvent,
  type NativePushEvent,
  type TencentMeetingState,
} from "../native/bridge";
import {
  checkLocalEngineHealth,
  deleteVoiceprint,
  fetchNativeRecordings,
  fetchVoiceprints,
  processMeetingAudio,
  processNativeMeeting,
  reanalyzeMeetingRemote,
  transcribeLiveChunk,
  transcribeLiveNativeSlice,
  upsertVoiceprint,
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
  exportToJson,
  exportToMarkdown,
  exportToSrt,
  exportToTxt,
  formatMmSs,
  sanitizeFilename,
  triggerDownload,
} from "../shared/exporters";
import { computeSpeakerStats, renameSpeakerInSegments } from "../shared/merger";
import { loadDetectedParticipants, loadSettings, saveSettings } from "../shared/storage";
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
let audioObjectUrl: string | null = null;
let isRecording = false;
let isPaused = false;
let nativeSessionId: string | null = null;
let nativeLiveTimer: number | null = null;
let nativeLastLiveSec = 0;
let nativeLatestElapsedSec = 0;
let currentTmState: TencentMeetingState = "not_running";
let isProcessingNativeStop = false;
const processedNativeSessions = new Set<string>();

const $ = <T extends HTMLElement>(id: string): T => document.getElementById(id) as T;

function setStatus(message: string, kind: "info" | "error" | "success" = "info"): void {
  const el = $("statusMessage");
  if (!message) {
    el.className = "status-banner hidden";
    el.textContent = "";
    return;
  }
  el.className = `status-banner ${kind}`;
  el.textContent = message;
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
  return `会议纪要_${now.getMonth() + 1}月${now.getDate()}日_${String(
    now.getHours()
  ).padStart(2, "0")}${String(now.getMinutes()).padStart(2, "0")}`;
}

async function refreshEngineStatus(): Promise<void> {
  const pill = $("enginePill");
  const health = await checkLocalEngineHealth(settings.localServerUrl);
  if (health?.status === "ok") {
    pill.textContent = health.localModelCached
      ? `本地引擎在线 (Whisper Turbo · 声纹 ${health.voiceprintsCount})`
      : `本地引擎在线 (${health.engine})`;
    pill.className = "pill ok";
  } else {
    pill.textContent = settings.cloudAsr.apiKey
      ? "本地引擎未开 · 将用云端 ASR"
      : "本地引擎未开 (请运行 ./scripts/start-server.sh)";
    pill.className = "pill warn";
  }
}

async function refreshHistoryBadge(): Promise<void> {
  const all = await listMeetings();
  $("historyCount").textContent = String(all.length);
}

function speakerBadgeClass(speaker: string, source: "mic" | "remote"): string {
  if (source === "mic" && speaker === (settings.myName || "我")) {
    return "mic";
  }
  let hash = 0;
  for (let i = 0; i < speaker.length; i += 1) {
    hash = (hash * 31 + speaker.charCodeAt(i)) >>> 0;
  }
  return `remote-${hash % 4}`;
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
    dlBtn.textContent = "⬇ 导出录音 (.wav)";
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
  dlBtn.textContent = "⬇ 下载录音 (.webm)";
  bar.classList.remove("hidden");
}

function renderSpeakerBar(): void {
  const bar = $("speakerFilterBar");
  bar.innerHTML = "";
  if (!currentMeeting || currentMeeting.segments.length === 0) return;

  const speakers = Array.from(new Set(currentMeeting.segments.map((s) => s.speaker)));
  const allChip = document.createElement("button");
  allChip.type = "button";
  allChip.className = `speaker-chip ${activeSpeakerFilter === null ? "active" : ""}`;
  allChip.textContent = `全部 (${currentMeeting.segments.length})`;
  allChip.onclick = () => {
    activeSpeakerFilter = null;
    renderSpeakerBar();
    renderTranscript();
  };
  bar.appendChild(allChip);

  for (const spk of speakers) {
    const count = currentMeeting.segments.filter((s) => s.speaker === spk).length;
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = `speaker-chip ${activeSpeakerFilter === spk ? "active" : ""}`;
    chip.innerHTML = `<span>${escapeHtml(spk)} (${count})</span><span class="rename-icon" title="批量改名">✏️</span>`;
    chip.onclick = (e) => {
      if ((e.target as HTMLElement).classList.contains("rename-icon")) {
        openRenameModal(spk);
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

  if (!currentMeeting || currentMeeting.segments.length === 0) {
    badge.textContent = "0 段";
    echoBadge.classList.add("hidden");
    list.innerHTML = `<div class="empty-state">暂无逐字稿内容。</div>`;
    return;
  }

  badge.textContent = `${currentMeeting.segments.length} 段`;
  if (currentMeeting.echoFilteredCount > 0) {
    echoBadge.textContent = `已自动滤除 ${currentMeeting.echoFilteredCount} 段外放回声`;
    echoBadge.classList.remove("hidden");
  } else {
    echoBadge.classList.add("hidden");
  }

  const q = searchQuery.trim().toLowerCase();
  const filtered = currentMeeting.segments.filter((seg) => {
    if (activeSpeakerFilter && seg.speaker !== activeSpeakerFilter) return false;
    if (q && !seg.text.toLowerCase().includes(q) && !seg.speaker.toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });

  if (filtered.length === 0) {
    list.innerHTML = `<div class="empty-state">当前筛选条件下没有匹配的话语。</div>`;
    return;
  }

  list.innerHTML = "";
  const audio = $<HTMLAudioElement>("audioPlayer");

  for (const seg of filtered) {
    const row = document.createElement("div");
    row.className = "seg-item";
    row.dataset.segId = seg.id;
    row.dataset.start = String(seg.start);
    row.dataset.end = String(seg.end);

    const pillCls = speakerBadgeClass(seg.speaker, seg.source);
    row.innerHTML = `
      <div class="seg-head">
        <div class="seg-meta">
          <span class="speaker-pill ${pillCls}" title="点击批量修改「${escapeHtml(
      seg.speaker
    )}」名称">${escapeHtml(seg.speaker)}</span>
          <button type="button" class="time-btn" title="点击跳转到此处回听">▶ ${formatMmSs(
            seg.start
          )} - ${formatMmSs(seg.end)}</button>
        </div>
      </div>
      <div class="seg-text" contenteditable="true" spellcheck="false">${escapeHtml(seg.text)}</div>
    `;

    row.querySelector(".speaker-pill")?.addEventListener("click", () => {
      openRenameModal(seg.speaker);
    });

    row.querySelector(".time-btn")?.addEventListener("click", () => {
      if (audio.src) {
        audio.currentTime = Math.max(0, seg.start);
        audio.play().catch(() => {});
      }
    });

    const textEl = row.querySelector(".seg-text") as HTMLElement;
    textEl.addEventListener("blur", async () => {
      const updated = textEl.innerText.trim();
      if (currentMeeting && updated !== seg.text) {
        seg.text = updated;
        currentMeeting.speakerStats = computeSpeakerStats(currentMeeting.segments);
        currentMeeting.updatedAt = new Date().toISOString();
        await saveMeeting(currentMeeting);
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
  ($("btnCopyMd") as HTMLButtonElement).disabled = !hasMeeting;

  if (!currentMeeting) {
    providerBadge.textContent = "等待分析";
    return;
  }

  const { analysis, speakerStats } = currentMeeting;
  providerBadge.textContent = analysis.provider.startsWith("llm:")
    ? `大模型 (${analysis.provider.slice(4)})`
    : "本地中文智能分析";

  const statsHtml = speakerStats
    .map(
      (st) => `
      <div class="stat-row">
        <div class="stat-row-top">
          <strong>${escapeHtml(st.speaker)}</strong>
          <span>${formatMmSs(st.durationSec)} · ${st.sharePercent}% · ${st.charCount}字</span>
        </div>
        <div class="stat-bar-track">
          <div class="stat-bar-fill" style="width:${Math.min(100, st.sharePercent)}%"></div>
        </div>
      </div>`
    )
    .join("");

  const decisionsHtml = analysis.keyDecisions.length
    ? `<ul class="bullet-list">${analysis.keyDecisions
        .map((d) => `<li>${escapeHtml(d)}</li>`)
        .join("")}</ul>`
    : `<p class="modal-hint">暂未检测到明确拍板决议</p>`;

  const actionsHtml = analysis.actionItems.length
    ? `<table class="action-table">
        <thead><tr><th>责任人</th><th>待办事项</th><th>时间节点</th></tr></thead>
        <tbody>${analysis.actionItems
          .map(
            (a) =>
              `<tr><td><strong>${escapeHtml(a.owner)}</strong></td><td>${escapeHtml(
                a.task
              )}</td><td>${escapeHtml(a.deadline || "待定")}</td></tr>`
          )
          .join("")}</tbody>
      </table>`
    : `<p class="modal-hint">暂未检测到明确待办事项</p>`;

  const topicsHtml = analysis.topics.length
    ? analysis.topics
        .map(
          (t) => `
        <div class="topic-item">
          <div class="topic-title">${escapeHtml(t.title)}<span class="topic-time">${escapeHtml(
            t.timeRange
          )}</span></div>
          <ul class="bullet-list">${t.points
            .map((p) => `<li>${escapeHtml(p)}</li>`)
            .join("")}</ul>
        </div>`
        )
        .join("")
    : `<p class="modal-hint">会议较短，暂未分段议题</p>`;

  container.innerHTML = `
    <div class="analysis-card">
      <h3>📝 会议核心摘要</h3>
      <p style="margin:0">${escapeHtml(analysis.summary || "暂无摘要")}</p>
      ${
        analysis.keywords.length
          ? `<div class="chips-row" style="margin-top:8px">${analysis.keywords
              .map((k) => `<span class="name-chip"># ${escapeHtml(k)}</span>`)
              .join("")}</div>`
          : ""
      }
    </div>
    <div class="analysis-card">
      <h3>📊 发言人时长与占比</h3>
      ${statsHtml || '<p class="modal-hint">暂无统计</p>'}
    </div>
    <div class="analysis-card">
      <h3>🎯 关键决议 (${analysis.keyDecisions.length})</h3>
      ${decisionsHtml}
    </div>
    <div class="analysis-card">
      <h3>✅ 待办行动项 (${analysis.actionItems.length})</h3>
      ${actionsHtml}
    </div>
    <div class="analysis-card">
      <h3>🧭 议题时间脉络</h3>
      ${topicsHtml}
    </div>
  `;
}

function renderMeetingView(meeting: MeetingRecord): void {
  currentMeeting = meeting;
  activeSpeakerFilter = null;
  ($("meetingTitle") as HTMLInputElement).value = meeting.title;
  bindAudioPlayer(meeting.audioBlob || meeting.remoteBlob || meeting.micBlob, meeting.audioUrl);
  renderSpeakerBar();
  renderTranscript();
  renderAnalysis();
}

function updateTencentMeetingUi(state: TencentMeetingState, autoRecord: boolean): void {
  currentTmState = state;
  const pill = $("tencentMeetingPill");
  pill.classList.remove("hidden");
  if (state === "in_meeting") {
    pill.textContent = "🟢 腾讯会议通话中";
    pill.className = "pill ok";
  } else if (state === "standby") {
    pill.textContent = "🔵 腾讯会议已打开";
    pill.className = "pill info";
  } else {
    pill.textContent = "⚪ 腾讯会议未运行";
    pill.className = "pill subtle";
  }
  ($("autoRecordChk") as HTMLInputElement).checked = autoRecord;
  $("tmCallBanner").classList.toggle("hidden", !(state === "in_meeting" && !isRecording));
}

function stopNativeLivePolling(): void {
  if (nativeLiveTimer !== null) {
    clearInterval(nativeLiveTimer);
    nativeLiveTimer = null;
  }
}

function startNativeLivePolling(sessionId: string): void {
  stopNativeLivePolling();
  nativeLastLiveSec = 0;
  nativeLatestElapsedSec = 0;

  nativeLiveTimer = window.setInterval(async () => {
    if (!settings.liveTranscribeEnabled || isPaused || nativeSessionId !== sessionId) return;
    const endSec = Math.floor(nativeLatestElapsedSec);
    if (endSec - nativeLastLiveSec < 4) return;
    const startSec = nativeLastLiveSec;
    nativeLastLiveSec = endSec;

    const health = await checkLocalEngineHealth(settings.localServerUrl);
    if (health?.status !== "ok") return;

    const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;
    const tasks: Promise<TranscriptSegment[]>[] = [];
    if (mode === "dual" || mode === "system_only") {
      tasks.push(
        transcribeLiveNativeSlice({
          serverUrl: settings.localServerUrl,
          sessionId,
          source: "remote",
          startSec,
          endSec,
          language: settings.language,
        })
      );
    }
    if (mode === "dual" || mode === "mic_only") {
      tasks.push(
        transcribeLiveNativeSlice({
          serverUrl: settings.localServerUrl,
          sessionId,
          source: "mic",
          startSec,
          endSec,
          language: settings.language,
        })
      );
    }
    const groups = await Promise.all(tasks);
    const merged = groups.flat().sort((a, b) => a.start - b.start);
    if (merged.length > 0) {
      $("livePreviewCard").classList.remove("hidden");
      merged.forEach(appendLiveLine);
    }
  }, 12000);
}

function showProcessingProgress(progress: ProcessingProgress): void {
  setStatus("");
  const panel = $("progressPanel");
  panel.classList.remove("hidden");

  const pct = Math.max(0, Math.min(100, Math.round(progress.percent || 0)));
  $("progressStageLabel").textContent = progress.stageLabel || "正在转写分析...";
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
      active: progress.status === "running",
      percent: pct,
      label: progress.stageLabel || "转写中",
    });
  }
}

function hideProcessingProgress(): void {
  $("progressPanel").classList.add("hidden");
  $("progressLatestText").classList.add("hidden");
  if (isNativeMacApp()) {
    void nativeSetProcessingProgress({ active: false, percent: 0, label: "" });
  }
}

async function processAndSaveNativeResult(params: {
  sessionId: string;
  durationSec: number;
  title: string;
  mode: CaptureMode;
}): Promise<void> {
  if (processedNativeSessions.has(params.sessionId)) return;
  processedNativeSessions.add(params.sessionId);

  showProcessingProgress({
    status: "running",
    stage: "preparing",
    stageLabel: "正在提交转写任务",
    detail: "正在加载双轨录音并进行语音活动检测...",
    percent: 2,
    elapsedSec: 0,
    segmentsFound: 0,
    latestText: "",
  });
  const expectedVal = ($("expectedSpeakers") as HTMLSelectElement).value;
  const expectedSpeakers = expectedVal ? Number(expectedVal) : null;

  try {
    const result = await processNativeMeeting({
      sessionId: params.sessionId,
      title: params.title,
      mode: params.mode,
      expectedSpeakers,
      settings,
      onProgress: showProcessingProgress,
    });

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
      segments: result.segments,
      speakerStats: result.speakerStats,
      speakerEmbeddings: result.speakerEmbeddings || {},
      analysis: result.analysis,
      audioUrl: result.audioUrl,
      nativeSessionId: result.nativeSessionId,
    };

    try {
      await saveMeeting(record);
      await refreshHistoryBadge();
    } catch {
      // Non-fatal if WebView storage quota fails
    }
    hideProcessingProgress();
    renderMeetingView(record);
    setStatus(
      `✅ 分析完成！共识别 ${record.segments.length} 段发言、${record.speakerStats.length} 位说话人，可直接导出逐字稿或点击回听。`,
      "success"
    );
  } catch (err) {
    hideProcessingProgress();
    processedNativeSessions.delete(params.sessionId);
    setStatus(`❌ 处理失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function updateRecordingUiState(recording: boolean, paused: boolean): void {
  isRecording = recording;
  isPaused = paused;
  $("btnStart").classList.toggle("hidden", recording);
  $("btnPause").classList.toggle("hidden", !recording);
  $("btnStop").classList.toggle("hidden", !recording);
  $("btnPause").textContent = paused ? "▶ 继续" : "⏸ 暂停";
  ($("captureMode") as HTMLSelectElement).disabled = recording;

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
      segments: result.segments,
      speakerStats: result.speakerStats,
      speakerEmbeddings: result.speakerEmbeddings || {},
      analysis: result.analysis,
      audioBlob: params.singleBlob || params.remoteBlob || params.micBlob,
      micBlob: params.micBlob,
      remoteBlob: params.remoteBlob,
    };

    await saveMeeting(record);
    await refreshHistoryBadge();
    hideProcessingProgress();
    renderMeetingView(record);
    setStatus(
      `✅ 分析完成！共识别 ${record.segments.length} 段发言、${record.speakerStats.length} 位说话人，可直接点击右上角导出逐字稿。`,
      "success"
    );
  } catch (err) {
    hideProcessingProgress();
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

async function startRecording(): Promise<void> {
  if (isRecording) return;
  const titleInput = $("meetingTitle") as HTMLInputElement;
  if (!titleInput.value.trim()) {
    titleInput.value = defaultMeetingTitle();
  }
  const title = titleInput.value.trim();
  const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;
  liveLines = [];
  $("liveLines").innerHTML = "";

  if (isNativeMacApp()) {
    try {
      const res = await nativeStartRecording({ mode, title });
      nativeSessionId = res.sessionId;
      updateRecordingUiState(true, false);
      updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
      startNativeLivePolling(res.sessionId);
      setStatus("🔴 正在本机纯音频直录中（我的麦克风 + 会议系统音频，零录屏）...", "success");
    } catch (err) {
      updateRecordingUiState(false, false);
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
      $("micMeterFill").style.width = `${Math.round(micLv * 100)}%`;
      $("remoteMeterFill").style.width = `${Math.round(remLv * 100)}%`;
      $("micDbText").textContent = micLv > 0.05 ? "有声" : "安静";
      $("remoteDbText").textContent = remLv > 0.05 ? "有声" : "安静";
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
    setStatus("🔴 正在双轨录制中（左声道=我，右声道=远端会议系统音）...", "success");
  } catch (err) {
    updateRecordingUiState(false, false);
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

async function openRenameModal(oldSpeaker: string): Promise<void> {
  renameTargetSpeaker = oldSpeaker;
  $("renameOldLabel").textContent = oldSpeaker;
  const input = $("renameInput") as HTMLInputElement;
  input.value = oldSpeaker.startsWith("参会人") ? "" : oldSpeaker;

  const hasEmb = Boolean(currentMeeting?.speakerEmbeddings?.[oldSpeaker]?.length);
  const chk = $("saveVoiceprintChk") as HTMLInputElement;
  chk.checked = hasEmb;
  chk.disabled = !hasEmb;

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
      };
      row.appendChild(btn);
    }
  }

  $("renameModal").classList.remove("hidden");
  input.focus();
}

async function confirmRename(): Promise<void> {
  if (!currentMeeting || !renameTargetSpeaker) return;
  const newName = ($("renameInput") as HTMLInputElement).value.trim();
  if (!newName) return;

  const oldName = renameTargetSpeaker;
  currentMeeting.segments = renameSpeakerInSegments(
    currentMeeting.segments,
    oldName,
    newName
  );
  currentMeeting.speakerStats = computeSpeakerStats(currentMeeting.segments);

  const emb = currentMeeting.speakerEmbeddings?.[oldName];
  if (emb && oldName !== newName) {
    currentMeeting.speakerEmbeddings[newName] = emb;
    delete currentMeeting.speakerEmbeddings[oldName];
  }

  const saveVp = ($("saveVoiceprintChk") as HTMLInputElement).checked;
  if (saveVp && emb?.length) {
    try {
      await upsertVoiceprint(settings.localServerUrl, newName, emb);
      await refreshEngineStatus();
    } catch {
      // Non-fatal if local engine is offline
    }
  }

  currentMeeting.updatedAt = new Date().toISOString();
  await saveMeeting(currentMeeting);
  $("renameModal").classList.add("hidden");
  renderSpeakerBar();
  renderTranscript();
  renderAnalysis();
  setStatus(`已将「${oldName}」批量替换为「${newName}」。`, "success");
}

async function openHistoryModal(): Promise<void> {
  const list = $("historyList");
  const all = await listMeetings();
  list.innerHTML = "";

  const nativeRecs = await fetchNativeRecordings(settings.localServerUrl);
  if (nativeRecs.length > 0) {
    const secTitle = document.createElement("h4");
    secTitle.textContent = `🎙️ 本机原始录音缓存（可一键双轨转写 / 重转 · ${nativeRecs.length} 条）`;
    list.appendChild(secTitle);

    for (const rec of nativeRecs) {
      const row = document.createElement("div");
      row.className = "list-row";
      const trackLabel =
        rec.hasMic && rec.hasRemote
          ? "双轨（我 + 远端会议）"
          : rec.hasMic
          ? "仅麦克风"
          : "仅系统音频";
      row.innerHTML = `
        <div>
          <div class="list-row-title">${escapeHtml(rec.title)}</div>
          <div class="list-row-sub">${escapeHtml(rec.recordedAt)} · 时长 ${formatMmSs(
        rec.durationSec
      )} · ${trackLabel} · ${rec.sizeMb} MB</div>
        </div>
        <div class="banner-actions">
          <button type="button" class="sm-primary-btn retrans-btn">✨ 双轨转写</button>
        </div>
      `;
      row.querySelector(".retrans-btn")?.addEventListener("click", () => {
        $("historyModal").classList.add("hidden");
        processedNativeSessions.delete(rec.sessionId);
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

    const hr = document.createElement("hr");
    hr.className = "divider";
    list.appendChild(hr);
  }

  const savedTitle = document.createElement("h4");
  savedTitle.textContent = `📚 已生成的会议纪要（${all.length} 条）`;
  list.appendChild(savedTitle);

  if (all.length === 0) {
    const empty = document.createElement("p");
    empty.className = "modal-hint";
    empty.textContent = "暂无已保存的会议纪要记录。";
    list.appendChild(empty);
  } else {
    for (const item of all) {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML = `
        <div>
          <div class="list-row-title">${escapeHtml(item.title)}</div>
          <div class="list-row-sub">${item.createdAt.slice(0, 16).replace("T", " ")} · 时长 ${formatMmSs(
        item.durationSec
      )} · ${item.segments.length} 段发言</div>
        </div>
        <div class="banner-actions">
          <button type="button" class="sm-primary-btn open-btn">打开</button>
          <button type="button" class="sm-ghost-btn del-btn">删除</button>
        </div>
      `;
      row.querySelector(".open-btn")?.addEventListener("click", () => {
        renderMeetingView(item);
        $("historyModal").classList.add("hidden");
      });
      row.querySelector(".del-btn")?.addEventListener("click", async () => {
        await deleteMeeting(item.id);
        await refreshHistoryBadge();
        await openHistoryModal();
      });
      list.appendChild(row);
    }
  }
  $("historyModal").classList.remove("hidden");
}

async function openVoiceprintsModal(): Promise<void> {
  const list = $("voiceprintList");
  list.innerHTML = `<p class="modal-hint">加载中...</p>`;
  $("voiceprintModal").classList.remove("hidden");

  try {
    const items = await fetchVoiceprints(settings.localServerUrl);
    list.innerHTML = "";
    if (!items.length) {
      list.innerHTML = `<p class="modal-hint">暂无团队声纹记录。完成一次会议转写后，点击发言人标签改名即可保存声纹。</p>`;
      return;
    }
    for (const vp of items) {
      const row = document.createElement("div");
      row.className = "list-row";
      row.innerHTML = `
        <div>
          <div class="list-row-title">${escapeHtml(vp.name)}</div>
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

function openSettingsModal(): void {
  ($("cfgServerUrl") as HTMLInputElement).value = settings.localServerUrl;
  ($("cfgEngineMode") as HTMLSelectElement).value = settings.engineMode;
  ($("cfgMyName") as HTMLInputElement).value = settings.myName;
  ($("cfgLanguage") as HTMLSelectElement).value = settings.language;
  ($("cfgLiveTranscribe") as HTMLInputElement).checked = settings.liveTranscribeEnabled;
  ($("cfgLlmBase") as HTMLInputElement).value = settings.llm.apiBase;
  ($("cfgLlmKey") as HTMLInputElement).value = settings.llm.apiKey;
  ($("cfgLlmModel") as HTMLInputElement).value = settings.llm.model;
  ($("cfgAsrBase") as HTMLInputElement).value = settings.cloudAsr.apiBase;
  ($("cfgAsrKey") as HTMLInputElement).value = settings.cloudAsr.apiKey;
  ($("cfgAsrModel") as HTMLInputElement).value = settings.cloudAsr.model;
  $("settingsModal").classList.remove("hidden");
}

async function handleSaveSettings(): Promise<void> {
  settings = {
    localServerUrl: ($("cfgServerUrl") as HTMLInputElement).value.trim() || "http://127.0.0.1:8765",
    engineMode: ($("cfgEngineMode") as HTMLSelectElement).value as AppSettings["engineMode"],
    myName: ($("cfgMyName") as HTMLInputElement).value.trim() || "我",
    language: ($("cfgLanguage") as HTMLSelectElement).value,
    liveTranscribeEnabled: ($("cfgLiveTranscribe") as HTMLInputElement).checked,
    llm: {
      apiBase: ($("cfgLlmBase") as HTMLInputElement).value.trim(),
      apiKey: ($("cfgLlmKey") as HTMLInputElement).value.trim(),
      model: ($("cfgLlmModel") as HTMLInputElement).value.trim() || "deepseek-chat",
    },
    cloudAsr: {
      apiBase: ($("cfgAsrBase") as HTMLInputElement).value.trim(),
      apiKey: ($("cfgAsrKey") as HTMLInputElement).value.trim(),
      model: ($("cfgAsrModel") as HTMLInputElement).value.trim() || "FunAudioLLM/SenseVoiceSmall",
    },
  };
  await saveSettings(settings);
  $("settingsModal").classList.add("hidden");
  await refreshEngineStatus();
  setStatus("设置已保存。", "success");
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
  settings = await loadSettings();
  await refreshEngineStatus();
  await refreshHistoryBadge();
  await checkDraftRecovery();

  const params = new URLSearchParams(window.location.search);
  const queryTitle = params.get("title");
  const queryMode = params.get("mode") as CaptureMode | null;
  if (queryTitle) {
    ($("meetingTitle") as HTMLInputElement).value = queryTitle;
  } else {
    ($("meetingTitle") as HTMLInputElement).value = defaultMeetingTitle();
  }
  if (queryMode && ["dual", "system_only", "mic_only"].includes(queryMode)) {
    ($("captureMode") as HTMLSelectElement).value = queryMode;
  }

  $("btnStart").addEventListener("click", startRecording);
  $("btnQuickStartTm").addEventListener("click", startRecording);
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
    const title = titleInput.value.trim() || file.name.replace(/\.[^.]+$/, "");
    const mode = ($("captureMode") as HTMLSelectElement).value as CaptureMode;
    await runProcessingPipeline({
      title,
      mode,
      singleBlob: file,
      durationSec: 0,
    });
    (e.target as HTMLInputElement).value = "";
  });

  $("searchTranscript").addEventListener("input", (e) => {
    searchQuery = (e.target as HTMLInputElement).value;
    renderTranscript();
  });

  $("btnRefreshEngine").addEventListener("click", refreshEngineStatus);
  $("btnHistory").addEventListener("click", openHistoryModal);
  $("btnVoiceprints").addEventListener("click", openVoiceprintsModal);
  $("btnSettings").addEventListener("click", openSettingsModal);
  $("btnSaveSettings").addEventListener("click", handleSaveSettings);
  $("btnConfirmRename").addEventListener("click", confirmRename);

  $("btnReanalyze").addEventListener("click", async () => {
    if (!currentMeeting) return;
    setStatus("正在重新分析会议纪要...", "info");
    const res = await reanalyzeMeetingRemote(currentMeeting, settings);
    currentMeeting.speakerStats = res.speakerStats;
    currentMeeting.analysis = res.analysis;
    currentMeeting.updatedAt = new Date().toISOString();
    await saveMeeting(currentMeeting);
    renderAnalysis();
    setStatus("重新分析完成。", "success");
  });

  const saveTextExport = async (content: string, filename: string, mimeType: string) => {
    if (isNativeMacApp()) {
      try {
        const res = await nativeSaveFile({ filename, textContent: content });
        if (res.saved) {
          setStatus(`✅ 已保存至 ${res.path || filename}`, "success");
        }
      } catch (err) {
        setStatus(`导出失败：${err instanceof Error ? err.message : String(err)}`, "error");
      }
      return;
    }
    triggerDownload(content, filename, mimeType);
  };

  $("btnDlMd").addEventListener("click", () => {
    if (!currentMeeting) return;
    saveTextExport(
      exportToMarkdown(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}_纪要逐字稿.md`,
      "text/markdown;charset=utf-8"
    );
  });

  $("btnDlTxt").addEventListener("click", () => {
    if (!currentMeeting) return;
    saveTextExport(
      exportToTxt(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}_逐字稿.txt`,
      "text/plain;charset=utf-8"
    );
  });

  $("btnDlSrt").addEventListener("click", () => {
    if (!currentMeeting) return;
    saveTextExport(
      exportToSrt(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}.srt`,
      "text/plain;charset=utf-8"
    );
  });

  $("btnDlJson").addEventListener("click", () => {
    if (!currentMeeting) return;
    saveTextExport(
      exportToJson(currentMeeting),
      `${sanitizeFilename(currentMeeting.title)}.json`,
      "application/json;charset=utf-8"
    );
  });

  $("btnCopyMd").addEventListener("click", async () => {
    if (!currentMeeting) return;
    await navigator.clipboard.writeText(exportToMarkdown(currentMeeting));
    setStatus("已复制完整 Markdown 会议纪要与逐字稿到剪贴板。", "success");
  });

  $("btnDownloadAudio").addEventListener("click", async () => {
    if (!currentMeeting) return;
    if (isNativeMacApp() && currentMeeting.nativeSessionId) {
      try {
        const res = await nativeSaveFile({
          filename: `${sanitizeFilename(currentMeeting.title)}_录音.wav`,
          sessionId: currentMeeting.nativeSessionId,
        });
        if (res.saved) {
          setStatus(`✅ 已保存至 ${res.path || "下载文件夹"}`, "success");
        }
      } catch (err) {
        setStatus(`导出录音失败：${err instanceof Error ? err.message : String(err)}`, "error");
      }
      return;
    }
    if (currentMeeting.audioUrl) {
      const base = settings.localServerUrl.replace(/\/$/, "");
      const url = currentMeeting.audioUrl.startsWith("http")
        ? currentMeeting.audioUrl
        : `${base}${currentMeeting.audioUrl}`;
      const a = document.createElement("a");
      a.href = url;
      a.download = `${sanitizeFilename(currentMeeting.title)}_录音.wav`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      return;
    }
    const blob = currentMeeting.audioBlob || currentMeeting.remoteBlob || currentMeeting.micBlob;
    if (!blob) return;
    triggerDownload(blob, `${sanitizeFilename(currentMeeting.title)}_录音.webm`, blob.type);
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

  document.querySelectorAll<HTMLElement>(".modal-close").forEach((btn) => {
    btn.addEventListener("click", () => {
      const modalId = btn.dataset.close;
      if (modalId) $(modalId).classList.add("hidden");
    });
  });

  if (isNativeMacApp()) {
    $("tencentMeetingPill").classList.remove("hidden");
    $("autoRecordWrap").classList.remove("hidden");
    $("guideNote").innerHTML =
      "💡 <strong>本机原生纯音频直录已启用：</strong>直接点「● 开始双轨录音」或屏幕右上角菜单栏 <strong>🎙️ 纪要</strong> 即可开录——<strong>零选屏幕弹窗、绝不录画面</strong>，通吃腾讯会议 / 飞书 / 钉钉 / Zoom / Meet / Teams 等任意会议应用，戴耳机或外放均可录清全员。";

    const handleNativeEvent = async (evt: NativePushEvent) => {
      if (evt.type === "recorder_state") {
        nativeLatestElapsedSec = evt.elapsedSec;
        updateRecordingUiState(evt.isRecording, evt.isPaused);
        $("recTimer").textContent = formatMmSs(evt.elapsedSec);
        if (evt.isRecording) {
          nativeSessionId = evt.sessionId;
          $("micMeterFill").style.width = `${Math.round(evt.micLevel * 100)}%`;
          $("remoteMeterFill").style.width = `${Math.round(evt.remoteLevel * 100)}%`;
          $("micDbText").textContent = evt.micLevel > 0.05 ? "有声" : "安静";
          $("remoteDbText").textContent = evt.remoteLevel > 0.05 ? "有声" : "安静";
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
        ($("meetingTitle") as HTMLInputElement).value = evt.title;
        ($("captureMode") as HTMLSelectElement).value = evt.mode;
        nativeSessionId = evt.sessionId;
        liveLines = [];
        $("liveLines").innerHTML = "";
        updateRecordingUiState(true, false);
        updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
        startNativeLivePolling(evt.sessionId);
        setStatus("🔴 正在本机纯音频直录中（我的麦克风 + 会议系统音频，零录屏）...", "success");
        return;
      }
      if (evt.type === "recording_stopped") {
        if (isProcessingNativeStop) return;
        stopNativeLivePolling();
        nativeSessionId = null;
        updateRecordingUiState(false, false);
        updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
        $("livePreviewCard").classList.add("hidden");
        await processAndSaveNativeResult(evt);
        return;
      }
      if (evt.type === "recorder_error") {
        stopNativeLivePolling();
        nativeSessionId = null;
        updateRecordingUiState(false, false);
        updateTencentMeetingUi(currentTmState, ($("autoRecordChk") as HTMLInputElement).checked);
        setStatus(`❌ 录音异常：${evt.message}`, "error");
      }
    };

    onNativeEvent((evt) => {
      void handleNativeEvent(evt);
    });

    try {
      const status = await nativeGetStatus();
      updateRecordingUiState(status.isRecording, status.isPaused);
      updateTencentMeetingUi(status.tencentMeetingState, status.autoRecord);
      if (status.isRecording && status.sessionId) {
        nativeSessionId = status.sessionId;
        nativeLatestElapsedSec = status.elapsedSec;
        ($("meetingTitle") as HTMLInputElement).value = status.title || defaultMeetingTitle();
        ($("captureMode") as HTMLSelectElement).value = status.mode;
        $("recTimer").textContent = formatMmSs(status.elapsedSec);
        startNativeLivePolling(status.sessionId);
      }
    } catch {
      // Ignore initial sync errors
    }
  }

  // Load most recent meeting on open if present
  const meetings = await listMeetings();
  if (meetings.length > 0 && !params.get("title")) {
    renderMeetingView(meetings[0]);
  }
}

initStudio();
