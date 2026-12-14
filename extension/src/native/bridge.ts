import type { CaptureMode } from "../shared/types";

export type TencentMeetingState = "not_running" | "standby" | "in_meeting";

export type NativeUpdatePhase =
  | "idle"
  | "checking"
  | "up_to_date"
  | "available"
  | "downloading"
  | "verifying"
  | "ready_to_restart"
  | "installing"
  | "error";

export interface NativeUpdateState {
  phase: NativeUpdatePhase;
  currentVersion: string;
  currentBuild: number;
  latestVersion?: string;
  notes?: string;
  downloadProgress: number;
  message: string;
  feedUrl: string;
  autoUpdateEnabled?: boolean;
  readyVersion?: string;
}

export interface NativeLocalEngineState {
  runtimeInstalled: boolean;
  engineRunning: boolean;
  modelCached: boolean;
  installing: boolean;
  percent: number;
  message: string;
  error?: string;
}

export interface NativeAudioInputDevice {
  uid: string;
  name: string;
  isDefault: boolean;
  isVirtual: boolean;
  isMuted: boolean;
  inputVolume: number;
  sampleRate: number;
}

export interface NativeAudioInputsResult {
  devices: NativeAudioInputDevice[];
  selectedUid: string;
  activeUid: string;
  activeName: string;
  activeIsVirtual: boolean;
  activeMuted: boolean;
}

export interface NativeStatusResult {
  isRecording: boolean;
  isPaused: boolean;
  sessionId: string | null;
  mode: CaptureMode;
  title: string;
  elapsedSec: number;
  activeMicName?: string;
  activeMicUid?: string;
  activeMicIsVirtual?: boolean;
  activeMicMuted?: boolean;
  selectedMicUid?: string;
  tencentMeetingState: TencentMeetingState;
  autoRecord: boolean;
  appVersion?: string;
  appBuild?: number;
  updateState?: NativeUpdateState;
  localEngineState?: NativeLocalEngineState;
}

export interface NativeStopResult {
  sessionId: string;
  durationSec: number;
  title: string;
  mode: CaptureMode;
}

export type NativePushEvent =
  | {
      type: "recorder_state";
      isRecording: boolean;
      isPaused: boolean;
      sessionId: string | null;
      mode: CaptureMode;
      title: string;
      elapsedSec: number;
      micLevel: number;
      remoteLevel: number;
      activeMicName?: string;
      activeMicUid?: string;
      activeMicIsVirtual?: boolean;
      activeMicMuted?: boolean;
    }
  | {
      type: "tencent_meeting_status";
      state: TencentMeetingState;
      autoRecord: boolean;
    }
  | {
      type: "recording_started";
      sessionId: string;
      title: string;
      mode: CaptureMode;
    }
  | {
      type: "recording_stopped";
      sessionId: string;
      title: string;
      mode: CaptureMode;
      durationSec: number;
    }
  | {
      type: "recorder_error";
      message: string;
    }
  | ({
      type: "update_status";
    } & NativeUpdateState)
  | ({
      type: "local_engine_state";
    } & NativeLocalEngineState)
  | {
      type: "web_ui_updated";
    };

declare global {
  interface Window {
    __MEETING_SCRIBE_NATIVE__?: boolean;
    __MEETING_SCRIBE_PLATFORM__?: "darwin" | "win32";
    webkit?: {
      messageHandlers?: {
        nativeBridge?: {
          postMessage: (message: unknown) => void;
        };
      };
    };
    chrome?: {
      webview?: {
        postMessage: (message: unknown) => void;
        addEventListener?: (type: string, listener: (event: { data: unknown }) => void) => void;
      };
    };
    __onNativeBridgeResponse?: (
      id: string,
      ok: boolean,
      data: unknown,
      errorMsg?: string
    ) => void;
    __onNativeEvent?: (event: NativePushEvent) => void;
  }
}

interface PendingCall {
  resolve: (value: unknown) => void;
  reject: (reason?: unknown) => void;
}

const pendingCalls = new Map<string, PendingCall>();
const eventHandlers = new Set<(evt: NativePushEvent) => void>();
const bufferedEvents: NativePushEvent[] = [];
let seq = 0;

if (typeof window !== "undefined") {
  window.__onNativeBridgeResponse = (id, ok, data, errorMsg) => {
    const pending = pendingCalls.get(id);
    if (!pending) return;
    pendingCalls.delete(id);
    if (ok) {
      pending.resolve(data);
    } else {
      pending.reject(new Error(errorMsg || "原生桥接调用失败"));
    }
  };

  window.__onNativeEvent = (event) => {
    if (!eventHandlers.size) {
      bufferedEvents.push(event);
      if (bufferedEvents.length > 20) bufferedEvents.shift();
      return;
    }
    eventHandlers.forEach((handler) => {
      try {
        handler(event);
      } catch {
        // Isolate subscriber errors
      }
    });
  };

  // Windows WebView2 delivers host->JS messages via chrome.webview message event
  window.chrome?.webview?.addEventListener?.("message", (evt) => {
    const raw = evt?.data;
    let msg: Record<string, unknown> | null = null;
    if (typeof raw === "string") {
      try {
        msg = JSON.parse(raw) as Record<string, unknown>;
      } catch {
        return;
      }
    } else if (raw && typeof raw === "object") {
      msg = raw as Record<string, unknown>;
    }
    if (!msg) return;
    if (msg.__kind === "bridge_response" && typeof msg.id === "string") {
      window.__onNativeBridgeResponse?.(
        msg.id,
        Boolean(msg.ok),
        msg.data ?? null,
        typeof msg.errorMsg === "string" ? msg.errorMsg : undefined
      );
    } else if (msg.__kind === "native_event" && msg.event && typeof msg.event === "object") {
      window.__onNativeEvent?.(msg.event as NativePushEvent);
    }
  });
}

export function getNativePlatform(): "darwin" | "win32" | "web" {
  if (typeof window === "undefined" || !window.__MEETING_SCRIBE_NATIVE__) {
    return "web";
  }
  if (window.__MEETING_SCRIBE_PLATFORM__ === "win32" || Boolean(window.chrome?.webview?.postMessage)) {
    return "win32";
  }
  if (window.webkit?.messageHandlers?.nativeBridge) {
    return "darwin";
  }
  return "web";
}

export function isNativeDesktopApp(): boolean {
  return getNativePlatform() !== "web";
}

export function isNativeMacApp(): boolean {
  // Backwards-compatible name used across Studio to detect any native desktop host (macOS or Windows).
  return isNativeDesktopApp();
}

export function callNative<T>(
  action: string,
  payload: Record<string, unknown> = {}
): Promise<T> {
  const macHandler = window.webkit?.messageHandlers?.nativeBridge;
  const winHandler = window.chrome?.webview;
  if (!macHandler && !winHandler?.postMessage) {
    return Promise.reject(new Error("当前不在桌面原生应用环境中"));
  }
  seq += 1;
  const id = `nat_${Date.now()}_${seq}`;
  return new Promise<T>((resolve, reject) => {
    pendingCalls.set(id, {
      resolve: (v) => resolve(v as T),
      reject,
    });
    try {
      if (macHandler) {
        macHandler.postMessage({ id, action, payload });
      } else {
        winHandler!.postMessage({ id, action, payload });
      }
    } catch (err) {
      pendingCalls.delete(id);
      reject(err);
    }
  });
}

export function onNativeEvent(handler: (evt: NativePushEvent) => void): () => void {
  eventHandlers.add(handler);
  if (bufferedEvents.length > 0) {
    const pending = bufferedEvents.splice(0, bufferedEvents.length);
    pending.forEach((evt) => {
      try {
        handler(evt);
      } catch {
        // Ignore
      }
    });
  }
  return () => {
    eventHandlers.delete(handler);
  };
}

export function nativeGetStatus(): Promise<NativeStatusResult> {
  return callNative<NativeStatusResult>("getStatus");
}

export function nativeStartRecording(params: {
  mode: CaptureMode;
  title: string;
}): Promise<{ sessionId: string }> {
  return callNative<{ sessionId: string }>("startRecording", params);
}

export function nativePauseRecording(): Promise<{ paused: boolean }> {
  return callNative<{ paused: boolean }>("pauseRecording");
}

export function nativeResumeRecording(): Promise<{ paused: boolean }> {
  return callNative<{ paused: boolean }>("resumeRecording");
}

export function nativeStopRecording(): Promise<NativeStopResult> {
  return callNative<NativeStopResult>("stopRecording");
}

export function nativeSetAutoRecord(enabled: boolean): Promise<{ autoRecord: boolean }> {
  return callNative<{ autoRecord: boolean }>("setAutoRecord", { enabled });
}

export function nativeListAudioInputs(): Promise<NativeAudioInputsResult> {
  return callNative<NativeAudioInputsResult>("listAudioInputs");
}

export function nativeSetAudioInput(uid: string): Promise<NativeAudioInputsResult> {
  return callNative<NativeAudioInputsResult>("setAudioInput", { uid });
}

export interface NativeSaveFileResult {
  saved: boolean;
  cancelled?: boolean;
  path?: string;
  filename?: string;
  folderName?: string;
  revealed?: boolean;
}

export function nativeSaveFile(params: {
  filename: string;
  textContent?: string;
  base64Content?: string;
  sessionId?: string;
  directToDownloads?: boolean;
  saveAs?: boolean;
  autoReveal?: boolean;
}): Promise<NativeSaveFileResult> {
  return callNative<NativeSaveFileResult>("saveFile", params);
}

export function nativeRevealInFolder(path: string): Promise<{ revealed: boolean }> {
  return callNative<{ revealed: boolean }>("revealInFolder", { path });
}

export function nativeSetProcessingProgress(params: {
  active: boolean;
  percent: number;
  label: string;
}): Promise<{ ok: boolean }> {
  return callNative<{ ok: boolean }>("setProcessingProgress", params).catch(() => ({ ok: false }));
}

export function nativeCheckForUpdates(): Promise<NativeUpdateState> {
  return callNative<NativeUpdateState>("checkForUpdates");
}

export function nativeInstallUpdate(): Promise<{ started: boolean }> {
  return callNative<{ started: boolean }>("installUpdate");
}

export function nativeApplyStagedUpdate(): Promise<{ started: boolean }> {
  return callNative<{ started: boolean }>("applyStagedUpdate");
}

export function nativeSetAutoUpdate(enabled: boolean): Promise<NativeUpdateState> {
  return callNative<NativeUpdateState>("setAutoUpdate", { enabled });
}

export function nativeSetUpdateFeedUrl(feedUrl: string): Promise<NativeUpdateState> {
  return callNative<NativeUpdateState>("setUpdateFeedUrl", { feedUrl });
}

export function nativeInstallLocalEngine(includeModelDownload = true): Promise<NativeLocalEngineState> {
  return callNative<NativeLocalEngineState>("installLocalEngine", { includeModelDownload });
}
