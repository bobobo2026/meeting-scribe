import type { CaptureMode } from "../shared/types";

export type TencentMeetingState = "not_running" | "standby" | "in_meeting";

export interface NativeStatusResult {
  isRecording: boolean;
  isPaused: boolean;
  sessionId: string | null;
  mode: CaptureMode;
  title: string;
  elapsedSec: number;
  tencentMeetingState: TencentMeetingState;
  autoRecord: boolean;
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
    };

declare global {
  interface Window {
    __MEETING_SCRIBE_NATIVE__?: boolean;
    webkit?: {
      messageHandlers?: {
        nativeBridge?: {
          postMessage: (message: unknown) => void;
        };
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
}

export function isNativeMacApp(): boolean {
  return (
    typeof window !== "undefined" &&
    Boolean(window.__MEETING_SCRIBE_NATIVE__ && window.webkit?.messageHandlers?.nativeBridge)
  );
}

export function callNative<T>(
  action: string,
  payload: Record<string, unknown> = {}
): Promise<T> {
  const handler = window.webkit?.messageHandlers?.nativeBridge;
  if (!handler) {
    return Promise.reject(new Error("当前不在 macOS 原生应用环境中"));
  }
  seq += 1;
  const id = `nat_${Date.now()}_${seq}`;
  return new Promise<T>((resolve, reject) => {
    pendingCalls.set(id, {
      resolve: (v) => resolve(v as T),
      reject,
    });
    try {
      handler.postMessage({ id, action, payload });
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

export function nativeSaveFile(params: {
  filename: string;
  textContent?: string;
  sessionId?: string;
}): Promise<{ saved: boolean; path?: string }> {
  return callNative<{ saved: boolean; path?: string }>("saveFile", params);
}

export function nativeSetProcessingProgress(params: {
  active: boolean;
  percent: number;
  label: string;
}): Promise<{ ok: boolean }> {
  return callNative<{ ok: boolean }>("setProcessingProgress", params).catch(() => ({ ok: false }));
}
