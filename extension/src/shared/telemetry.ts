/**
 * Privacy-First anonymous product telemetry client.
 *
 * Strictly forbids collecting meeting audio, transcript text, meeting summaries,
 * speaker real names, voiceprint vectors, API keys, or local file paths.
 * Always asynchronous, non-blocking, and silently tolerant of offline environments.
 */

export type TelemetryEventName =
  | "studio_open"
  | "record_start"
  | "record_stop"
  | "transcribe_complete"
  | "transcribe_failed"
  | "voiceprint_save"
  | "voiceprint_auto_hit"
  | "summary_generated"
  | "summary_failed"
  | "export_clicked"
  | "playback_seek"
  | "feedback_submitted"
  | "bootstrap_failed"
  | "profession_selected"
  | "custom_summary_generated";

export type TelemetryPlatform = "macos" | "windows" | "chrome" | "web" | "unknown";

export interface TelemetryEventPayload {
  event_name: TelemetryEventName;
  client_id: string;
  session_id: string;
  platform: TelemetryPlatform;
  app_version: string;
  is_dev: boolean;
  ts: number;
  props: Record<string, unknown>;
}

const DEFAULT_TELEMETRY_ENDPOINT = "https://spacebit.cn/meeting-scribe/api/telemetry/events";
const CLIENT_ID_STORAGE_KEY = "ms_telemetry_client_id";
const MAX_QUEUE_SIZE = 40;
const AUTO_FLUSH_THRESHOLD = 8;
const FLUSH_INTERVAL_MS = 4000;

const ALLOWED_CLIENT_PROP_KEYS = new Set<string>([
  "mode",
  "trigger",
  "engine",
  "diarizer",
  "provider",
  "format",
  "theme",
  "accent",
  "live_mode",
  "fast_finalized",
  "auto_record",
  "has_local_engine",
  "model_cached",
  "silent_warning",
  "mic_silent",
  "remote_silent",
  "permission_error",
  "audio_sec",
  "elapsed_sec",
  "summary_elapsed_sec",
  "rtf",
  "segments_count",
  "speakers_count",
  "echo_filtered",
  "action_items_count",
  "decisions_count",
  "vp_hits",
  "vp_total_saved",
  "vp_upgraded",
  "vp_is_merge",
  "vp_source",
  "stage",
  "error_code",
  "rating",
  "tags",
  "note",
  "profession",
  "success",
]);

function generateAnonymousId(prefix = ""): string {
  try {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return `${prefix}${crypto.randomUUID().replace(/-/g, "")}`;
    }
  } catch {
    // Fallback below
  }
  const rand = Math.random().toString(36).slice(2, 12) + Date.now().toString(36);
  return `${prefix}${rand}`;
}

export function getOrCreateAnonymousClientId(): string {
  try {
    if (typeof localStorage !== "undefined") {
      const existing = localStorage.getItem(CLIENT_ID_STORAGE_KEY);
      if (existing && /^[A-Za-z0-9_-]{8,64}$/.test(existing)) {
        return existing;
      }
      const fresh = generateAnonymousId("ms_");
      localStorage.setItem(CLIENT_ID_STORAGE_KEY, fresh);
      return fresh;
    }
  } catch {
    // Fallback ephemeral id
  }
  return generateAnonymousId("ms_");
}

export function classifySafeErrorCode(err: unknown): string {
  const msg = String(err instanceof Error ? err.message : err || "").toLowerCase();
  if (!msg) return "unknown";
  if (msg.includes("cancel") || msg.includes("取消")) return "cancelled";
  if (msg.includes("permission") || msg.includes("权限") || msg.includes("拒绝") || msg.includes("denied")) {
    return "permission_denied";
  }
  if (msg.includes("timeout") || msg.includes("超时") || msg.includes("aborted")) return "timeout";
  if (msg.includes("无声") || msg.includes("静音") || msg.includes("未检测到人声") || msg.includes("silent")) {
    return "silent_audio";
  }
  if (msg.includes("8765") && (msg.includes("占用") || msg.includes("旧版本"))) return "port_conflict";
  if (msg.includes("failed to fetch") || msg.includes("network") || msg.includes("econnrefused") || msg.includes("无法连接")) {
    return "engine_or_network_unreachable";
  }
  if (msg.includes("模型") && (msg.includes("下载") || msg.includes("失败"))) return "model_download_failed";
  if (msg.includes("python") || msg.includes("uv") || msg.includes("venv")) return "python_env_failed";
  if (msg.includes("pip") || msg.includes("镜像")) return "pip_install_failed";
  const httpMatch = msg.match(/\b(4\d\d|5\d\d)\b/);
  if (httpMatch) return `http_${httpMatch[1]}`;
  return "runtime_error";
}

export function sanitizeTelemetryProps(
  eventName: TelemetryEventName,
  rawProps?: Record<string, unknown>
): Record<string, unknown> {
  if (!rawProps) return {};
  const clean: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(rawProps)) {
    if (!ALLOWED_CLIENT_PROP_KEYS.has(k) || v === undefined || v === null) continue;
    if (k === "note") {
      if (eventName !== "feedback_submitted" || typeof v !== "string") continue;
      const trimmed = v.replace(/\s+/g, " ").trim().slice(0, 160);
      if (trimmed) clean[k] = trimmed;
      continue;
    }
    if (typeof v === "boolean") {
      clean[k] = v;
    } else if (typeof v === "number" && Number.isFinite(v)) {
      clean[k] = Math.round(v * 1000) / 1000;
    } else if (typeof v === "string") {
      const s = v.trim().slice(0, 64);
      if (s) clean[k] = s;
    } else if (k === "tags" && Array.isArray(v)) {
      clean[k] = v
        .filter((x): x is string => typeof x === "string" && x.trim().length > 0)
        .map((x) => x.trim().slice(0, 32))
        .slice(0, 6);
    }
  }
  return clean;
}

class TelemetryClient {
  private enabled = true;
  private endpoint = DEFAULT_TELEMETRY_ENDPOINT;
  private platform: TelemetryPlatform = "unknown";
  private appVersion = "";
  private isDev = false;
  private clientId = "";
  private sessionId = generateAnonymousId("s_");
  private queue: TelemetryEventPayload[] = [];
  private flushTimer: ReturnType<typeof setTimeout> | null = null;
  private listenersBound = false;

  configure(opts: {
    enabled?: boolean;
    endpoint?: string;
    platform?: TelemetryPlatform;
    appVersion?: string;
    isDev?: boolean;
  }): void {
    if (typeof opts.enabled === "boolean") {
      this.enabled = opts.enabled;
      if (!this.enabled) {
        this.queue = [];
        this.clearTimer();
      }
    }
    if (opts.endpoint) this.endpoint = opts.endpoint;
    if (opts.platform) this.platform = opts.platform;
    if (typeof opts.appVersion === "string") this.appVersion = opts.appVersion;
    if (typeof opts.isDev === "boolean") this.isDev = opts.isDev;
    this.bindLifecycleListeners();
  }

  isEnabled(): boolean {
    return this.enabled;
  }

  track(eventName: TelemetryEventName, props?: Record<string, unknown>, immediate = false): void {
    if (!this.enabled) return;
    if (!this.clientId) {
      this.clientId = getOrCreateAnonymousClientId();
    }
    const payload: TelemetryEventPayload = {
      event_name: eventName,
      client_id: this.clientId,
      session_id: this.sessionId,
      platform: this.platform,
      app_version: this.appVersion,
      is_dev: this.isDev,
      ts: Math.floor(Date.now() / 1000),
      props: sanitizeTelemetryProps(eventName, props),
    };
    this.queue.push(payload);
    if (this.queue.length > MAX_QUEUE_SIZE) {
      this.queue.splice(0, this.queue.length - MAX_QUEUE_SIZE);
    }

    if (immediate || this.queue.length >= AUTO_FLUSH_THRESHOLD) {
      void this.flush(false);
    } else if (this.flushTimer === null) {
      this.flushTimer = setTimeout(() => {
        this.flushTimer = null;
        void this.flush(false);
      }, FLUSH_INTERVAL_MS);
    }
  }

  async flush(useKeepalive = false): Promise<void> {
    this.clearTimer();
    if (!this.enabled || this.queue.length === 0) return;
    if (typeof fetch !== "function") {
      this.queue = [];
      return;
    }

    const batch = this.queue.splice(0, 50);
    const body = JSON.stringify({ events: batch });
    try {
      await fetch(this.endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
        keepalive: useKeepalive,
      });
    } catch {
      // Strictly non-blocking & silent on offline/network failures
    }
  }

  private clearTimer(): void {
    if (this.flushTimer !== null) {
      clearTimeout(this.flushTimer);
      this.flushTimer = null;
    }
  }

  private bindLifecycleListeners(): void {
    if (this.listenersBound || typeof window === "undefined") return;
    this.listenersBound = true;
    window.addEventListener("pagehide", () => {
      void this.flush(true);
    });
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "hidden") {
          void this.flush(true);
        }
      });
    }
  }

  /** Exposed for unit tests only. */
  _resetForTest(): void {
    this.clearTimer();
    this.queue = [];
    this.enabled = true;
    this.endpoint = DEFAULT_TELEMETRY_ENDPOINT;
    this.platform = "unknown";
    this.appVersion = "";
    this.isDev = false;
    this.clientId = "";
    this.sessionId = generateAnonymousId("s_");
  }
}

export const telemetry = new TelemetryClient();
