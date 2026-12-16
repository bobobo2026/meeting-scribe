"""Tests for Google AI Studio (Gemini) and OpenAI-compatible remote cloud ASR."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from fastapi.testclient import TestClient

import app.main as main_mod
import app.transcriber as transcriber_mod
from app.analyzer import _resolve_chat_completions_url
from app.audio_utils import SAMPLE_RATE, write_wav_float32
from app.diarizer import VoiceprintStore
from app.transcriber import (
    _parse_llm_asr_segments,
    resolve_remote_asr_target,
    transcribe_track_remote,
)


def _synth_voice(duration_sec: float, f0_hz: float = 150.0, amplitude: float = 0.25) -> np.ndarray:
    t = np.linspace(0.0, duration_sec, int(duration_sec * SAMPLE_RATE), endpoint=False)
    sig = (
        0.6 * np.sin(2.0 * np.pi * f0_hz * t)
        + 0.3 * np.sin(2.0 * np.pi * f0_hz * 2 * t)
        + 0.1 * np.sin(2.0 * np.pi * f0_hz * 3 * t)
    )
    env = 0.7 + 0.3 * np.sin(2.0 * np.pi * 4.0 * t)
    return (sig * env * amplitude).astype(np.float32)


def test_resolve_remote_asr_target_variants() -> None:
    assert resolve_remote_asr_target(
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-2.5-flash",
    ) == (
        "chat_audio",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-2.5-flash",
    )

    assert resolve_remote_asr_target(
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "gemini-2.5-flash",
    ) == (
        "chat_audio",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-2.5-flash",
    )

    assert resolve_remote_asr_target(
        "https://generativelanguage.googleapis.com/v1beta",
        "gemini-2.5-flash",
    ) == (
        "gemini_native",
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        "gemini-2.5-flash",
    )

    assert resolve_remote_asr_target(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        "models/gemini-2.5-flash",
    ) == (
        "gemini_native",
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        "gemini-2.5-flash",
    )

    assert resolve_remote_asr_target(
        "https://my-relay.example.com/v1",
        "gemini-2.5-flash",
    ) == (
        "chat_audio",
        "https://my-relay.example.com/v1/chat/completions",
        "gemini-2.5-flash",
    )

    assert resolve_remote_asr_target(
        "https://api.siliconflow.cn/v1",
        "FunAudioLLM/SenseVoiceSmall",
    ) == (
        "whisper_audio",
        "https://api.siliconflow.cn/v1/audio/transcriptions",
        "FunAudioLLM/SenseVoiceSmall",
    )

    assert resolve_remote_asr_target(
        "https://api.openai.com/v1/audio/transcriptions",
        "whisper-1",
    ) == (
        "whisper_audio",
        "https://api.openai.com/v1/audio/transcriptions",
        "whisper-1",
    )

    assert resolve_remote_asr_target("", "gemini-2.5-flash") == (
        "chat_audio",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-2.5-flash",
    )


def test_resolve_chat_completions_url() -> None:
    assert (
        _resolve_chat_completions_url("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert (
        _resolve_chat_completions_url("https://generativelanguage.googleapis.com/v1beta/openai/")
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert (
        _resolve_chat_completions_url("https://generativelanguage.googleapis.com/v1beta")
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert (
        _resolve_chat_completions_url("https://api.deepseek.com/v1")
        == "https://api.deepseek.com/v1/chat/completions"
    )


def test_parse_llm_asr_segments_formats() -> None:
    # 1) Markdown-fenced JSON with MM:SS timestamps
    raw = '```json\n{"segments":[{"start":"00:01.2","end":"00:04.5","text":"大家好，我们开始评审。"},{"start":5.0,"end":8.2,"text":"明天上午发布。"}]}\n```'
    segs = _parse_llm_asr_segments(raw, chunk_dur=10.0)
    assert len(segs) == 2
    assert segs[0] == {"start": 1.2, "end": 4.5, "text": "大家好，我们开始评审。"}
    assert segs[1] == {"start": 5.0, "end": 8.2, "text": "明天上午发布。"}

    # 2) Silence placeholder returns []
    assert _parse_llm_asr_segments('{"segments":[]}', chunk_dur=5.0) == []
    assert _parse_llm_asr_segments("无语音", chunk_dur=5.0) == []

    # 3) Timestamped lines fallback
    lines = "[00:00 - 00:03] 先对齐一下接口方案\n[00:03.5 - 00:07] 没问题我来跟进"
    segs2 = _parse_llm_asr_segments(lines, chunk_dur=8.0)
    assert len(segs2) == 2
    assert segs2[0]["start"] == 0.0 and segs2[0]["end"] == 3.0
    assert segs2[1]["start"] == 3.5 and segs2[1]["end"] == 7.0

    # 4) Plain text fallback
    segs3 = _parse_llm_asr_segments("这是一段普通文本转写。", chunk_dur=4.0)
    assert segs3 == [{"start": 0.0, "end": 4.0, "text": "这是一段普通文本转写。"}]


def test_transcribe_track_remote_google_ai_studio_openai_and_native(tmp_path: Path, monkeypatch) -> None:
    # Build 6s audio: 2s silence + 2.5s speech + 1.5s silence
    audio = np.concatenate(
        [
            np.zeros(int(SAMPLE_RATE * 2.0), dtype=np.float32),
            _synth_voice(2.5),
            np.zeros(int(SAMPLE_RATE * 1.5), dtype=np.float32),
        ]
    )
    wav_path = write_wav_float32(tmp_path / "sample.wav", audio)

    captured_requests: list[dict[str, Any]] = []
    call_count = {"chat": 0}

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": body,
            }
        )
        if request.url.path.endswith("/chat/completions"):
            call_count["chat"] += 1
            # First call simulates 400 on response_format to verify automatic retry fallback
            if call_count["chat"] == 1 and "response_format" in body:
                return httpx.Response(400, json={"error": {"message": "response_format not supported"}})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"segments": [{"start": 0.2, "end": 2.1, "text": "谷歌 AI Studio 转写成功。"}]},
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                },
            )
        if ":generateContent" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {"segments": [{"start": 0.1, "end": 2.0, "text": "原生 Gemini 接口转写成功。"}]},
                                            ensure_ascii=False,
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"error": {"message": "not found"}})

    transport = httpx.MockTransport(_mock_handler)
    real_async_client = httpx.AsyncClient

    def _patched_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(transcriber_mod.httpx, "AsyncClient", _patched_async_client)

    # 1) OpenAI-compatible Google AI Studio endpoint (exact URL from user screenshot)
    progress_events: list[dict[str, Any]] = []
    segs_oai = asyncio.run(
        transcribe_track_remote(
            wav_path,
            api_base="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            api_key="AIzaSy-test-key",
            model="gemini-2.5-flash",
            language="zh",
            progress_cb=progress_events.append,
        )
    )
    assert len(segs_oai) == 1
    assert segs_oai[0]["text"] == "谷歌 AI Studio 转写成功。"
    # Speech starts at 2.0s (padded by 0.8s to ~1.2s), so shifted start must be >= 1.2s
    assert segs_oai[0]["start"] >= 1.2
    assert segs_oai[0]["end"] <= 6.0
    assert len(progress_events) == 1
    assert captured_requests[0]["url"] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert captured_requests[0]["headers"]["authorization"] == "Bearer AIzaSy-test-key"
    content_parts = captured_requests[0]["body"]["messages"][0]["content"]
    assert content_parts[1]["type"] == "input_audio"
    assert content_parts[1]["input_audio"]["format"] == "wav"
    assert len(content_parts[1]["input_audio"]["data"]) > 100
    assert "response_format" not in captured_requests[1]["body"]

    # 2) Native Gemini :generateContent endpoint
    captured_requests.clear()
    segs_native = asyncio.run(
        transcribe_track_remote(
            wav_path,
            api_base="https://generativelanguage.googleapis.com/v1beta",
            api_key="AIzaSy-native-key",
            model="gemini-2.5-flash",
            language="zh",
        )
    )
    assert len(segs_native) == 1
    assert segs_native[0]["text"] == "原生 Gemini 接口转写成功。"
    assert (
        captured_requests[0]["url"]
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )
    assert captured_requests[0]["headers"]["x-goog-api-key"] == "AIzaSy-native-key"
    parts = captured_requests[0]["body"]["contents"][0]["parts"]
    assert parts[1]["inline_data"]["mime_type"] == "audio/wav"


def test_gemini_merges_short_pauses_and_carries_cross_chunk_context_at_120s(
    tmp_path: Path, monkeypatch
) -> None:
    # 1) 2s speech + 5s silence + 2s speech -> must stay ONE merged chunk (not chopped into 1.5s fragments)
    paused = np.concatenate(
        [
            _synth_voice(2.0),
            np.zeros(int(SAMPLE_RATE * 5.0), dtype=np.float32),
            _synth_voice(2.0),
        ]
    )
    paused_wav = write_wav_float32(tmp_path / "paused.wav", paused)

    # 2) 150s continuous speech -> must split into 2 chunks <= 120s, and chunk 2 must carry chunk 1 context
    long_speech = _synth_voice(150.0)
    long_wav = write_wav_float32(tmp_path / "long_150s.wav", long_speech)

    prompts_seen: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["messages"][0]["content"][0]["text"]
        prompts_seen.append(prompt_text)
        idx = len(prompts_seen)
        text = "第一分钟讨论了 Gemini 上下文与声纹方案。" if idx <= 2 else "第二分钟继续确认上线排期。"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"segments": [{"start": 0.5, "end": 4.5, "text": text}]},
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(_mock_handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        transcriber_mod.httpx,
        "AsyncClient",
        lambda *a, **kw: real_async_client(*a, **{**kw, "transport": transport}),
    )

    segs_paused = asyncio.run(
        transcribe_track_remote(
            paused_wav,
            api_base="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            api_key="AIzaSy-test",
            model="gemini-2.5-flash",
            language="zh",
        )
    )
    assert len(segs_paused) == 1
    assert len(prompts_seen) == 1  # Merged into a single API call!

    prompts_seen.clear()
    segs_long = asyncio.run(
        transcribe_track_remote(
            long_wav,
            api_base="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            api_key="AIzaSy-test",
            model="gemini-2.5-flash",
            language="zh",
        )
    )
    assert len(prompts_seen) == 2
    assert len(segs_long) == 2
    assert "前文上下文" not in prompts_seen[0]
    assert "前文上下文" in prompts_seen[1]
    assert "第一分钟讨论了 Gemini 上下文与声纹方案。" in prompts_seen[1]


def test_live_batch_and_native_process_use_cloud_asr_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", VoiceprintStore(tmp_path / "voiceprints.json"))

    session_id = "rec_cloud_aistudio_01"
    session_dir = tmp_path / "recordings" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    voice = _synth_voice(3.0)
    write_wav_float32(session_dir / "mic.wav", voice)
    write_wav_float32(session_dir / "mixed.wav", voice)

    def _fail_if_local_called(*_args: Any, **_kwargs: Any):
        raise AssertionError("transcribe_track_local must not be called when cloud asrConfig is enabled")

    remote_calls: list[dict[str, Any]] = []

    async def _fake_remote(
        wav_path: str | Path,
        api_base: str,
        api_key: str,
        model: str = "whisper-1",
        language: str = "zh",
        progress_cb=None,
        control_cb=None,
        initial_context: str = "",
    ):
        remote_calls.append({"api_base": api_base, "api_key": api_key, "model": model, "language": language})
        return [{"start": 0.2, "end": 2.4, "text": "正在使用谷歌 AI Studio 赠金转写。"}]

    monkeypatch.setattr(main_mod, "transcribe_track_local", _fail_if_local_called)
    monkeypatch.setattr(main_mod, "transcribe_track_remote", _fake_remote)

    asr_cfg = {
        "mode": "cloud",
        "apiBase": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "apiKey": "AIzaSy-fake",
        "model": "gemini-2.5-flash",
    }

    with TestClient(main_mod.app) as client:
        # 1) Live batch endpoint uses cloud ASR when asrConfig is provided
        live_resp = client.post(
            "/api/transcribe-live-native-batch",
            json={
                "sessionId": session_id,
                "mode": "mic_only",
                "micCursorSec": 0.0,
                "remoteCursorSec": 0.0,
                "language": "zh",
                "myName": "我",
                "isFinal": True,
                "asrConfig": asr_cfg,
            },
        )
        assert live_resp.status_code == 200
        assert len(live_resp.json()["micSegments"]) == 1
        assert "谷歌 AI Studio" in live_resp.json()["micSegments"][0]["text"]

        # 2) Full native process endpoint uses cloud ASR
        proc_resp = client.post(
            "/api/meetings/process-native",
            json={
                "sessionId": session_id,
                "title": "AI Studio 测试会",
                "mode": "mic_only",
                "language": "zh",
                "myName": "我",
                "asrConfig": asr_cfg,
            },
        )
        assert proc_resp.status_code == 200
        data = proc_resp.json()
        assert data["telemetryMeta"]["engine"] == "cloud"
        assert len(data["segments"]) == 1
        assert len(remote_calls) == 2
        assert remote_calls[0]["model"] == "gemini-2.5-flash"
