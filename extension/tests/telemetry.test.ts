import { afterEach, describe, expect, it, vi } from "vitest";
import { classifySafeErrorCode, sanitizeTelemetryProps, telemetry } from "../src/shared/telemetry";

describe("privacy-first telemetry client", () => {
  afterEach(() => {
    telemetry._resetForTest();
    vi.restoreAllMocks();
  });

  it("strips forbidden privacy fields and only permits whitelisted keys", () => {
    const clean = sanitizeTelemetryProps("transcribe_complete", {
      mode: "dual",
      engine: "mlx-whisper",
      rtf: 0.123456,
      segments_count: 42,
      transcript: "绝密会议正文",
      text: "私密内容",
      speaker: "王总",
      apiKey: "sk-1234567890",
      filePath: "/Users/alice/meeting.wav",
      note: "should not appear on non-feedback events",
    });

    expect(clean).toEqual({
      mode: "dual",
      engine: "mlx-whisper",
      rtf: 0.123,
      segments_count: 42,
    });
    expect(clean).not.toHaveProperty("transcript");
    expect(clean).not.toHaveProperty("text");
    expect(clean).not.toHaveProperty("speaker");
    expect(clean).not.toHaveProperty("apiKey");
    expect(clean).not.toHaveProperty("note");
  });

  it("allows short note and whitelisted tags only on feedback_submitted", () => {
    const clean = sanitizeTelemetryProps("feedback_submitted", {
      rating: "down",
      tags: ["typos", "wrong_speaker"],
      note: "  第二位发言人分错了几句  ",
      transcript: "forbidden",
    });
    expect(clean).toEqual({
      rating: "down",
      tags: ["typos", "wrong_speaker"],
      note: "第二位发言人分错了几句",
    });
  });

  it("respects opt-out switch and sends zero requests when disabled", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true });
    vi.stubGlobal("fetch", fetchMock);

    telemetry.configure({
      enabled: false,
      platform: "macos",
      appVersion: "0.4.8",
      endpoint: "https://example.test/api/telemetry/events",
    });

    telemetry.track("studio_open", { theme: "dark" }, true);
    telemetry.track("record_start", { mode: "dual" }, true);
    await telemetry.flush();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("batches and posts sanitized payload when enabled and stays silent on network error", async () => {
    const fetchMock = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({ ok: true });
    vi.stubGlobal("fetch", fetchMock);

    telemetry.configure({
      enabled: true,
      platform: "windows",
      appVersion: "0.4.8",
      isDev: true,
      endpoint: "https://example.test/api/telemetry/events",
    });

    // Offline failure should not throw
    telemetry.track("studio_open", { theme: "light", secretKey: "never" }, true);
    await telemetry.flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Next call succeeds with clean JSON body
    telemetry.track("export_clicked", { format: "wechat_actions" }, true);
    await telemetry.flush();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const body = JSON.parse(String(fetchMock.mock.calls[1][1]?.body || "{}"));
    expect(body.events).toHaveLength(1);
    expect(body.events[0].event_name).toBe("export_clicked");
    expect(body.events[0].platform).toBe("windows");
    expect(body.events[0].is_dev).toBe(true);
    expect(body.events[0].props).toEqual({ format: "wechat_actions" });
  });

  it("classifies raw error strings into privacy-safe enum codes", () => {
    expect(classifySafeErrorCode(new Error("麦克风权限被拒绝"))).toBe("permission_denied");
    expect(classifySafeErrorCode(new Error("Failed to fetch http://127.0.0.1:8765"))).toBe("engine_or_network_unreachable");
    expect(classifySafeErrorCode(new Error("请求超时 timeout"))).toBe("timeout");
    expect(classifySafeErrorCode(new Error("云端返回 HTTP 502"))).toBe("http_502");
  });

  it("profession events only carry the preset id and success flag (never prompts or summaries)", () => {
    expect(
      sanitizeTelemetryProps("custom_summary_generated", {
        profession: "teacher",
        success: true,
        prompt: "请根据这节课的录音…",
        templatePrompt: "【课程内容】",
        templateName: "家长课后反馈",
        content: "小明家长您好",
        customLabel: "律师",
      })
    ).toEqual({ profession: "teacher", success: true });
    expect(sanitizeTelemetryProps("profession_selected", { profession: "sales", note: "x" })).toEqual({
      profession: "sales",
    });
  });
});
