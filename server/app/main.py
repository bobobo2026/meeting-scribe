"""FastAPI application for meeting transcription, speaker diarization, voiceprint store, and AI analysis."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .analyzer import analyze_meeting, compute_speaker_stats
from .audio_utils import (
    SAMPLE_RATE,
    convert_to_wav16k_mono,
    detect_speech_activity,
    filter_echo_segments,
    load_wav_float32,
    probe_audio_channels,
    split_stereo_to_mono_wavs,
    write_wav_float32,
)
from .diarizer import APP_SUPPORT_DIR, VoiceprintStore, assign_remote_speakers
from .transcriber import (
    DEFAULT_MODEL_REPO,
    is_local_model_cached,
    transcribe_track_local,
    transcribe_track_remote,
)

app = FastAPI(title="腾讯会议纪要助手 - 本地语音转写与分析引擎", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_private_network_header(request: Request, call_next: Any) -> Any:
    response = await call_next(request)
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


voiceprint_store = VoiceprintStore()
RECORDINGS_DIR = APP_SUPPORT_DIR / "recordings"
SERVER_TMP_DIR = APP_SUPPORT_DIR / "tmp"
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DIST_DIR = ROOT_DIR / "extension" / "dist"
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


def _ensure_tmp_root() -> str:
    SERVER_TMP_DIR.mkdir(parents=True, exist_ok=True)
    return str(SERVER_TMP_DIR)

_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _fmt_mmss(sec: float) -> str:
    safe = max(0, int(round(sec)))
    return f"{safe // 60:02d}:{safe % 60:02d}"


def _create_job(title: str) -> str:
    job_id = f"job_{uuid.uuid4().hex[:10]}"
    now = time.monotonic()
    with _JOBS_LOCK:
        if len(_JOBS) >= 50:
            oldest = sorted(_JOBS.items(), key=lambda kv: kv[1].get("_startedAt", 0.0))[:10]
            for old_id, _ in oldest:
                _JOBS.pop(old_id, None)
        _JOBS[job_id] = {
            "jobId": job_id,
            "title": title,
            "status": "running",
            "stage": "preparing",
            "stageLabel": "正在读取并校验音轨",
            "detail": "正在准备音频文件与语音活动检测...",
            "percent": 3,
            "elapsedSec": 0.0,
            "segmentsFound": 0,
            "latestText": "",
            "result": None,
            "error": None,
            "_startedAt": now,
        }
    return job_id


def _update_job(job_id: str | None, **fields: Any) -> None:
    if not job_id:
        return
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        job.update(fields)
        job["elapsedSec"] = round(max(0.0, time.monotonic() - float(job.get("_startedAt", 0.0))), 1)


def _get_job_snapshot(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return None
        snap = {k: v for k, v in job.items() if not k.startswith("_")}
        if snap.get("status") == "running":
            snap["elapsedSec"] = round(max(0.0, time.monotonic() - float(job.get("_startedAt", 0.0))), 1)
        return snap


def _resolve_session_dir(session_id: str) -> Path:
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="无效的录音会话 ID")
    session_dir = RECORDINGS_DIR / session_id
    if not session_dir.is_dir():
        raise HTTPException(status_code=404, detail="未找到录音会话目录")
    return session_dir


class ReanalyzeRequest(BaseModel):
    title: str = "腾讯会议纪要"
    duration: float = 0.0
    segments: list[dict[str, Any]] = Field(default_factory=list)
    llmConfig: dict[str, str] | None = None


class VoiceprintUpsertRequest(BaseModel):
    name: str
    embedding: list[float]


class ProcessNativeRequest(BaseModel):
    sessionId: str
    title: str = "腾讯会议纪要"
    mode: str = "dual"
    language: str = "zh"
    expectedSpeakers: int | None = None
    myName: str = "我"
    llmConfig: dict[str, str] | None = None
    asrConfig: dict[str, str] | None = None


class LiveNativeRequest(BaseModel):
    sessionId: str
    source: str = "remote"
    startSec: float = 0.0
    endSec: float = 12.0
    language: str = "zh"


def _merge_and_normalize_segments(
    mic_segments: list[dict[str, Any]],
    remote_segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    for seg in mic_segments:
        combined.append(
            {
                "id": f"seg-{uuid.uuid4().hex[:8]}",
                "start": float(seg["start"]),
                "end": float(seg["end"]),
                "speaker": str(seg.get("speaker") or "我"),
                "source": "mic",
                "text": str(seg["text"]).strip(),
            }
        )
    for seg in remote_segments:
        combined.append(
            {
                "id": f"seg-{uuid.uuid4().hex[:8]}",
                "start": float(seg["start"]),
                "end": float(seg["end"]),
                "speaker": str(seg.get("speaker") or "参会人 A"),
                "source": "remote",
                "text": str(seg["text"]).strip(),
            }
        )
    combined.sort(key=lambda item: (item["start"], item["end"]))

    # Coalesce consecutive short segments from the exact same speaker within 1.2s
    merged: list[dict[str, Any]] = []
    for item in combined:
        if not item["text"]:
            continue
        if (
            merged
            and merged[-1]["speaker"] == item["speaker"]
            and merged[-1]["source"] == item["source"]
            and item["start"] - merged[-1]["end"] <= 1.2
        ):
            merged[-1]["end"] = max(merged[-1]["end"], item["end"])
            sep = "" if merged[-1]["text"].endswith(("。", "！", "？", ".", "!", "?")) else "，"
            merged[-1]["text"] = f"{merged[-1]['text']}{sep}{item['text']}"
        else:
            merged.append(item)
    return merged


@app.get("/health")
async def health() -> dict[str, Any]:
    cached, resolved_path = is_local_model_cached(DEFAULT_MODEL_REPO)
    return {
        "status": "ok",
        "engine": "mlx-whisper",
        "modelRepo": DEFAULT_MODEL_REPO,
        "localModelCached": cached,
        "resolvedModelPath": resolved_path,
        "voiceprintsCount": len(voiceprint_store.list_voiceprints()),
        "nativeSupport": True,
    }


@app.get("/")
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/app/studio.html")


@app.get("/api/voiceprints")
async def list_voiceprints() -> dict[str, Any]:
    return {"items": voiceprint_store.list_voiceprints()}


@app.post("/api/voiceprints")
async def save_voiceprint(payload: VoiceprintUpsertRequest) -> dict[str, Any]:
    if not payload.embedding:
        raise HTTPException(status_code=400, detail="embedding 不能为空")
    now_iso = datetime.now(timezone.utc).isoformat()
    item = voiceprint_store.upsert_voiceprint(
        name=payload.name,
        embedding=payload.embedding,
        updated_at=now_iso,
    )
    return {"item": item}


@app.delete("/api/voiceprints/{speaker_id}")
async def remove_voiceprint(speaker_id: str) -> dict[str, Any]:
    removed = voiceprint_store.delete_voiceprint(speaker_id)
    if not removed:
        raise HTTPException(status_code=404, detail="未找到对应声纹记录")
    return {"deleted": True, "id": speaker_id}


@app.post("/api/transcribe-live")
async def transcribe_live(
    audio: UploadFile = File(...),
    source: str = Form("remote"),
    language: str = Form("zh"),
    offset_sec: float = Form(0.0),
) -> dict[str, Any]:
    suffix = Path(audio.filename or "chunk.webm").suffix or ".webm"
    with tempfile.TemporaryDirectory(prefix="ms_live_", dir=_ensure_tmp_root()) as tmpdir:
        tmp = Path(tmpdir)
        raw_path = tmp / f"chunk{suffix}"
        wav_path = tmp / "chunk.wav"
        raw_path.write_bytes(await audio.read())
        await asyncio.to_thread(convert_to_wav16k_mono, raw_path, wav_path)
        segs = await asyncio.to_thread(transcribe_track_local, wav_path, language=language)

    speaker = "我" if source == "mic" else "腾讯会议参会人"
    items = [
        {
            "id": f"live-{uuid.uuid4().hex[:6]}",
            "start": round(offset_sec + float(s["start"]), 2),
            "end": round(offset_sec + float(s["end"]), 2),
            "speaker": speaker,
            "source": source,
            "text": s["text"],
        }
        for s in segs
    ]
    return {"segments": items}


@app.post("/api/transcribe-live-native")
async def transcribe_live_native(payload: LiveNativeRequest) -> dict[str, Any]:
    session_dir = _resolve_session_dir(payload.sessionId)
    track_name = "mic.wav" if payload.source == "mic" else "remote.wav"
    track_path = session_dir / track_name
    if not track_path.is_file():
        return {"segments": []}

    start_sec = max(0.0, float(payload.startSec))
    end_sec = max(start_sec, float(payload.endSec))
    start_sample = int(start_sec * SAMPLE_RATE)
    end_sample = int(end_sec * SAMPLE_RATE)
    if end_sample <= start_sample:
        return {"segments": []}

    header_bytes = 44
    byte_offset = header_bytes + start_sample * 2
    byte_len = (end_sample - start_sample) * 2

    with open(track_path, "rb") as f:
        f.seek(0, 2)
        file_size = f.tell()
        if file_size <= byte_offset:
            return {"segments": []}
        f.seek(byte_offset)
        raw = f.read(byte_len)

    usable = len(raw) - (len(raw) % 2)
    if usable < 2:
        return {"segments": []}

    samples = np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    if not detect_speech_activity(samples, sr=SAMPLE_RATE):
        return {"segments": []}

    with tempfile.TemporaryDirectory(prefix="ms_live_native_", dir=_ensure_tmp_root()) as tmpdir:
        tmp_wav = write_wav_float32(Path(tmpdir) / "slice.wav", samples, sr=SAMPLE_RATE)
        segs = await asyncio.to_thread(transcribe_track_local, tmp_wav, language=payload.language)

    speaker = "我" if payload.source == "mic" else "腾讯会议参会人"
    items = [
        {
            "id": f"live-{uuid.uuid4().hex[:6]}",
            "start": round(start_sec + float(s["start"]), 2),
            "end": round(start_sec + float(s["end"]), 2),
            "speaker": speaker,
            "source": payload.source,
            "text": s["text"],
        }
        for s in segs
    ]
    return {"segments": items}


async def _run_wav_tracks_pipeline(
    *,
    title: str,
    mode: str,
    language: str,
    expected_speakers: int | None,
    my_name: str,
    parsed_llm: dict[str, str] | None,
    parsed_asr: dict[str, str] | None,
    mic_wav: Path | None,
    remote_wav: Path | None,
    job_id: str | None = None,
) -> dict[str, Any]:
    use_remote_asr = bool(
        parsed_asr
        and parsed_asr.get("apiBase")
        and parsed_asr.get("apiKey")
        and parsed_asr.get("mode") == "cloud"
    )

    has_mic = bool(mic_wav and mic_wav.exists())
    has_remote = bool(remote_wav and remote_wav.exists())

    async def _run_asr(
        wav_file: Path,
        *,
        stage: str,
        stage_label: str,
        pct_start: int,
        pct_end: int,
        base_segments_count: int,
    ) -> list[dict[str, Any]]:
        _update_job(
            job_id,
            stage=stage,
            stageLabel=stage_label,
            percent=pct_start,
            detail="正在执行语音活动检测（自动跳过静音段）并转写...",
        )
        if use_remote_asr and parsed_asr:
            segs = await transcribe_track_remote(
                wav_file,
                api_base=parsed_asr["apiBase"],
                api_key=parsed_asr["apiKey"],
                model=parsed_asr.get("model") or "whisper-1",
                language=language,
            )
            _update_job(
                job_id,
                percent=pct_end,
                segmentsFound=base_segments_count + len(segs),
                latestText=segs[-1]["text"] if segs else "",
                detail=f"{stage_label}完成（共识别 {len(segs)} 段）",
            )
            return segs

        def _on_progress(info: dict[str, Any]) -> None:
            total = max(0.1, float(info.get("audioTotalSec", 0.0)))
            processed = min(total, float(info.get("audioProcessedSec", 0.0)))
            chunk_idx = int(info.get("chunkIndex", 0))
            chunk_total = int(info.get("chunkTotal", 0))
            skipped = float(info.get("skippedSilenceSec", 0.0))
            found = int(info.get("segmentsFound", 0))
            latest = str(info.get("latestText", "") or "")
            ratio = (chunk_idx / chunk_total) if chunk_total > 0 else (processed / total)
            pct = int(round(pct_start + (pct_end - pct_start) * min(1.0, max(0.0, ratio))))
            if chunk_total == 0:
                detail = f"整段音轨均为静音（时长 {_fmt_mmss(total)}），已极速跳过"
            else:
                skip_note = f" · 已跳过静音 {_fmt_mmss(skipped)}" if skipped >= 5.0 else ""
                detail = (
                    f"音频进度 {_fmt_mmss(processed)} / {_fmt_mmss(total)}"
                    f"（语音块 {chunk_idx}/{chunk_total}{skip_note} · 已识别 {base_segments_count + found} 段）"
                )
            _update_job(
                job_id,
                stage=stage,
                stageLabel=stage_label,
                percent=min(pct_end, max(pct_start, pct)),
                detail=detail,
                segmentsFound=base_segments_count + found,
                latestText=latest,
            )

        segs = await asyncio.to_thread(
            transcribe_track_local,
            wav_file,
            language=language,
            progress_cb=_on_progress,
        )
        _update_job(
            job_id,
            percent=pct_end,
            segmentsFound=base_segments_count + len(segs),
            latestText=segs[-1]["text"] if segs else "",
        )
        return segs

    mic_segments: list[dict[str, Any]] = []
    remote_segments: list[dict[str, Any]] = []
    mic_samples = None
    remote_samples = None
    dur_mic = 0.0
    dur_remote = 0.0
    mic_embs: dict[str, list[float]] = {}
    remote_embs: dict[str, list[float]] = {}

    mic_pct_end = 45 if (has_mic and has_remote) else 82
    remote_pct_start = 45 if (has_mic and has_remote) else 8

    if has_mic and mic_wav is not None:
        mic_samples, sr = await asyncio.to_thread(load_wav_float32, mic_wav)
        dur_mic = mic_samples.size / float(sr)
        raw_mic_segs = (
            await _run_asr(
                mic_wav,
                stage="transcribing_mic",
                stage_label="正在转写「我的声音」（麦克风）",
                pct_start=8,
                pct_end=mic_pct_end,
                base_segments_count=0,
            )
            if mic_samples.size > 0
            else []
        )
        if mode == "mic_only" and (expected_speakers is None or expected_speakers > 1):
            _update_job(
                job_id,
                stage="diarizing",
                stageLabel="正在进行说话人声纹分离",
                percent=85,
                detail="正在提取声纹特征并区分不同发言人...",
            )
            mic_segments, mic_embs = await asyncio.to_thread(
                assign_remote_speakers,
                mic_samples,
                raw_mic_segs,
                sr=sr,
                expected_speakers=expected_speakers,
                label_prefix="参会人",
                voiceprint_store=voiceprint_store,
            )
        else:
            mic_segments = [{**s, "speaker": my_name.strip() or "我"} for s in raw_mic_segs]

    if has_remote and remote_wav is not None:
        remote_samples, sr = await asyncio.to_thread(load_wav_float32, remote_wav)
        dur_remote = remote_samples.size / float(sr)
        raw_remote_segs = (
            await _run_asr(
                remote_wav,
                stage="transcribing_remote",
                stage_label="正在转写「腾讯会议」（系统音频）",
                pct_start=remote_pct_start,
                pct_end=82,
                base_segments_count=len(mic_segments),
            )
            if remote_samples.size > 0
            else []
        )
        _update_job(
            job_id,
            stage="diarizing",
            stageLabel="正在进行说话人声纹分离与回声抑制",
            percent=85,
            detail="正在为远端参会人匹配团队声纹并聚类分人...",
        )
        remote_segments, remote_embs = await asyncio.to_thread(
            assign_remote_speakers,
            remote_samples,
            raw_remote_segs,
            sr=sr,
            expected_speakers=expected_speakers,
            label_prefix="参会人",
            voiceprint_store=voiceprint_store,
        )

    echo_dropped = 0
    if (
        mic_segments
        and remote_segments
        and mic_samples is not None
        and remote_samples is not None
    ):
        _update_job(
            job_id,
            stage="diarizing",
            stageLabel="正在进行说话人声纹分离与回声抑制",
            percent=89,
            detail="正在比对双轨声学能量并滤除外放回声...",
        )
        mic_segments, echo_dropped = await asyncio.to_thread(
            filter_echo_segments,
            mic_segments,
            remote_segments,
            mic_samples,
            remote_samples,
        )

    total_duration = round(max(dur_mic, dur_remote), 2)
    if total_duration <= 0.0 and (mic_segments or remote_segments):
        total_duration = round(
            max(
                [float(s["end"]) for s in (mic_segments + remote_segments)] or [0.0]
            ),
            2,
        )

    merged_segments = _merge_and_normalize_segments(mic_segments, remote_segments)
    speaker_stats = compute_speaker_stats(merged_segments, total_duration=total_duration)

    _update_job(
        job_id,
        stage="analyzing",
        stageLabel="正在生成结构化会议纪要",
        percent=93,
        segmentsFound=len(merged_segments),
        detail=f"共合并 {len(merged_segments)} 段发言，正在提炼会议核心摘要、决议与待办行动项...",
    )
    analysis = await analyze_meeting(
        title=title,
        segments=merged_segments,
        duration=total_duration,
        llm_config=parsed_llm,
    )

    combined_embeddings = {**mic_embs, **remote_embs}

    return {
        "title": title,
        "durationSec": total_duration,
        "echoFilteredCount": echo_dropped,
        "segments": merged_segments,
        "speakerStats": speaker_stats,
        "speakerEmbeddings": combined_embeddings,
        "analysis": analysis,
    }


@app.post("/api/meetings/process")
async def process_meeting(
    title: str = Form("腾讯会议纪要"),
    mode: str = Form("dual"),
    language: str = Form("zh"),
    expected_speakers: int | None = Form(None),
    my_name: str = Form("我"),
    llm_config: str = Form(""),
    asr_config: str = Form(""),
    mic_audio: UploadFile | None = File(None),
    remote_audio: UploadFile | None = File(None),
    audio: UploadFile | None = File(None),
) -> dict[str, Any]:
    if not mic_audio and not remote_audio and not audio:
        raise HTTPException(status_code=400, detail="请至少上传一路音频文件（mic_audio / remote_audio / audio）")

    parsed_llm: dict[str, str] | None = None
    if llm_config.strip():
        try:
            parsed_llm = json.loads(llm_config)
        except json.JSONDecodeError:
            parsed_llm = None

    parsed_asr: dict[str, str] | None = None
    if asr_config.strip():
        try:
            parsed_asr = json.loads(asr_config)
        except json.JSONDecodeError:
            parsed_asr = None

    with tempfile.TemporaryDirectory(prefix="ms_proc_", dir=_ensure_tmp_root()) as tmpdir:
        tmp = Path(tmpdir)
        mic_wav: Path | None = None
        remote_wav: Path | None = None

        if mic_audio:
            m_ext = Path(mic_audio.filename or "mic.webm").suffix or ".webm"
            m_raw = tmp / f"mic_raw{m_ext}"
            m_raw.write_bytes(await mic_audio.read())
            if m_raw.stat().st_size > 0:
                mic_wav = convert_to_wav16k_mono(m_raw, tmp / "mic.wav")

        if remote_audio:
            r_ext = Path(remote_audio.filename or "remote.webm").suffix or ".webm"
            r_raw = tmp / f"remote_raw{r_ext}"
            r_raw.write_bytes(await remote_audio.read())
            if r_raw.stat().st_size > 0:
                remote_wav = convert_to_wav16k_mono(r_raw, tmp / "remote.wav")

        # Single uploaded file mode (imported audio or stereo mix)
        if audio and not mic_wav and not remote_wav:
            a_ext = Path(audio.filename or "audio.webm").suffix or ".webm"
            a_raw = tmp / f"single_raw{a_ext}"
            a_raw.write_bytes(await audio.read())
            channels = probe_audio_channels(a_raw)
            if mode == "dual" and channels >= 2:
                mic_wav, remote_wav = split_stereo_to_mono_wavs(
                    a_raw, tmp / "mic.wav", tmp / "remote.wav"
                )
            elif mode == "mic_only":
                mic_wav = convert_to_wav16k_mono(a_raw, tmp / "mic.wav")
            else:
                remote_wav = convert_to_wav16k_mono(a_raw, tmp / "remote.wav")

        return await _run_wav_tracks_pipeline(
            title=title,
            mode=mode,
            language=language,
            expected_speakers=expected_speakers,
            my_name=my_name,
            parsed_llm=parsed_llm,
            parsed_asr=parsed_asr,
            mic_wav=mic_wav,
            remote_wav=remote_wav,
        )


@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: str) -> dict[str, Any]:
    snap = _get_job_snapshot(job_id)
    if not snap:
        raise HTTPException(status_code=404, detail="未找到对应处理任务")
    return snap


async def _execute_native_job(job_id: str, payload: ProcessNativeRequest) -> None:
    try:
        session_dir = _resolve_session_dir(payload.sessionId)
        mic_candidate = session_dir / "mic.wav"
        remote_candidate = session_dir / "remote.wav"

        mic_wav = (
            mic_candidate
            if payload.mode in ("dual", "mic_only")
            and mic_candidate.is_file()
            and mic_candidate.stat().st_size > 44
            else None
        )
        remote_wav = (
            remote_candidate
            if payload.mode in ("dual", "system_only")
            and remote_candidate.is_file()
            and remote_candidate.stat().st_size > 44
            else None
        )
        if not mic_wav and not remote_wav:
            raise HTTPException(status_code=400, detail="会话目录中未找到有效的录音文件")

        _update_job(
            job_id,
            stage="preparing",
            stageLabel="正在校验双轨录音文件",
            percent=6,
            detail="正在加载本机 16kHz 录音轨道...",
        )
        with tempfile.TemporaryDirectory(prefix="ms_native_conv_", dir=_ensure_tmp_root()) as tmpdir:
            tmp = Path(tmpdir)
            if mic_wav:
                _, mic_sr = await asyncio.to_thread(load_wav_float32, mic_wav)
                if mic_sr != SAMPLE_RATE:
                    mic_wav = await asyncio.to_thread(convert_to_wav16k_mono, mic_wav, tmp / "mic.wav")
            if remote_wav:
                _, rem_sr = await asyncio.to_thread(load_wav_float32, remote_wav)
                if rem_sr != SAMPLE_RATE:
                    remote_wav = await asyncio.to_thread(convert_to_wav16k_mono, remote_wav, tmp / "remote.wav")

            result = await _run_wav_tracks_pipeline(
                title=payload.title,
                mode=payload.mode,
                language=payload.language,
                expected_speakers=payload.expectedSpeakers,
                my_name=payload.myName,
                parsed_llm=payload.llmConfig,
                parsed_asr=payload.asrConfig,
                mic_wav=mic_wav,
                remote_wav=remote_wav,
                job_id=job_id,
            )

        final_result = {
            **result,
            "nativeSessionId": payload.sessionId,
            "audioUrl": f"/api/native-recordings/{payload.sessionId}/audio",
        }
        _update_job(
            job_id,
            status="done",
            stage="done",
            stageLabel="全部处理完成",
            percent=100,
            segmentsFound=len(final_result["segments"]),
            detail=f"共识别 {len(final_result['segments'])} 段发言、{len(final_result['speakerStats'])} 位说话人",
            result=final_result,
        )
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        _update_job(
            job_id,
            status="error",
            stage="error",
            stageLabel="处理失败",
            detail=str(detail),
            error=str(detail),
        )


@app.post("/api/meetings/process-native/start")
async def start_process_native_meeting(payload: ProcessNativeRequest) -> dict[str, Any]:
    # Fail fast if session does not exist
    _resolve_session_dir(payload.sessionId)
    job_id = _create_job(payload.title)
    asyncio.create_task(_execute_native_job(job_id, payload))
    return {"jobId": job_id}


async def _execute_upload_job(
    job_id: str,
    *,
    tmpdir: str,
    title: str,
    mode: str,
    language: str,
    expected_speakers: int | None,
    my_name: str,
    parsed_llm: dict[str, str] | None,
    parsed_asr: dict[str, str] | None,
    mic_raw: Path | None,
    remote_raw: Path | None,
    single_raw: Path | None,
) -> None:
    try:
        tmp = Path(tmpdir)
        mic_wav: Path | None = None
        remote_wav: Path | None = None

        _update_job(
            job_id,
            stage="preparing",
            stageLabel="正在标准化音频格式",
            percent=6,
            detail="正在将导入的音视频文件转换为 16kHz 语音标准格式...",
        )
        if mic_raw and mic_raw.stat().st_size > 0:
            mic_wav = await asyncio.to_thread(convert_to_wav16k_mono, mic_raw, tmp / "mic.wav")
        if remote_raw and remote_raw.stat().st_size > 0:
            remote_wav = await asyncio.to_thread(convert_to_wav16k_mono, remote_raw, tmp / "remote.wav")
        if single_raw and not mic_wav and not remote_wav:
            channels = await asyncio.to_thread(probe_audio_channels, single_raw)
            if mode == "dual" and channels >= 2:
                mic_wav, remote_wav = await asyncio.to_thread(
                    split_stereo_to_mono_wavs, single_raw, tmp / "mic.wav", tmp / "remote.wav"
                )
            elif mode == "mic_only":
                mic_wav = await asyncio.to_thread(convert_to_wav16k_mono, single_raw, tmp / "mic.wav")
            else:
                remote_wav = await asyncio.to_thread(convert_to_wav16k_mono, single_raw, tmp / "remote.wav")

        result = await _run_wav_tracks_pipeline(
            title=title,
            mode=mode,
            language=language,
            expected_speakers=expected_speakers,
            my_name=my_name,
            parsed_llm=parsed_llm,
            parsed_asr=parsed_asr,
            mic_wav=mic_wav,
            remote_wav=remote_wav,
            job_id=job_id,
        )
        _update_job(
            job_id,
            status="done",
            stage="done",
            stageLabel="全部处理完成",
            percent=100,
            segmentsFound=len(result["segments"]),
            detail=f"共识别 {len(result['segments'])} 段发言、{len(result['speakerStats'])} 位说话人",
            result=result,
        )
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        _update_job(
            job_id,
            status="error",
            stage="error",
            stageLabel="处理失败",
            detail=str(detail),
            error=str(detail),
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.post("/api/meetings/process/start")
async def start_process_meeting(
    title: str = Form("腾讯会议纪要"),
    mode: str = Form("dual"),
    language: str = Form("zh"),
    expected_speakers: int | None = Form(None),
    my_name: str = Form("我"),
    llm_config: str = Form(""),
    asr_config: str = Form(""),
    mic_audio: UploadFile | None = File(None),
    remote_audio: UploadFile | None = File(None),
    audio: UploadFile | None = File(None),
) -> dict[str, Any]:
    if not mic_audio and not remote_audio and not audio:
        raise HTTPException(status_code=400, detail="请至少上传一路音频文件（mic_audio / remote_audio / audio）")

    parsed_llm: dict[str, str] | None = None
    if llm_config.strip():
        try:
            parsed_llm = json.loads(llm_config)
        except json.JSONDecodeError:
            parsed_llm = None

    parsed_asr: dict[str, str] | None = None
    if asr_config.strip():
        try:
            parsed_asr = json.loads(asr_config)
        except json.JSONDecodeError:
            parsed_asr = None

    tmpdir = tempfile.mkdtemp(prefix="ms_job_", dir=_ensure_tmp_root())
    tmp = Path(tmpdir)
    mic_raw: Path | None = None
    remote_raw: Path | None = None
    single_raw: Path | None = None

    try:
        if mic_audio:
            m_ext = Path(mic_audio.filename or "mic.webm").suffix or ".webm"
            mic_raw = tmp / f"mic_raw{m_ext}"
            mic_raw.write_bytes(await mic_audio.read())
        if remote_audio:
            r_ext = Path(remote_audio.filename or "remote.webm").suffix or ".webm"
            remote_raw = tmp / f"remote_raw{r_ext}"
            remote_raw.write_bytes(await remote_audio.read())
        if audio and not mic_raw and not remote_raw:
            a_ext = Path(audio.filename or "audio.webm").suffix or ".webm"
            single_raw = tmp / f"single_raw{a_ext}"
            single_raw.write_bytes(await audio.read())
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise

    job_id = _create_job(title)
    asyncio.create_task(
        _execute_upload_job(
            job_id,
            tmpdir=tmpdir,
            title=title,
            mode=mode,
            language=language,
            expected_speakers=expected_speakers,
            my_name=my_name,
            parsed_llm=parsed_llm,
            parsed_asr=parsed_asr,
            mic_raw=mic_raw,
            remote_raw=remote_raw,
            single_raw=single_raw,
        )
    )
    return {"jobId": job_id}


@app.post("/api/meetings/process-native")
async def process_native_meeting(payload: ProcessNativeRequest) -> dict[str, Any]:
    session_dir = _resolve_session_dir(payload.sessionId)
    mic_candidate = session_dir / "mic.wav"
    remote_candidate = session_dir / "remote.wav"

    mic_wav = (
        mic_candidate
        if payload.mode in ("dual", "mic_only")
        and mic_candidate.is_file()
        and mic_candidate.stat().st_size > 44
        else None
    )
    remote_wav = (
        remote_candidate
        if payload.mode in ("dual", "system_only")
        and remote_candidate.is_file()
        and remote_candidate.stat().st_size > 44
        else None
    )

    if not mic_wav and not remote_wav:
        raise HTTPException(status_code=400, detail="会话目录中未找到有效的录音文件")

    with tempfile.TemporaryDirectory(prefix="ms_native_conv_", dir=_ensure_tmp_root()) as tmpdir:
        tmp = Path(tmpdir)
        if mic_wav:
            _, mic_sr = await asyncio.to_thread(load_wav_float32, mic_wav)
            if mic_sr != SAMPLE_RATE:
                mic_wav = await asyncio.to_thread(convert_to_wav16k_mono, mic_wav, tmp / "mic.wav")
        if remote_wav:
            _, rem_sr = await asyncio.to_thread(load_wav_float32, remote_wav)
            if rem_sr != SAMPLE_RATE:
                remote_wav = await asyncio.to_thread(convert_to_wav16k_mono, remote_wav, tmp / "remote.wav")

        result = await _run_wav_tracks_pipeline(
            title=payload.title,
            mode=payload.mode,
            language=payload.language,
            expected_speakers=payload.expectedSpeakers,
            my_name=payload.myName,
            parsed_llm=payload.llmConfig,
            parsed_asr=payload.asrConfig,
            mic_wav=mic_wav,
            remote_wav=remote_wav,
        )

    return {
        **result,
        "nativeSessionId": payload.sessionId,
        "audioUrl": f"/api/native-recordings/{payload.sessionId}/audio",
    }


@app.get("/api/native-recordings")
async def list_native_recordings() -> dict[str, Any]:
    if not RECORDINGS_DIR.is_dir():
        return {"items": []}
    items: list[dict[str, Any]] = []
    entries = [p for p in RECORDINGS_DIR.iterdir() if p.is_dir() and _SESSION_ID_RE.fullmatch(p.name)]
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for d in entries[:30]:
        mic_f = d / "mic.wav"
        rem_f = d / "remote.wav"
        mix_f = d / "mixed.wav"
        mic_sz = mic_f.stat().st_size if mic_f.is_file() else 0
        rem_sz = rem_f.stat().st_size if rem_f.is_file() else 0
        mix_sz = mix_f.stat().st_size if mix_f.is_file() else 0
        max_sz = max(mic_sz, rem_sz, mix_sz)
        if max_sz <= 44:
            continue
        has_mic = mic_sz > 44
        has_remote = rem_sz > 44
        mode = "dual" if (has_mic and has_remote) else ("mic_only" if has_mic else "system_only")
        dur_sec = round(max(0, max_sz - 44) / float(SAMPLE_RATE * 2), 1)
        total_bytes = mic_sz + rem_sz + mix_sz
        m = re.match(r"^rec_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", d.name)
        if m:
            _, mo, da, hh, mi, _ = m.groups()
            suggested_title = f"腾讯会议纪要_{int(mo)}月{int(da)}日_{hh}{mi}"
            time_str = f"{m.group(1)}-{mo}-{da} {hh}:{mi}"
        else:
            suggested_title = d.name
            time_str = datetime.fromtimestamp(d.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        items.append(
            {
                "sessionId": d.name,
                "title": suggested_title,
                "recordedAt": time_str,
                "mode": mode,
                "hasMic": has_mic,
                "hasRemote": has_remote,
                "durationSec": dur_sec,
                "sizeMb": round(total_bytes / (1024 * 1024), 1),
            }
        )
    return {"items": items}


@app.get("/api/native-recordings/{session_id}/audio")
async def get_native_recording_audio(session_id: str) -> FileResponse:
    session_dir = _resolve_session_dir(session_id)
    for name in ("mixed.wav", "remote.wav", "mic.wav"):
        candidate = session_dir / name
        if candidate.is_file() and candidate.stat().st_size > 44:
            return FileResponse(candidate, media_type="audio/wav", filename=f"{session_id}.wav")
    for name in ("mixed.wav", "remote.wav", "mic.wav"):
        candidate = session_dir / name
        if candidate.is_file():
            return FileResponse(candidate, media_type="audio/wav", filename=f"{session_id}.wav")
    raise HTTPException(status_code=404, detail="未找到可回放的录音文件")


@app.post("/api/meetings/reanalyze")
async def reanalyze_meeting(payload: ReanalyzeRequest) -> dict[str, Any]:
    stats = compute_speaker_stats(payload.segments, total_duration=payload.duration)
    analysis = await analyze_meeting(
        title=payload.title,
        segments=payload.segments,
        duration=payload.duration,
        llm_config=payload.llmConfig,
    )
    return {
        "speakerStats": stats,
        "analysis": analysis,
    }


@app.exception_handler(Exception)
async def global_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=500, content={"detail": f"服务内部错误: {exc}"})


DIST_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/app", StaticFiles(directory=str(DIST_DIR), html=True), name="studio_app")
