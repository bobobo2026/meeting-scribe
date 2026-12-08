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
