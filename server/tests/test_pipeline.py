"""Tests for server audio utils, diarization, echo suppression, voiceprint store, and analyzer."""

from __future__ import annotations

import asyncio
from pathlib import Path

import numpy as np

from fastapi.testclient import TestClient

import app.main as main_mod
from app.analyzer import analyze_meeting, compute_speaker_stats
from app.audio_utils import (
    SAMPLE_RATE,
    detect_speech_activity,
    extract_speech_regions,
    filter_echo_segments,
    suppress_acoustic_echo_bleed,
    write_wav_float32,
)
from app.diarizer import (
    VoiceprintStore,
    assign_remote_speakers,
    extract_speaker_embedding,
)
from app.transcriber import _is_hallucination, _is_implausible_segment


def _synth_voice(
    duration_sec: float,
    f0_hz: float,
    formant_hz: float,
    amplitude: float = 0.25,
    sr: int = SAMPLE_RATE,
) -> np.ndarray:
    """Synthesize a voiced harmonic tone shaped by a resonant spectral peak to mimic distinct timbres."""
    t = np.linspace(0.0, duration_sec, int(duration_sec * sr), endpoint=False)
    signal = np.zeros_like(t, dtype=np.float32)
    for k in range(1, 14):
        freq = f0_hz * k
        if freq >= sr / 2 - 200:
            break
        # Resonant weighting around formant_hz
        weight = np.exp(-0.5 * ((freq - formant_hz) / 380.0) ** 2) + 0.15 / k
        signal += (weight * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)
    # Amplitude envelope so it has speech-like modulation
    env = 0.7 + 0.3 * np.sin(2.0 * np.pi * 3.5 * t)
    signal = signal * env
    peak = float(np.max(np.abs(signal))) or 1.0
    return (signal / peak * amplitude).astype(np.float32)


def test_detect_speech_activity_and_echo_suppression() -> None:
    silence = np.zeros(SAMPLE_RATE * 2, dtype=np.float32)
    assert detect_speech_activity(silence) is False

    voice = _synth_voice(2.0, f0_hz=135.0, formant_hz=900.0, amplitude=0.2)
    assert detect_speech_activity(voice) is True

    # Simulate speaker bleed: remote plays voice loudly, mic picks up quiet duplicate
    remote_samples = np.concatenate(
        [
            _synth_voice(3.0, f0_hz=190.0, formant_hz=1400.0, amplitude=0.45),
            np.zeros(SAMPLE_RATE * 3, dtype=np.float32),
        ]
    )
    mic_samples = np.concatenate(
        [
            _synth_voice(3.0, f0_hz=190.0, formant_hz=1400.0, amplitude=0.12),
            _synth_voice(3.0, f0_hz=120.0, formant_hz=750.0, amplitude=0.35),
        ]
    )

    remote_segs = [{"start": 0.0, "end": 2.8, "text": "下周三之前把接口联调文档同步给大家"}]
    mic_segs = [
        {"start": 0.1, "end": 2.9, "text": "下周三之前把接口联调文档同步大家"},
        {"start": 3.1, "end": 5.8, "text": "好的我这边明天上午先提交前端代码"},
    ]

    kept, dropped = filter_echo_segments(mic_segs, remote_segs, mic_samples, remote_samples)
    assert dropped == 1
    assert len(kept) == 1
    assert "前端代码" in kept[0]["text"]


def test_diarization_separates_two_distinct_voices_and_voiceprint_store(tmp_path: Path) -> None:
    # Build 4 segments alternating between Speaker A (low pitch) and Speaker B (higher pitch + formant)
    seg_len = 2.0
    a1 = _synth_voice(seg_len, f0_hz=115.0, formant_hz=720.0, amplitude=0.3)
    b1 = _synth_voice(seg_len, f0_hz=235.0, formant_hz=1650.0, amplitude=0.3)
    a2 = _synth_voice(seg_len, f0_hz=118.0, formant_hz=740.0, amplitude=0.28)
    b2 = _synth_voice(seg_len, f0_hz=232.0, formant_hz=1620.0, amplitude=0.32)
    combined = np.concatenate([a1, b1, a2, b2])

    segments = [
        {"start": 0.0, "end": 2.0, "text": "先看下本周的产品排期"},
        {"start": 2.0, "end": 4.0, "text": "设计稿今天下午可以全部定稿"},
        {"start": 4.0, "end": 6.0, "text": "好那明天早上就开始前端开发"},
        {"start": 6.0, "end": 8.0, "text": "我周五负责完整走查测试"},
    ]

    store = VoiceprintStore(tmp_path / "voiceprints.json")
    labeled, embs = assign_remote_speakers(
        combined, segments, expected_speakers=2, voiceprint_store=store
    )
    assert len(labeled) == 4
    assert labeled[0]["speaker"] == labeled[2]["speaker"]
    assert labeled[1]["speaker"] == labeled[3]["speaker"]
    assert labeled[0]["speaker"] != labeled[1]["speaker"]
    assert len(embs) == 2

    # Register speaker B as "李四" and verify future recognition hits "李四"
    spk_b = labeled[1]["speaker"]
    saved = store.upsert_voiceprint("李四", embs[spk_b], updated_at="2026-12-07T08:00:00Z")
    assert saved["name"] == "李四"
    assert len(store.list_voiceprints()) == 1

    emb_b_probe = extract_speaker_embedding(b1)
    matched, score = store.match_embedding(emb_b_probe, threshold=0.80)
    assert matched == "李四"
    assert score >= 0.80


def test_heuristic_analyzer_extracts_decisions_actions_and_stats() -> None:
    segments = [
        {
            "start": 0.0,
            "end": 6.0,
            "speaker": "我",
            "source": "mic",
            "text": "我们今天确定采用双轨录制方案，先发布第一版Chrome插件。",
        },
        {
            "start": 6.5,
            "end": 14.5,
            "speaker": "参会人 A",
            "source": "remote",
            "text": "没问题，我负责明天提交后端转写接口并完成声纹测试。",
        },
        {
            "start": 15.0,
            "end": 21.0,
            "speaker": "参会人 B",
            "source": "remote",
            "text": "好，我周五前跟进导出Markdown和SRT格式联调。",
        },
    ]
    stats = compute_speaker_stats(segments, total_duration=21.0)
    assert len(stats) == 3
    assert stats[0]["speaker"] == "参会人 A"

    analysis = asyncio.run(
        analyze_meeting("产品评审会", segments, duration=21.0, llm_config=None)
    )
    assert analysis["provider"] == "local-heuristic"
    assert "产品评审会" in analysis["summary"]
    assert any("双轨录制" in d for d in analysis["keyDecisions"])
    assert len(analysis["actionItems"]) >= 2
    assert any(item["owner"] == "参会人 A" for item in analysis["actionItems"])


def test_native_endpoints_live_process_and_audio_stream(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", VoiceprintStore(tmp_path / "voiceprints.json"))

    session_id = "rec_test_20261207_01"
    session_dir = tmp_path / "recordings" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    # First 2s silence (for live-native silence check), next 2s speech
    silence = np.zeros(SAMPLE_RATE * 2, dtype=np.float32)
    mic_voice = np.concatenate(
        [silence, _synth_voice(2.0, f0_hz=125.0, formant_hz=780.0, amplitude=0.3)]
    )
    remote_voice = np.concatenate(
        [_synth_voice(2.0, f0_hz=220.0, formant_hz=1550.0, amplitude=0.3), silence]
    )
    mixed_voice = np.clip(mic_voice + remote_voice, -1.0, 1.0)

    mic_path = write_wav_float32(session_dir / "mic.wav", mic_voice)
    remote_path = write_wav_float32(session_dir / "remote.wav", remote_voice)
    write_wav_float32(session_dir / "mixed.wav", mixed_voice)

    def fake_transcribe(wav_path: str | Path, language: str = "zh", **_kwargs):
        p = Path(wav_path)
        if p == mic_path:
            return [{"start": 2.1, "end": 3.8, "text": "好的，我这边负责前端联调并明天提交。"}]
        if p == remote_path:
            return [{"start": 0.2, "end": 1.9, "text": "我们确定今天下午先把原生录音方案定下来。"}]
        return []

    monkeypatch.setattr(main_mod, "transcribe_track_local", fake_transcribe)

    client = TestClient(main_mod.app)

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    health_data = health_resp.json()
    assert health_data["status"] == "ok"
    assert health_data["nativeSupport"] is True

    live_silence_resp = client.post(
        "/api/transcribe-live-native",
        json={"sessionId": session_id, "source": "mic", "startSec": 0.0, "endSec": 1.8, "language": "zh"},
    )
    assert live_silence_resp.status_code == 200
    assert live_silence_resp.json() == {"segments": []}

    proc_resp = client.post(
        "/api/meetings/process-native",
        json={
            "sessionId": session_id,
            "title": "原生双轨联调测试",
            "mode": "dual",
            "language": "zh",
            "myName": "我",
        },
    )
    assert proc_resp.status_code == 200
    proc_data = proc_resp.json()
    assert proc_data["nativeSessionId"] == session_id
    assert proc_data["audioUrl"] == f"/api/native-recordings/{session_id}/audio"
    assert len(proc_data["segments"]) == 2
    speakers = {seg["speaker"] for seg in proc_data["segments"]}
    assert "我" in speakers
    assert len(proc_data["speakerStats"]) == 2
    assert proc_data["analysis"]["summary"]

    audio_resp = client.get(proc_data["audioUrl"])
    assert audio_resp.status_code == 200
    assert audio_resp.content[:4] == b"RIFF"


def test_whisper_hallucination_and_vad_filters() -> None:
    # Isolated 30ms click in 12s silence should not trigger speech VAD
    click_only = np.zeros(SAMPLE_RATE * 12, dtype=np.float32)
    click_only[10000:10480] = 0.03
    assert detect_speech_activity(click_only) is False

    # Famous YouTube / subtitle hallucinations must be rejected
    assert _is_hallucination("请不吝点赞 订阅 转发 打赏支持明镜与点点栏目") is True
    assert _is_hallucination("请使用简体中文字幕提供的支持明镜与点点栏目") is True
    assert _is_hallucination("谢谢大家") is True

    # Literal zero-energy silence or impossible speaking rate must be rejected even if nsp=0
    assert _is_implausible_segment(
        text="正常的中文句子",
        start=0.0,
        end=2.0,
        rms=0.0001,
        no_speech_prob=0.0,
        avg_logprob=-0.2,
        compression_ratio=1.0,
    ) is True
    assert _is_implausible_segment(
        text="这是一段在半秒钟里绝对不可能由人类说出来的超长幻觉文字内容",
        start=9.2,
        end=9.7,
        rms=0.025,
        no_speech_prob=0.0,
        avg_logprob=-0.2,
        compression_ratio=1.0,
    ) is True

    # Real speech passes cleanly
    assert _is_implausible_segment(
        text="哈喽哈喽听得到吗",
        start=6.3,
        end=7.7,
        rms=0.022,
        no_speech_prob=0.0,
        avg_logprob=-0.45,
        compression_ratio=1.0,
    ) is False


def test_extract_speech_regions_and_async_job_progress(tmp_path: Path, monkeypatch) -> None:
    # 10s audio with speech only at 1-3s and 7-9s -> should extract 2 regions skipping silence
    sil = np.zeros(SAMPLE_RATE * 1, dtype=np.float32)
    sil4 = np.zeros(SAMPLE_RATE * 4, dtype=np.float32)
    v1 = _synth_voice(2.0, f0_hz=140.0, formant_hz=900.0, amplitude=0.25)
    v2 = _synth_voice(2.0, f0_hz=190.0, formant_hz=1300.0, amplitude=0.25)
    audio = np.concatenate([sil, v1, sil4, v2, sil])
    regions = extract_speech_regions(audio, sr=SAMPLE_RATE)
    assert len(regions) == 2
    assert regions[0][0] <= 1.0 and regions[0][1] >= 3.0
    assert regions[1][0] <= 7.0 and regions[1][1] >= 9.0

    # Test async job progress endpoint /api/meetings/process-native/start + /api/jobs/{jobId}
    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", VoiceprintStore(tmp_path / "voiceprints.json"))

    session_id = "rec_job_test_01"
    session_dir = tmp_path / "recordings" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    mic_path = write_wav_float32(session_dir / "mic.wav", np.concatenate([sil, v1, sil]))
    write_wav_float32(session_dir / "mixed.wav", np.concatenate([sil, v1, sil]))

    def fake_transcribe(wav_path: str | Path, language: str = "zh", progress_cb=None, **_kwargs):
        if progress_cb:
            progress_cb(
                {
                    "audioProcessedSec": 4.0,
                    "audioTotalSec": 4.0,
                    "chunkIndex": 1,
                    "chunkTotal": 1,
                    "skippedSilenceSec": 2.0,
                    "segmentsFound": 1,
                    "latestText": "测试进度推送",
                }
            )
        if Path(wav_path) == mic_path:
            return [{"start": 1.0, "end": 3.0, "text": "测试进度推送"}]
        return []

    monkeypatch.setattr(main_mod, "transcribe_track_local", fake_transcribe)

    with TestClient(main_mod.app) as client:
        start_resp = client.post(
            "/api/meetings/process-native/start",
            json={"sessionId": session_id, "title": "进度测试会", "mode": "mic_only"},
        )
        assert start_resp.status_code == 200
        job_id = start_resp.json()["jobId"]

        import time
        final_snap = None
        for _ in range(40):
            job_resp = client.get(f"/api/jobs/{job_id}")
            assert job_resp.status_code == 200
            snap = job_resp.json()
            if snap["status"] in ("done", "error"):
                final_snap = snap
                break
            time.sleep(0.05)

        assert final_snap is not None
        assert final_snap["status"] == "done"
        assert final_snap["percent"] == 100
        assert final_snap["result"]["nativeSessionId"] == session_id
        assert len(final_snap["result"]["segments"]) == 1

        # Verify listing native recordings & resilient temp dir even if TMPDIR points to deleted path
        monkeypatch.setenv("TMPDIR", str(tmp_path / "nonexistent_deleted_tmpdir"))
        monkeypatch.setattr(main_mod, "SERVER_TMP_DIR", tmp_path / "persistent_tmp")
        list_resp = client.get("/api/native-recordings")
        assert list_resp.status_code == 200
        listed_ids = [item["sessionId"] for item in list_resp.json()["items"]]
        assert session_id in listed_ids

        sync_resp = client.post(
            "/api/meetings/process-native",
            json={"sessionId": session_id, "title": "缺失TMPDIR容错测试", "mode": "mic_only"},
        )
        assert sync_resp.status_code == 200
        assert (tmp_path / "persistent_tmp").is_dir()


def test_acoustic_echo_bleed_gate_and_upgraded_analyzer() -> None:
    # 1. Loudspeaker bleed (lagged 150ms, 0.35x amplitude) should be muted while independent user speech survives
    rem_voice = _synth_voice(3.0, f0_hz=185.0, formant_hz=1350.0, amplitude=0.45)
    user_voice = _synth_voice(2.0, f0_hz=120.0, formant_hz=760.0, amplitude=0.35)
    sil_2s = np.zeros(SAMPLE_RATE * 2, dtype=np.float32)
    sil_3s = np.zeros(SAMPLE_RATE * 3, dtype=np.float32)
    lag = int(SAMPLE_RATE * 0.15)

    remote = np.concatenate([rem_voice, sil_2s, np.zeros(lag, dtype=np.float32)])
    echo_in_mic = np.concatenate([np.zeros(lag, dtype=np.float32), rem_voice * 0.35, user_voice])
    cleaned, muted_sec = suppress_acoustic_echo_bleed(echo_in_mic, remote, sr=SAMPLE_RATE)
    assert muted_sec >= 2.0
    # Echo region (0.3s..2.8s) heavily attenuated; user-only speech (3.4s..4.8s) preserved
    echo_rms_after = float(np.sqrt(np.mean(cleaned[int(0.4 * SAMPLE_RATE) : int(2.7 * SAMPLE_RATE)] ** 2)))
    user_rms_before = float(np.sqrt(np.mean(echo_in_mic[int(3.4 * SAMPLE_RATE) : int(4.8 * SAMPLE_RATE)] ** 2)))
    user_rms_after = float(np.sqrt(np.mean(cleaned[int(3.4 * SAMPLE_RATE) : int(4.8 * SAMPLE_RATE)] ** 2)))
    assert echo_rms_after < 0.01
    assert user_rms_after >= user_rms_before * 0.95

    # 2. Partial echo fragment inside a longer remote sentence should be filtered by containment
    kept, dropped = filter_echo_segments(
        [{"start": 0.5, "end": 1.6, "text": "接口联调文档"}],
        [{"start": 0.0, "end": 2.8, "text": "我们下周三之前把接口联调文档同步给大家看一遍"}],
        echo_in_mic,
        remote,
    )
    assert dropped == 1
    assert kept == []

    # 3. Upgraded heuristic analyzer rejects questions, audio checks, and extracts delegated owner
    segs = [
        {"start": 0.0, "end": 2.0, "speaker": "我", "source": "mic", "text": "哈喽哈喽听得到吗，麦克风测试一下"},
        {"start": 2.5, "end": 5.0, "speaker": "我", "source": "mic", "text": "你明天测试吗？"},
        {"start": 5.5, "end": 8.0, "speaker": "参会人 A", "source": "remote", "text": "昨天已经提交了后端接口代码。"},
        {"start": 8.5, "end": 13.0, "speaker": "我", "source": "mic", "text": "那我们今天确定采用双轨音频架构，下周二前由李明负责完成性能优化并输出压测报告。"},
    ]
    res = asyncio.run(analyze_meeting("架构评审会", segs, duration=13.0, llm_config=None))
    assert all("听得到" not in a["task"] for a in res["actionItems"])
    assert all("测试吗" not in a["task"] for a in res["actionItems"])
    assert all("昨天已经" not in a["task"] for a in res["actionItems"])
    assert any(a["owner"] == "李明" and "性能优化" in a["task"] for a in res["actionItems"])
    assert any("双轨音频架构" in d for d in res["keyDecisions"])


def test_saved_llm_config_autoload_and_masking(tmp_path: Path, monkeypatch) -> None:
    import json
    import app.analyzer as analyzer_mod

    cfg_file = tmp_path / "llm_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "apiBase": "https://api.deepseek.com/v1",
                "apiKey": "sk-test1234567890abcd",
                "model": "deepseek-chat",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(analyzer_mod, "DEFAULT_LLM_CONFIG_PATH", cfg_file)

    status = analyzer_mod.get_llm_config_status()
    assert status["llmConfigured"] is True
    assert status["llmModel"] == "deepseek-chat"
    assert status["llmMaskedKey"] == "sk-****abcd"
    assert "test1234" not in str(status)

    called_with: dict[str, str] = {}

    async def fake_llm(**kwargs):
        called_with.update(
            {
                "api_base": kwargs["api_base"],
                "model": kwargs["model"],
                "has_key": "yes" if kwargs["api_key"] else "no",
            }
        )
        return {
            "provider": f"llm:{kwargs['model']}",
            "summary": "DeepSeek 深度总结测试通过。",
            "keyDecisions": ["确定采用方案 A"],
            "actionItems": [{"owner": "我", "task": "推进联调", "deadline": "明天"}],
            "topics": [],
            "keywords": ["DeepSeek"],
        }

    monkeypatch.setattr(analyzer_mod, "_analyze_with_llm", fake_llm)
    res = asyncio.run(
        analyze_meeting(
            "测试会",
            [{"start": 0.0, "end": 3.0, "speaker": "我", "source": "mic", "text": "明天推进联调。"}],
            duration=3.0,
            llm_config=None,
        )
    )
    assert res["provider"] == "llm:deepseek-chat"
    assert called_with == {
        "api_base": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "has_key": "yes",
    }


def test_whisper_memory_release_and_shutdown_endpoint(monkeypatch) -> None:
    import sys
    import types
    from app.transcriber import is_whisper_model_loaded, release_whisper_memory

    # Mock mlx_whisper.transcribe.ModelHolder and mlx.core.clear_cache
    fake_transcribe_mod = types.ModuleType("mlx_whisper.transcribe")

    class _FakeModelHolder:
        model = object()
        model_path = "/tmp/fake-whisper"

    fake_transcribe_mod.ModelHolder = _FakeModelHolder
    cleared = {"count": 0}
    fake_mx = types.ModuleType("mlx.core")
    fake_mx.clear_cache = lambda: cleared.__setitem__("count", cleared["count"] + 1)

    monkeypatch.setitem(sys.modules, "mlx_whisper.transcribe", fake_transcribe_mod)
    monkeypatch.setitem(sys.modules, "mlx.core", fake_mx)

    assert is_whisper_model_loaded() is True
    assert release_whisper_memory(unload_model=False) is False
    assert is_whisper_model_loaded() is True
    assert cleared["count"] == 1

    assert release_whisper_memory(unload_model=True) is True
    assert is_whisper_model_loaded() is False
    assert _FakeModelHolder.model is None
    assert _FakeModelHolder.model_path is None
    assert cleared["count"] == 2

    # Verify /health exposes modelLoaded and rssMb, and /api/shutdown rejects non-localhost
    with TestClient(main_mod.app) as client:
        h = client.get("/health").json()
        assert h["modelLoaded"] is False
        assert isinstance(h["rssMb"], (int, float)) and h["rssMb"] > 0

        # TestClient uses host "testclient", which should be rejected as non-localhost
        denied = client.post("/api/shutdown")
        assert denied.status_code == 403

    # Direct call from localhost triggers delayed SIGTERM cleanly (mocked os.kill)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(main_mod.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(main_mod.time, "sleep", lambda _sec: None)

    class _FakeReq:
        client = types.SimpleNamespace(host="127.0.0.1")

    resp = asyncio.run(main_mod.shutdown_engine(_FakeReq()))  # type: ignore[arg-type]
    assert resp == {"shuttingDown": True}
    # Give the tiny daemon thread a brief moment to invoke mocked os.kill
    import time as _real_time

    for _ in range(20):
        if killed:
            break
        _real_time.sleep(0.02)
    assert len(killed) == 1
    assert killed[0][0] == main_mod.os.getpid()


def test_afconvert_fallback_without_ffmpeg(tmp_path: Path, monkeypatch) -> None:
    import sys
    import wave
    import app.audio_utils as audio_mod

    if sys.platform != "darwin":
        return

    # Force ffmpeg & ffprobe unavailable to exercise pure-macOS afconvert + wave fallback
    monkeypatch.setattr(audio_mod, "_find_ffmpeg", lambda: None)
    monkeypatch.setattr(audio_mod.shutil, "which", lambda _cmd: None)

    # Create a 44.1kHz stereo WAV (simulating imported audio without ffmpeg)
    sr_in = 44100
    t = np.linspace(0, 0.5, int(sr_in * 0.5), endpoint=False, dtype=np.float32)
    left = (0.3 * np.sin(2 * np.pi * 440.0 * t) * 32767.0).astype(np.int16)
    right = (0.2 * np.sin(2 * np.pi * 880.0 * t) * 32767.0).astype(np.int16)
    interleaved = np.empty(left.size * 2, dtype=np.int16)
    interleaved[0::2] = left
    interleaved[1::2] = right
    stereo_in = tmp_path / "stereo_44k.wav"
    with wave.open(str(stereo_in), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr_in)
        wf.writeframes(interleaved.tobytes())

    assert audio_mod.probe_audio_channels(stereo_in) == 2

    mono_out = audio_mod.convert_to_wav16k_mono(stereo_in, tmp_path / "mono_16k.wav")
    samples, out_sr = audio_mod.load_wav_float32(mono_out)
    assert out_sr == SAMPLE_RATE
    assert samples.size > 7000

    l_out, r_out = audio_mod.split_stereo_to_mono_wavs(
        stereo_in, tmp_path / "left.wav", tmp_path / "right.wav"
    )
    ls, lsr = audio_mod.load_wav_float32(l_out)
    rs, rsr = audio_mod.load_wav_float32(r_out)
    assert lsr == SAMPLE_RATE and rsr == SAMPLE_RATE
    assert ls.size > 7000 and rs.size > 7000
    assert float(np.sqrt(np.mean(ls**2))) > float(np.sqrt(np.mean(rs**2)))


def test_model_status_endpoint_and_cloud_hub_app(monkeypatch) -> None:
    import sys

    with TestClient(main_mod.app) as client:
        resp = client.get("/api/model/status")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body["cached"], bool)
        assert isinstance(body["downloading"], bool)
        assert isinstance(body["percent"], int)

    # Verify standalone cloud_server/app.py imports cleanly and analyzes via offline fallback
    cloud_dir = Path(__file__).resolve().parents[2] / "cloud_server"
    server_app_dir = Path(__file__).resolve().parents[1] / "app"
    monkeypatch.syspath_prepend(str(server_app_dir))
    monkeypatch.syspath_prepend(str(cloud_dir))
    sys.modules.pop("app", None)
    import importlib.util

    spec = importlib.util.spec_from_file_location("cloud_hub_app", cloud_dir / "app.py")
    assert spec and spec.loader
    cloud_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "cloud_hub_app", cloud_mod)
    spec.loader.exec_module(cloud_mod)

    with TestClient(cloud_mod.app) as c_client:
        h = c_client.get("/api/health").json()
        assert h["status"] == "ok"
        assert h["service"] == "meeting-scribe-cloud"

        res = c_client.post(
            "/api/analyze",
            json={
                "title": "云端分析联调",
                "duration": 60.0,
                "segments": [
                    {"start": 0.0, "end": 5.0, "speaker": "我", "source": "mic", "text": "我们确定今天上线云端纪要中转服务，张三明天负责验收反馈。"}
                ],
            },
        )
        assert res.status_code == 200
        data = res.json()
        assert data["analysis"]["summary"]
        assert len(data["speakerStats"]) == 1


def test_pause_aligned_live_batch_and_fast_finalize_with_diarization(
    tmp_path: Path, monkeypatch
) -> None:
    import time as _time
    from app.audio_utils import find_safe_cut_point, load_wav_float32

    # 1) Verify find_safe_cut_point waits below min_sec and cuts inside silence pause
    short_voice = _synth_voice(6.0, f0_hz=150.0, formant_hz=900.0, amplitude=0.25)
    assert find_safe_cut_point(short_voice, sr=SAMPLE_RATE, min_sec=10.0, max_sec=26.0) is None

    v_part1 = _synth_voice(12.2, f0_hz=130.0, formant_hz=850.0, amplitude=0.25)
    pause_gap = np.zeros(int(SAMPLE_RATE * 1.0), dtype=np.float32)  # 12.2s .. 13.2s
    v_part2 = _synth_voice(5.0, f0_hz=220.0, formant_hz=1600.0, amplitude=0.25)  # 13.2s .. 18.2s
    paused_audio = np.concatenate([v_part1, pause_gap, v_part2])
    cut = find_safe_cut_point(paused_audio, sr=SAMPLE_RATE, min_sec=10.0, max_sec=26.0)
    assert cut is not None
    assert 12.2 <= cut <= 13.3

    # Continuous speech hitting max_sec still cuts safely without stalling
    long_continuous = _synth_voice(28.0, f0_hz=145.0, formant_hz=950.0, amplitude=0.25)
    forced_cut = find_safe_cut_point(long_continuous, sr=SAMPLE_RATE, min_sec=10.0, max_sec=26.0)
    assert forced_cut is not None
    assert 22.0 <= forced_cut <= 26.0

    # 2) End-to-end live batch -> fast finalize with TWO distinct remote voices + mic voice
    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", VoiceprintStore(tmp_path / "voiceprints.json"))

    session_id = "rec_fast_live_01"
    session_dir = tmp_path / "recordings" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    # Remote track (~18.2s): Speaker 1 (0..12.2s, 115Hz) + 1s pause + Speaker 2 (13.2..18.2s, 240Hz)
    rem_spk1 = _synth_voice(12.2, f0_hz=115.0, formant_hz=680.0, amplitude=0.28)
    rem_gap = np.zeros(int(SAMPLE_RATE * 1.0), dtype=np.float32)
    rem_spk2 = _synth_voice(5.0, f0_hz=240.0, formant_hz=1850.0, amplitude=0.28)
    remote_full = np.concatenate([rem_spk1, rem_gap, rem_spk2])

    # Mic track (~18.2s): silence + "我" speaking at 5.0..9.0s + silence
    mic_full = np.concatenate(
        [
            np.zeros(int(SAMPLE_RATE * 5.0), dtype=np.float32),
            _synth_voice(4.0, f0_hz=155.0, formant_hz=1050.0, amplitude=0.28),
            np.zeros(remote_full.size - int(SAMPLE_RATE * 9.0), dtype=np.float32),
        ]
    )

    write_wav_float32(session_dir / "mic.wav", mic_full)
    write_wav_float32(session_dir / "remote.wav", remote_full)
    write_wav_float32(session_dir / "mixed.wav", np.clip(mic_full + remote_full, -1.0, 1.0))

    asr_slice_durations: list[float] = []

    def fake_transcribe(wav_path: str | Path, language: str = "zh", **_kwargs):
        samples, sr = load_wav_float32(wav_path)
        dur = samples.size / float(sr)
        asr_slice_durations.append(round(dur, 1))
        name = Path(wav_path).name
        if "mic" in name:
            return [{"start": 5.1, "end": 8.8, "text": "好的，我明天同步接口联调结果。"}]
        if dur > 8.0:
            # First live remote chunk (0..~12.7s) -> Speaker 1
            return [
                {"start": 0.4, "end": 4.2, "text": "我们先确定一下本周的上线排期。"},
                {"start": 4.5, "end": 11.5, "text": "方案一已经过完评审，今天就按这个推进。"},
            ]
        # Tail remote chunk (~12.7..18.2s) -> Speaker 2
        return [{"start": 0.6, "end": 4.5, "text": "我这边测试环境已经准备好，明天负责验收。"}]

    monkeypatch.setattr(main_mod, "transcribe_track_local", fake_transcribe)

    with TestClient(main_mod.app) as client:
        # Step A: Live incremental batch during recording
        live_resp = client.post(
            "/api/transcribe-live-native-batch",
            json={
                "sessionId": session_id,
                "mode": "dual",
                "micCursorSec": 0.0,
                "remoteCursorSec": 0.0,
                "language": "zh",
                "myName": "我",
                "isFinal": False,
            },
        )
        assert live_resp.status_code == 200
        live_data = live_resp.json()
        assert 12.0 <= live_data["remoteCursorSec"] <= 13.5
        assert len(live_data["remoteSegments"]) == 2
        assert len(live_data["micSegments"]) == 1

        # Step B: Fast finalize at end of meeting (should only transcribe tail, NOT full 18.2s!)
        asr_calls_before_finalize = len(asr_slice_durations)
        start_resp = client.post(
            "/api/meetings/finalize-live-native/start",
            json={
                "sessionId": session_id,
                "title": "边录边转极速收尾测试",
                "mode": "dual",
                "language": "zh",
                "expectedSpeakers": 2,
                "myName": "我",
                "micCursorSec": live_data["micCursorSec"],
                "remoteCursorSec": live_data["remoteCursorSec"],
                "micSegments": live_data["micSegments"],
                "remoteSegments": live_data["remoteSegments"],
                "acousticEchoMutedSec": live_data["acousticEchoMutedSec"],
            },
        )
        assert start_resp.status_code == 200
        job_id = start_resp.json()["jobId"]

        final_job = None
        for _ in range(60):
            jr = client.get(f"/api/jobs/{job_id}").json()
            if jr["status"] in ("done", "error"):
                final_job = jr
                break
            _time.sleep(0.05)

        assert final_job is not None and final_job["status"] == "done", final_job
        result = final_job["result"]
        assert result["fastFinalized"] is True

        # Tail ASR slices during finalize must all be short tail chunks (<= 6.5s), never full 18.2s re-run!
        tail_durs = asr_slice_durations[asr_calls_before_finalize:]
        assert len(tail_durs) >= 1
        assert all(d <= 6.5 for d in tail_durs), f"Unexpected full re-transcription: {tail_durs}"

        # Full global speaker diarization must separate both remote speakers + "我" = 3 speakers
        speakers = {seg["speaker"] for seg in result["segments"]}
        assert "我" in speakers
        remote_speakers = {seg["speaker"] for seg in result["segments"] if seg["source"] == "remote"}
        assert len(remote_speakers) == 2, f"Expected 2 remote speakers, got {remote_speakers}"
        assert len(result["speakerEmbeddings"]) == 3
        assert "我" in result["speakerEmbeddings"]
        for r_spk in remote_speakers:
            assert r_spk in result["speakerEmbeddings"]

        # On-demand extract-speaker-embedding works for both mic ("我") and remote speakers
        ext_resp = client.post(
            f"/api/native-recordings/{session_id}/extract-speaker-embedding",
            json={"speaker": "我", "segments": [s for s in result["segments"] if s["speaker"] == "我"]},
        )
        assert ext_resp.status_code == 200
        ext_data = ext_resp.json()
        assert ext_data["speaker"] == "我"
        assert isinstance(ext_data["embedding"], list) and len(ext_data["embedding"]) >= 74
        assert result["analysis"]["summary"]


def test_job_pause_resume_and_cancel(tmp_path: Path, monkeypatch) -> None:
    import threading as _threading
    import time as _time
    import app.analyzer as analyzer_mod

    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", VoiceprintStore(tmp_path / "voiceprints.json"))
    monkeypatch.setattr(analyzer_mod, "DEFAULT_LLM_CONFIG_PATH", tmp_path / "no_llm_config.json")

    session_id = "rec_pause_cancel_01"
    session_dir = tmp_path / "recordings" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    voice = _synth_voice(4.0, f0_hz=150.0, formant_hz=900.0, amplitude=0.25)
    write_wav_float32(session_dir / "mic.wav", voice)
    write_wav_float32(session_dir / "remote.wav", np.zeros_like(voice))
    write_wav_float32(session_dir / "mixed.wav", voice)

    chunk1_reached = _threading.Event()
    allow_chunk2_check = _threading.Event()

    def fake_transcribe_pause(wav_path: str | Path, language: str = "zh", control_cb=None, **_kwargs):
        chunk1_reached.set()
        allow_chunk2_check.wait(timeout=5.0)
        if control_cb is not None:
            control_cb()
        return [{"start": 0.2, "end": 2.5, "text": "暂停后继续完成了这段转写。"}]

    monkeypatch.setattr(main_mod, "transcribe_track_local", fake_transcribe_pause)

    with TestClient(main_mod.app) as client:
        # 1) Pause -> verify paused status -> Resume -> verify completion
        r_start = client.post(
            "/api/meetings/process-native/start",
            json={"sessionId": session_id, "title": "暂停恢复测试", "mode": "mic_only", "language": "zh"},
        )
        assert r_start.status_code == 200
        job_id = r_start.json()["jobId"]

        assert chunk1_reached.wait(timeout=5.0)
        r_pause = client.post(f"/api/jobs/{job_id}/pause")
        assert r_pause.status_code == 200
        assert r_pause.json()["status"] == "paused"

        # Let worker enter control_cb() while paused; confirm it stays paused
        allow_chunk2_check.set()
        _time.sleep(0.15)
        st_paused = client.get(f"/api/jobs/{job_id}").json()
        assert st_paused["status"] == "paused"
        assert st_paused["paused"] is True

        r_resume = client.post(f"/api/jobs/{job_id}/resume")
        assert r_resume.status_code == 200
        assert r_resume.json()["status"] == "running"

        done_job = None
        for _ in range(80):
            jr = client.get(f"/api/jobs/{job_id}").json()
            if jr["status"] in ("done", "error", "cancelled"):
                done_job = jr
                break
            _time.sleep(0.05)
        assert done_job is not None and done_job["status"] == "done", done_job

        # 2) Start another job, pause it, then cancel -> verify cleanly cancelled
        chunk1_reached.clear()
        allow_chunk2_check.clear()
        (session_dir / "result.json").unlink(missing_ok=True)

        r_start2 = client.post(
            "/api/meetings/process-native/start",
            json={"sessionId": session_id, "title": "取消任务测试", "mode": "mic_only", "language": "zh"},
        )
        assert r_start2.status_code == 200
        job_id2 = r_start2.json()["jobId"]

        assert chunk1_reached.wait(timeout=5.0)
        assert client.post(f"/api/jobs/{job_id2}/pause").status_code == 200
        allow_chunk2_check.set()
        _time.sleep(0.1)
        r_cancel = client.post(f"/api/jobs/{job_id2}/cancel")
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "cancelled"

        cancelled_job = None
        for _ in range(60):
            jr = client.get(f"/api/jobs/{job_id2}").json()
            if jr["status"] in ("done", "error", "cancelled"):
                cancelled_job = jr
                break
            _time.sleep(0.05)
        assert cancelled_job is not None and cancelled_job["status"] == "cancelled", cancelled_job
        assert cancelled_job["cancelled"] is True
        assert not (session_dir / "result.json").exists()


def test_disk_persisted_native_recording_result_lifecycle(tmp_path: Path, monkeypatch) -> None:
    import time as _time
    import app.analyzer as analyzer_mod

    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", VoiceprintStore(tmp_path / "voiceprints.json"))
    monkeypatch.setattr(analyzer_mod, "DEFAULT_LLM_CONFIG_PATH", tmp_path / "no_llm_config.json")

    session_id = "rec_disk_result_01"
    session_dir = tmp_path / "recordings" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    mic_voice = _synth_voice(5.0, f0_hz=160.0, formant_hz=1000.0, amplitude=0.26)
    rem_voice = _synth_voice(5.0, f0_hz=235.0, formant_hz=1550.0, amplitude=0.24)
    write_wav_float32(session_dir / "mic.wav", mic_voice)
    write_wav_float32(session_dir / "remote.wav", rem_voice)
    write_wav_float32(session_dir / "mixed.wav", (mic_voice + rem_voice) * 0.5)

    def fake_transcribe(wav_path: str | Path, language: str = "zh", **_kwargs):
        name = Path(wav_path).name
        if "mic" in name:
            return [{"start": 0.3, "end": 2.1, "text": "我们确定本周五发布新版本。"}]
        return [{"start": 2.4, "end": 4.6, "text": "好的，我负责整理发布说明。"}]

    monkeypatch.setattr(main_mod, "transcribe_track_local", fake_transcribe)

    with TestClient(main_mod.app) as client:
        # Initially untranscribed -> hasResult False
        recs_before = client.get("/api/native-recordings").json()["items"]
        assert len(recs_before) == 1
        assert recs_before[0]["hasResult"] is False

        # Process native recording -> automatically writes result.json on disk
        r_start = client.post(
            "/api/meetings/process-native/start",
            json={"sessionId": session_id, "title": "磁盘持久化历史测试", "mode": "dual", "language": "zh"},
        )
        assert r_start.status_code == 200
        job_id = r_start.json()["jobId"]

        for _ in range(80):
            jr = client.get(f"/api/jobs/{job_id}").json()
            if jr["status"] in ("done", "error"):
                assert jr["status"] == "done", jr
                break
            _time.sleep(0.05)

        assert (session_dir / "result.json").exists()

        # List recordings now reports hasResult True + metadata preview
        recs_after = client.get("/api/native-recordings").json()["items"]
        assert recs_after[0]["hasResult"] is True
        assert recs_after[0]["segmentsCount"] >= 2
        assert recs_after[0]["summaryPreview"]

        # GET /result returns full meeting detail directly
        got = client.get(f"/api/native-recordings/{session_id}/result")
        assert got.status_code == 200
        record = got.json()
        assert record["nativeSessionId"] == session_id
        assert record["title"] == "磁盘持久化历史测试"
        assert len(record["segments"]) >= 2

        # PUT /result persists renamed speaker back to disk
        for seg in record["segments"]:
            if seg["source"] == "remote":
                seg["speaker"] = "王小明"
        put_res = client.put(f"/api/native-recordings/{session_id}/result", json=record)
        assert put_res.status_code == 200

        reloaded = client.get(f"/api/native-recordings/{session_id}/result").json()
        assert any(seg["speaker"] == "王小明" for seg in reloaded["segments"])

        # DELETE /result clears result.json but preserves raw wav files
        del_res = client.delete(f"/api/native-recordings/{session_id}/result")
        assert del_res.status_code == 200
        assert not (session_dir / "result.json").exists()
        assert (session_dir / "mic.wav").exists()
        assert client.get("/api/native-recordings").json()["items"][0]["hasResult"] is False


def test_voiceprint_suggest_ranking_and_empty_embedding(tmp_path: Path, monkeypatch) -> None:
    store = VoiceprintStore(tmp_path / "voiceprints.json")
    monkeypatch.setattr(main_mod, "voiceprint_store", store)

    emb_a = np.zeros(16, dtype=np.float32)
    emb_a[0] = 1.0
    emb_b = np.zeros(16, dtype=np.float32)
    emb_b[1] = 1.0

    store.upsert_voiceprint("张三", emb_a.tolist(), updated_at="2026-12-14T00:00:00Z")
    store.upsert_voiceprint("李四", emb_b.tolist(), updated_at="2026-12-14T00:01:00Z")

    query = np.zeros(16, dtype=np.float32)
    query[0] = 0.96
    query[1] = 0.28

    with TestClient(main_mod.app) as client:
        res = client.post("/api/voiceprints/suggest", json={"embedding": query.tolist()})
        assert res.status_code == 200
        suggestions = res.json()["items"]
        assert len(suggestions) == 2
        assert suggestions[0]["name"] == "张三"
        assert suggestions[1]["name"] == "李四"
        assert suggestions[0]["similarity"] > 0.9
        assert suggestions[0]["similarity"] > suggestions[1]["similarity"]

        # Empty embedding still lists all saved voiceprint members for manual selection
        res_empty = client.post("/api/voiceprints/suggest", json={"embedding": []})
        assert res_empty.status_code == 200
        empty_list = res_empty.json()["items"]
        assert {item["name"] for item in empty_list} == {"张三", "李四"}
        assert all(item["similarity"] is None for item in empty_list)


def test_one_to_one_cluster_matching_and_legacy_voiceprint_upgrade(tmp_path: Path) -> None:
    from app.diarizer import CAMPP_EMBEDDING_DIM, MFCC_EMBEDDING_DIM

    store = VoiceprintStore(tmp_path / "voiceprints.json")

    # 1) Legacy 74-dim MFCC voiceprint -> rank_matches with 192-dim query marks compatible=False
    legacy_vec = np.zeros(MFCC_EMBEDDING_DIM, dtype=np.float32)
    legacy_vec[0] = 1.0
    store.upsert_voiceprint("老同事", legacy_vec.tolist(), updated_at="2026-12-01T00:00:00Z")

    campp_a = np.zeros(CAMPP_EMBEDDING_DIM, dtype=np.float32)
    campp_a[0] = 1.0
    ranked = store.rank_matches(campp_a)
    assert len(ranked) == 1
    assert ranked[0]["name"] == "老同事"
    assert ranked[0]["compatible"] is False
    assert ranked[0]["similarity"] is None

    # Upgrading by upserting 192-dim embedding seamlessly migrates model to campplus-192
    upgraded = store.upsert_voiceprint("老同事", campp_a.tolist(), updated_at="2026-12-14T00:00:00Z")
    assert upgraded["model"] == "campplus-192"
    assert upgraded["samplesCount"] == 1

    # 2) Strict 1-to-1 cluster matching prevents two distinct clusters collapsing onto the same saved name
    c0 = np.zeros(CAMPP_EMBEDDING_DIM, dtype=np.float32)
    c0[0] = 0.98
    c0[1] = 0.20
    c0 /= np.linalg.norm(c0)

    c1 = np.zeros(CAMPP_EMBEDDING_DIM, dtype=np.float32)
    c1[0] = 0.75
    c1[1] = 0.66
    c1 /= np.linalg.norm(c1)

    matched = store.match_clusters_one_to_one({0: c0, 1: c1}, threshold=0.58)
    assert 0 in matched and matched[0][0] == "老同事"
    assert 1 not in matched  # Cluster 1 must NOT also become "老同事"


def test_rediarize_native_endpoint_without_retranscription(tmp_path: Path, monkeypatch) -> None:
    import json as _json

    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", VoiceprintStore(tmp_path / "voiceprints.json"))

    session_id = "rec_rediarize_01"
    session_dir = tmp_path / "recordings" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    # Two clearly distinct synthetic voices in remote.wav + mic voice
    spk1 = _synth_voice(3.0, f0_hz=110.0, formant_hz=650.0, amplitude=0.28)
    gap = np.zeros(int(SAMPLE_RATE * 0.6), dtype=np.float32)
    spk2 = _synth_voice(3.0, f0_hz=250.0, formant_hz=1900.0, amplitude=0.28)
    remote_wav = np.concatenate([spk1, gap, spk2, gap, spk1, gap, spk2])
    mic_wav = np.zeros_like(remote_wav)
    mic_wav[: int(SAMPLE_RATE * 1.5)] = _synth_voice(1.5, f0_hz=155.0, formant_hz=1050.0, amplitude=0.25)

    write_wav_float32(session_dir / "mic.wav", mic_wav)
    write_wav_float32(session_dir / "remote.wav", remote_wav)
    write_wav_float32(session_dir / "mixed.wav", np.clip(mic_wav + remote_wav, -1.0, 1.0))

    # Initially all remote segments collapsed into one speaker "参会人 A"
    initial_segments = [
        {"id": "m1", "start": 0.1, "end": 1.4, "speaker": "我", "source": "mic", "text": "大家好"},
        {"id": "r1", "start": 0.1, "end": 2.9, "speaker": "参会人 A", "source": "remote", "text": "第一段发言"},
        {"id": "r2", "start": 3.7, "end": 6.5, "speaker": "参会人 A", "source": "remote", "text": "第二段发言"},
        {"id": "r3", "start": 7.3, "end": 10.1, "speaker": "参会人 A", "source": "remote", "text": "第三段发言"},
        {"id": "r4", "start": 10.9, "end": 13.7, "speaker": "参会人 A", "source": "remote", "text": "第四段发言"},
    ]
    (session_dir / "result.json").write_text(
        _json.dumps({"id": "mtg-r1", "title": "重分人测试", "segments": initial_segments}, ensure_ascii=False),
        encoding="utf-8",
    )

    def forbid_asr(*_args, **_kwargs):
        raise AssertionError("rediarize must NEVER re-run Whisper ASR")

    monkeypatch.setattr(main_mod, "transcribe_track_local", forbid_asr)

    with TestClient(main_mod.app) as client:
        res = client.post(
            "/api/meetings/rediarize-native",
            json={
                "sessionId": session_id,
                "mode": "dual",
                "expectedSpeakers": 2,
                "myName": "我",
                "segments": initial_segments,
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["diarizerModel"] in ("campplus-192", "mfcc-74")
        rem_out = [s for s in data["segments"] if s["source"] == "remote"]
        assert len({s["speaker"] for s in rem_out}) == 2
        assert rem_out[0]["speaker"] == rem_out[2]["speaker"]
        assert rem_out[1]["speaker"] == rem_out[3]["speaker"]
        assert rem_out[0]["speaker"] != rem_out[1]["speaker"]

        # Verify disk result.json was updated in place
        saved = _json.loads((session_dir / "result.json").read_text(encoding="utf-8"))
        saved_rem = [s for s in saved["segments"] if s["source"] == "remote"]
        assert len({s["speaker"] for s in saved_rem}) == 2


def test_auto_upgrade_legacy_history_and_voiceprints_to_campp(tmp_path: Path, monkeypatch) -> None:
    import json as _json
    from app.diarizer import CAMPP_EMBEDDING_DIM, MFCC_EMBEDDING_DIM, get_diarizer_backend_info

    if get_diarizer_backend_info().get("diarizerModel") != "campplus-192":
        return  # Skip when CAM++ ONNX is not cached in test environment

    store = VoiceprintStore(tmp_path / "voiceprints.json")
    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", store)

    # Seed a legacy 74-dim MFCC voiceprint ("Jacky")
    legacy_emb = [0.1] * MFCC_EMBEDDING_DIM
    store.upsert_voiceprint("Jacky", legacy_emb, updated_at="2026-12-01T00:00:00Z")
    assert store.list_voiceprints()[0]["embeddingDim"] == MFCC_EMBEDDING_DIM

    # Seed a legacy single-speaker session where Jacky is cleanly labeled (no diarizerModel field)
    sid1 = "rec_legacy_single_01"
    dir1 = tmp_path / "recordings" / sid1
    dir1.mkdir(parents=True, exist_ok=True)
    spk1 = _synth_voice(2.2, f0_hz=115.0, formant_hz=680.0, amplitude=0.28)
    gap = np.zeros(int(SAMPLE_RATE * 0.4), dtype=np.float32)
    rem1 = np.concatenate([spk1, gap, spk1, gap, spk1])
    write_wav_float32(dir1 / "remote.wav", rem1)
    write_wav_float32(dir1 / "mixed.wav", rem1)
    (dir1 / "result.json").write_text(
        _json.dumps(
            {
                "id": "mtg-legacy-1",
                "title": "旧版单人会",
                "mode": "system_only",
                "segments": [
                    {"id": "a1", "start": 0.0, "end": 2.1, "speaker": "Jacky", "source": "remote", "text": "第一句"},
                    {"id": "a2", "start": 2.6, "end": 4.7, "speaker": "Jacky", "source": "remote", "text": "第二句"},
                    {"id": "a3", "start": 5.2, "end": 7.3, "speaker": "Jacky", "source": "remote", "text": "第三句"},
                ],
                "speakerEmbeddings": {"Jacky": legacy_emb},
                "speakerStats": [],
                "analysis": {"provider": "local-heuristic", "summary": "旧摘要", "keyDecisions": [], "actionItems": [], "topics": [], "keywords": []},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Calling GET /result automatically upgrades legacy record & preserves Jacky + upgrades Jacky voiceprint!
    with TestClient(main_mod.app) as client:
        res = client.get(f"/api/native-recordings/{sid1}/result")
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["diarizerModel"] == "campplus-192"
        assert all(seg["speaker"] == "Jacky" for seg in data["segments"])
        assert len(data["speakerEmbeddings"]["Jacky"]) == CAMPP_EMBEDDING_DIM

    # Verify Jacky's voiceprint in voiceprints.json was auto-upgraded from 74-dim -> 192-dim
    vps = store.list_voiceprints()
    assert len(vps) == 1
    assert vps[0]["name"] == "Jacky"
    assert vps[0]["embeddingDim"] == CAMPP_EMBEDDING_DIM
    assert vps[0]["model"] == "campplus-192"


def test_health_and_pipeline_expose_telemetry_meta(tmp_path: Path, monkeypatch) -> None:
    store = VoiceprintStore(tmp_path / "voiceprints.json")
    monkeypatch.setattr(main_mod, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(main_mod, "voiceprint_store", store)

    # Synthesize a remote voice and enroll it into voiceprint_store so vpAutoHitCount >= 1
    rem_voice = _synth_voice(2.4, f0_hz=180.0, formant_hz=1250.0, amplitude=0.30)
    emb = extract_speaker_embedding(rem_voice, sr=SAMPLE_RATE)
    store.upsert_voiceprint("张三", [float(x) for x in emb], updated_at="2026-12-14T00:00:00Z")

    sid = "rec_tel_meta_01"
    sdir = tmp_path / "recordings" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    write_wav_float32(sdir / "remote.wav", rem_voice)
    write_wav_float32(sdir / "mixed.wav", rem_voice)

    def fake_transcribe(_wav_path: Path, **_kwargs):
        return [{"start": 0.0, "end": 2.3, "text": "大家好我们同步下进度"}]

    monkeypatch.setattr(main_mod, "transcribe_track_local", fake_transcribe)

    with TestClient(main_mod.app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        hdata = h.json()
        assert hdata["engineDetail"] in ("mlx-whisper", "faster-whisper-cuda", "faster-whisper-cpu")

        res = client.post(
            "/api/meetings/process-native",
            json={
                "sessionId": sid,
                "title": "遥测验证会议",
                "mode": "system_only",
                "language": "zh",
                "expectedSpeakers": 1,
                "myName": "我",
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        meta = body.get("telemetryMeta")
        assert isinstance(meta, dict)
        assert meta["engine"] in ("mlx-whisper", "faster-whisper-cuda", "faster-whisper-cpu")
        assert meta["diarizerModel"] in ("campplus-192", "mfcc-74")
        assert meta["audioSec"] >= 2.0
        assert meta["transcribeElapsedSec"] > 0
        assert meta["summaryElapsedSec"] > 0
        assert meta["rtf"] >= 0
        assert meta["vpAutoHitCount"] == 1


def test_local_export_and_reveal_file_dedupe_and_security(tmp_path: Path, monkeypatch) -> None:
    fake_dl = tmp_path / "Downloads"
    outside = tmp_path / "Outside"
    fake_dl.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("MEETING_SCRIBE_DOWNLOADS_DIR", str(fake_dl))
    revealed_calls: list[str] = []
    monkeypatch.setattr(main_mod, "_reveal_path_in_os", lambda p: (revealed_calls.append(str(p)) or True))
    with main_mod._EXPORTED_PATHS_LOCK:
        main_mod._EXPORTED_PATHS.clear()

    with TestClient(main_mod.app, client=("127.0.0.1", 50000)) as client:
        # 1. Positive: export dedupe + autoReveal
        r1 = client.post(
            "/api/local/export-file",
            json={"filename": "复盘会议_纪要.md", "textContent": "# 第一份", "autoReveal": True},
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["saved"] is True
        assert d1["filename"] == "复盘会议_纪要.md"
        assert d1["folderName"] == "下载"
        assert d1["revealed"] is True
        assert Path(d1["path"]).read_text(encoding="utf-8") == "# 第一份"
        assert len(revealed_calls) == 1

        r2 = client.post(
            "/api/local/export-file",
            json={"filename": "复盘会议_纪要.md", "textContent": "# 第二份", "autoReveal": False},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["filename"] == "复盘会议_纪要 (1).md"
        assert d2["revealed"] is False
        assert Path(d1["path"]).read_text(encoding="utf-8") == "# 第一份"
        assert Path(d2["path"]).read_text(encoding="utf-8") == "# 第二份"

        # 2. Negative: path traversal in filename stays trapped inside Downloads
        r_evil = client.post(
            "/api/local/export-file",
            json={"filename": "../../.ssh/authorized_keys", "textContent": "nope", "autoReveal": False},
        )
        assert r_evil.status_code == 200
        d_evil = r_evil.json()
        assert Path(d_evil["path"]).parent.resolve() == fake_dl.resolve()
        assert d_evil["filename"] == "authorized_keys"

        # 3. Negative: invalid sessionId rejected, missing content rejected
        assert client.post("/api/local/export-file", json={"filename": "a.wav", "sessionId": "../evil"}).status_code == 400
        assert client.post("/api/local/export-file", json={"filename": "empty.md"}).status_code == 400

        # 4. Positive: reveal allowed exported file
        rev_ok = client.post("/api/local/reveal-file", json={"path": d2["path"]})
        assert rev_ok.status_code == 200
        assert rev_ok.json()["revealed"] is True
        assert len(revealed_calls) == 2

        # 5. Negative: traversal, outside file, and symlink escape all rejected with 403
        secret = outside / "secret.txt"
        secret.write_text("top-secret", encoding="utf-8")
        symlink_escape = fake_dl / "escape.txt"
        symlink_escape.symlink_to(secret)

        assert client.post("/api/local/reveal-file", json={"path": str(secret)}).status_code == 403
        assert client.post("/api/local/reveal-file", json={"path": f"{fake_dl}/../Outside/secret.txt"}).status_code == 403
        assert client.post("/api/local/reveal-file", json={"path": str(symlink_escape)}).status_code == 403
        assert client.post("/api/local/reveal-file", json={"path": "/etc/hosts"}).status_code == 403

    # 6. Negative: non-loopback client forbidden
    with TestClient(main_mod.app, client=("192.168.1.99", 50000)) as remote_client:
        assert remote_client.post("/api/local/reveal-file", json={"path": d1["path"]}).status_code == 403


def test_low_gain_mic_normalization_and_snr_adaptive_vad() -> None:
    from app.audio_utils import normalize_low_gain_speech

    # 1. Positive: replicate exact 18:16 quiet high-SNR mic profile (peak ~0.02, rms ~0.0025, noise ~0.00007)
    rng = np.random.default_rng(42)
    quiet_noise = (rng.normal(0.0, 0.00007, size=SAMPLE_RATE * 6)).astype(np.float32)
    quiet_speech = _synth_voice(2.0, f0_hz=150.0, formant_hz=950.0, amplitude=0.012)
    low_gain_track = quiet_noise.copy()
    low_gain_track[SAMPLE_RATE * 2 : SAMPLE_RATE * 4] += quiet_speech

    assert detect_speech_activity(low_gain_track, sr=SAMPLE_RATE) is True
    regs = extract_speech_regions(low_gain_track, sr=SAMPLE_RATE)
    assert len(regs) >= 1
    assert sum(e - s for s, e in regs) >= 1.5

    boosted, gain = normalize_low_gain_speech(low_gain_track, sr=SAMPLE_RATE)
    assert gain > 5.0
    assert float(np.max(np.abs(boosted))) >= 0.25

    # 2. Negative: pure digital silence and flat electronic hiss must NOT be amplified or trigger VAD
    silence = np.zeros(SAMPLE_RATE * 3, dtype=np.float32)
    _, g_sil = normalize_low_gain_speech(silence, sr=SAMPLE_RATE)
    assert g_sil == 1.0
    assert detect_speech_activity(silence, sr=SAMPLE_RATE) is False

    flat_hiss = (rng.normal(0.0, 0.0003, size=SAMPLE_RATE * 3)).astype(np.float32)
    _, g_hiss = normalize_low_gain_speech(flat_hiss, sr=SAMPLE_RATE)
    assert g_hiss == 1.0
    assert detect_speech_activity(flat_hiss, sr=SAMPLE_RATE) is False


def test_suppress_echo_before_normalization_handles_low_gain_echo_and_lag_jump() -> None:
    from app.audio_utils import filter_echo_segments, normalize_low_gain_speech, suppress_acoustic_echo_bleed

    # 1. Replicate 18:16 profile: 4s of 1% speaker echo (lag 40ms) + 2s of quiet uncorrelated user speech (rms ~0.003)
    rng = np.random.default_rng(7)
    rem_voice = _synth_voice(4.0, f0_hz=135.0, formant_hz=880.0, amplitude=0.28)
    rem_track = np.concatenate([rem_voice, np.zeros(SAMPLE_RATE * 3, dtype=np.float32)])
    mic_track = rng.normal(0.0, 0.00005, size=rem_track.size).astype(np.float32)
    lag1 = int(SAMPLE_RATE * 0.04)
    mic_track[lag1 : lag1 + rem_voice.size] += rem_voice * 0.012  # tiny 1.2% speaker echo!
    # Add genuine quiet user speech at 4.5s..6.5s (while remote is silent)
    user_voice = _synth_voice(2.0, f0_hz=175.0, formant_hz=1250.0, amplitude=0.010)
    mic_track[int(SAMPLE_RATE * 4.5) : int(SAMPLE_RATE * 6.5)] += user_voice

    cleaned, muted_sec = suppress_acoustic_echo_bleed(mic_track, rem_track, sr=SAMPLE_RATE)
    assert muted_sec >= 1.2
    # Echo span [0.2..3.8s] must be crushed BEFORE normalize_low_gain_speech runs!
    echo_rms_after = float(np.sqrt(np.mean(cleaned[int(SAMPLE_RATE * 0.2) : int(SAMPLE_RATE * 3.8)] ** 2)))
    user_rms_after = float(np.sqrt(np.mean(cleaned[int(SAMPLE_RATE * 4.6) : int(SAMPLE_RATE * 6.4)] ** 2)))
    assert echo_rms_after < 0.00025
    assert user_rms_after >= 0.0020
    # After normalization, user speech is strong while echo remains dead silent
    norm_clean, gain = normalize_low_gain_speech(cleaned, sr=SAMPLE_RATE)
    assert gain > 3.0
    assert float(np.sqrt(np.mean(norm_clean[int(SAMPLE_RATE * 0.2) : int(SAMPLE_RATE * 3.8)] ** 2))) < 0.003
    assert float(np.sqrt(np.mean(norm_clean[int(SAMPLE_RATE * 4.6) : int(SAMPLE_RATE * 6.4)] ** 2))) >= 0.03

    # 2. Replicate 22:00 profile: loud speaker echo with mid-recording lag jump (38ms -> 93ms), user silent
    rem_long = _synth_voice(6.0, f0_hz=145.0, formant_hz=920.0, amplitude=0.25)
    mic_jump = np.zeros_like(rem_long)
    l_a = int(SAMPLE_RATE * 0.038)
    l_b = int(SAMPLE_RATE * 0.093)
    mid = SAMPLE_RATE * 3
    mic_jump[l_a:mid] = rem_long[: mid - l_a] * 0.35
    mic_jump[mid + l_b :] = rem_long[mid : rem_long.size - l_b] * 0.35
    cleaned_jump, muted_jump = suppress_acoustic_echo_bleed(mic_jump, rem_long, sr=SAMPLE_RATE)
    assert muted_jump >= 2.0
    assert detect_speech_activity(cleaned_jump, sr=SAMPLE_RATE) is False

    # 3. Negative: headphone / isolated mic (uncorrelated voices) must auto-bypass (muted=0.0)
    hp_rem = _synth_voice(4.0, f0_hz=120.0, formant_hz=800.0, amplitude=0.25)
    hp_mic = _synth_voice(4.0, f0_hz=230.0, formant_hz=1650.0, amplitude=0.22)
    _, muted_hp = suppress_acoustic_echo_bleed(hp_mic, hp_rem, sr=SAMPLE_RATE)
    assert muted_hp == 0.0

    # 4. filter_echo_segments Case 5: waveform xcorr drops speaker echo even when ASR text differs
    mic_segs = [{"start": 0.2, "end": 2.8, "text": "听不清的回声乱码", "speaker": "我"}]
    rem_segs = [{"start": 0.1, "end": 2.9, "text": "完全不同转写文本", "speaker": "参会人 A"}]
    kept, dropped = filter_echo_segments(mic_segs, rem_segs, mic_jump, rem_long, sr=SAMPLE_RATE)
    assert dropped == 1
    assert kept == []










