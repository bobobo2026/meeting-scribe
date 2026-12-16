import { describe, expect, it } from "vitest";
import {
  buildMultimodalAsrPrompt,
  buildTailContextHint,
  parseLlmAsrSegments,
  resolveChatCompletionsUrl,
  resolveRemoteAsrTarget,
} from "../src/shared/cloudAsr";

describe("resolveRemoteAsrTarget", () => {
  it("routes Google AI Studio OpenAI-compatible URLs to chat_audio without duplicating paths", () => {
    expect(
      resolveRemoteAsrTarget(
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-2.5-flash"
      )
    ).toEqual({
      protocol: "chat_audio",
      url: "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
      model: "gemini-2.5-flash",
    });

    expect(
      resolveRemoteAsrTarget(
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "gemini-2.5-flash"
      )
    ).toEqual({
      protocol: "chat_audio",
      url: "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
      model: "gemini-2.5-flash",
    });
  });

  it("routes native Google AI Studio URLs to gemini_native generateContent", () => {
    expect(
      resolveRemoteAsrTarget("https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-flash")
    ).toEqual({
      protocol: "gemini_native",
      url: "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
      model: "gemini-2.5-flash",
    });

    expect(
      resolveRemoteAsrTarget(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        "models/gemini-2.5-flash"
      )
    ).toEqual({
      protocol: "gemini_native",
      url: "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
      model: "gemini-2.5-flash",
    });
  });

  it("keeps standard OpenAI/SiliconFlow Whisper endpoints on whisper_audio", () => {
    expect(
      resolveRemoteAsrTarget("https://api.siliconflow.cn/v1", "FunAudioLLM/SenseVoiceSmall")
    ).toEqual({
      protocol: "whisper_audio",
      url: "https://api.siliconflow.cn/v1/audio/transcriptions",
      model: "FunAudioLLM/SenseVoiceSmall",
    });

    expect(
      resolveRemoteAsrTarget("https://api.openai.com/v1/audio/transcriptions", "whisper-1")
    ).toEqual({
      protocol: "whisper_audio",
      url: "https://api.openai.com/v1/audio/transcriptions",
      model: "whisper-1",
    });
  });
});

describe("resolveChatCompletionsUrl", () => {
  it("normalizes Google AI Studio and OpenAI-compatible chat URLs", () => {
    expect(
      resolveChatCompletionsUrl("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
    ).toBe("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions");
    expect(resolveChatCompletionsUrl("https://generativelanguage.googleapis.com/v1beta/openai/")).toBe(
      "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    );
    expect(resolveChatCompletionsUrl("https://generativelanguage.googleapis.com/v1beta")).toBe(
      "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    );
    expect(resolveChatCompletionsUrl("https://api.deepseek.com/v1")).toBe(
      "https://api.deepseek.com/v1/chat/completions"
    );
  });
});

describe("parseLlmAsrSegments", () => {
  it("parses fenced JSON segments with MM:SS and numeric timestamps", () => {
    const raw =
      '```json\n{"segments":[{"start":"00:01.5","end":"00:04.2","text":"我们今天同步一下排期。"},{"start":5,"end":7.8,"text":"好的没问题。"}]}\n```';
    expect(parseLlmAsrSegments(raw, 10)).toEqual([
      { start: 1.5, end: 4.2, text: "我们今天同步一下排期。" },
      { start: 5, end: 7.8, text: "好的没问题。" },
    ]);
  });

  it("drops silence placeholders and parses fallback timestamped lines", () => {
    expect(parseLlmAsrSegments('{"segments":[]}', 6)).toEqual([]);
    expect(parseLlmAsrSegments("无语音", 6)).toEqual([]);
    expect(parseLlmAsrSegments("[00:00 - 00:03] 方案已确认\n[00:03 - 00:06] 明天上线", 8)).toEqual([
      { start: 0, end: 3, text: "方案已确认" },
      { start: 3, end: 6, text: "明天上线" },
    ]);
  });

  it("builds bounded cross-chunk context hints and injects them into the prompt", () => {
    const hint = buildTailContextHint([
      { text: "我们先同步一下后端接口。" },
      { text: "Google AI Studio 的模型名用 gemini-2.5-flash。" },
    ]);
    expect(hint).toContain("gemini-2.5-flash");
    const promptWithCtx = buildMultimodalAsrPrompt("zh", 120, hint);
    expect(promptWithCtx).toContain("总时长 120.0 秒");
    expect(promptWithCtx).toContain("前文上下文");
    expect(promptWithCtx).toContain("gemini-2.5-flash");
    expect(buildMultimodalAsrPrompt("zh", 120)).not.toContain("前文上下文");
  });
});
