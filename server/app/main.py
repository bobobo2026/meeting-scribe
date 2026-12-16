"""FastAPI application for meeting transcription, speaker diarization, voiceprint store, and AI analysis."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import os
import re
try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]
import shutil
import signal
import subprocess
import sys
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

from .analyzer import (
    CustomSummaryError,
    analyze_meeting,
    compute_speaker_stats,
    generate_custom_summary,
    get_llm_config_status,
    validate_custom_summary_input,
)
from .audio_utils import (
    SAMPLE_RATE,
    convert_to_wav16k_mono,
    detect_speech_activity,
    filter_echo_segments,
    find_safe_cut_point,
    load_wav_float32,
    probe_audio_channels,
    split_stereo_to_mono_wavs,
    suppress_acoustic_echo_bleed,
    write_wav_float32,
)
from .diarizer import (
    APP_SUPPORT_DIR,
    VoiceprintStore,
    assign_remote_speakers,
    ensure_campp_model_downloaded,
    extract_speaker_embedding,
    extract_speaker_mean_embedding,
    get_diarizer_backend_info,
    release_diarizer_session,
)
from .transcriber import (
    DEFAULT_MODEL_REPO,
    TranscriptionCancelledError,
    download_whisper_model,
    get_cached_model_bytes,
    get_default_model_repo,
    get_expected_model_size_mb,
    get_local_whisper_engine,
    get_runtime_engine_tag,
    is_local_model_cached,
    is_whisper_model_loaded,
    release_whisper_memory,
    transcribe_track_local,
    transcribe_track_remote,
)

from contextlib import asynccontextmanager


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    if (
        os.environ.get("MEETING_SCRIBE_DISABLE_AUTO_MIGRATE", "").strip() != "1"
        and "PYTEST_CURRENT_TEST" not in os.environ
    ):
        threading.Thread(
            target=_auto_migrate_legacy_history_and_voiceprints,
            name="campp-history-migrator",
            daemon=True,
        ).start()
    try:
        yield
    finally:
        _cancel_all_active_jobs()


app = FastAPI(title="腾讯会议纪要助手 - 本地语音转写与分析引擎", version="0.1.0", lifespan=_app_lifespan)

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
_env_web_dir = os.getenv("MEETING_SCRIBE_WEB_DIR", "").strip()
DIST_DIR = Path(_env_web_dir) if _env_web_dir else (ROOT_DIR / "extension" / "dist")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


def _ensure_tmp_root() -> str:
    SERVER_TMP_DIR.mkdir(parents=True, exist_ok=True)
    return str(SERVER_TMP_DIR)

_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
_MIGRATE_LOCK = threading.Lock()
_GENERIC_SPEAKER_RE = re.compile(r"^(参会人\s*[A-Z0-9]+|腾讯会议参会人|未知发言人)$")


def _is_generic_speaker_label(name: str, my_name: str = "我") -> bool:
    s = (name or "").strip()
    if not s or s == my_name:
        return True
    return bool(_GENERIC_SPEAKER_RE.fullmatch(s))


def _is_legacy_diarizer_record(saved: dict[str, Any]) -> bool:
    """Return True if a persisted meeting record predates CAM++ 192-dim diarization."""
    if not isinstance(saved, dict) or not saved.get("segments"):
        return False
    if saved.get("diarizerModel") == "campplus-192":
        return False
    embs = saved.get("speakerEmbeddings")
    if isinstance(embs, dict) and embs:
        # If all embeddings are already 192-dim, treat as modern
        if all(isinstance(v, list) and len(v) == 192 for v in embs.values()):
            return False
    return True


def _upgrade_legacy_voiceprints_from_disk() -> int:
    """
    Silently upgrade legacy 74-dim MFCC voiceprints in voiceprints.json to 192-dim CAM++
    using existing cleanly labeled recordings on disk (preferring single-remote-speaker sessions).
    """
    info = get_diarizer_backend_info()
    if info.get("diarizerModel") != "campplus-192":
        return 0
    if not RECORDINGS_DIR.is_dir():
        return 0

    legacy_names = [
        vp["name"]
        for vp in voiceprint_store.list_voiceprints()
        if vp.get("embeddingDim", 0) != 192
    ]
    if not legacy_names:
        return 0

    # Collect clean candidate recordings for each legacy voiceprint name
    entries = [p for p in RECORDINGS_DIR.iterdir() if p.is_dir() and _SESSION_ID_RE.fullmatch(p.name)]
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    upgraded = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    for target_name in legacy_names:
        best_session: tuple[float, Path, list[dict[str, Any]]] | None = None
        for d in entries[:40]:
            res_f = d / "result.json"
            rem_f = d / "remote.wav"
            if not (res_f.is_file() and rem_f.is_file() and rem_f.stat().st_size > 44):
                continue
            try:
                saved = json.loads(res_f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            rem_segs = [s for s in (saved.get("segments") or []) if s.get("source") != "mic"]
            if not rem_segs:
                continue
            matching = [
                s for s in rem_segs
                if str(s.get("speaker", "")).strip() == target_name
                and (float(s.get("end", 0)) - float(s.get("start", 0))) >= 1.2
            ]
            if len(matching) < 3:
                continue
            purity = len(matching) / float(len(rem_segs))
            # Only pre-upgrade from sessions where target_name is clearly dominant (>= 75% purity)
            if purity >= 0.75:
                score = purity * 100.0 + min(len(matching), 30)
                if best_session is None or score > best_session[0]:
                    best_session = (score, rem_f, matching)

        if best_session is not None:
            _, rem_wav_path, segs = best_session
            try:
                rem_samples, sr_rem = load_wav_float32(rem_wav_path)
                vecs = []
                for s in segs[:40]:
                    s_i = max(0, int(float(s["start"]) * sr_rem))
                    e_i = min(rem_samples.size, int(float(s["end"]) * sr_rem))
                    if e_i - s_i >= int(sr_rem * 1.0):
                        v = extract_speaker_embedding(rem_samples[s_i:e_i], sr=sr_rem)
                        if v.size == 192 and float(np.linalg.norm(v)) > 1e-6:
                            vecs.append(v)
                if len(vecs) >= 2:
                    mean_v = np.mean(np.vstack(vecs).astype(np.float64), axis=0)
                    norm = float(np.linalg.norm(mean_v))
                    if norm > 1e-8:
                        mean_v = mean_v / norm
                        voiceprint_store.upsert_voiceprint(
                            name=target_name,
                            embedding=[round(float(x), 6) for x in mean_v],
                            updated_at=now_iso,
                        )
                        upgraded += 1
            except Exception:
                continue
    return upgraded


def _upgrade_single_session_result_sync(session_dir: Path) -> dict[str, Any] | None:
    """
    Transparently upgrade a single legacy session's result.json using CAM++ 192-dim diarization,
    preserving valid user-assigned real names and upgrading matching legacy voiceprints.
    """
    result_file = session_dir / "result.json"
    if not result_file.is_file():
        return None
    try:
        saved = json.loads(result_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    info = get_diarizer_backend_info()
    if info.get("diarizerModel") != "campplus-192" or not _is_legacy_diarizer_record(saved):
        return saved

    with _MIGRATE_LOCK:
        # Re-read under lock in case another caller just upgraded this session
        try:
            saved = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not _is_legacy_diarizer_record(saved):
            return saved

        raw_segments = [dict(s) for s in (saved.get("segments") or []) if str(s.get("text", "")).strip()]
        if not raw_segments:
            return saved

        mode = str(saved.get("mode") or "dual")
        mic_path = session_dir / "mic.wav"
        remote_path = session_dir / "remote.wav"
        mic_indices = [i for i, s in enumerate(raw_segments) if s.get("source") == "mic"]
        rem_indices = [i for i, s in enumerate(raw_segments) if s.get("source") != "mic"]
        my_label = next(
            (str(raw_segments[i].get("speaker", "")).strip() for i in mic_indices if str(raw_segments[i].get("speaker", "")).strip()),
            "我",
        ) or "我"

        updated_segments = [dict(s) for s in raw_segments]
        mic_embs: dict[str, list[float]] = {}
        remote_embs: dict[str, list[float]] = {}

        def _preserve_legacy_real_names(
            old_subset: list[dict[str, Any]],
            new_subset: list[dict[str, Any]],
            embs_map: dict[str, list[float]],
        ) -> tuple[list[dict[str, Any]], dict[str, list[float]]]:
            """If a CAM++ cluster got a generic label ('参会人 A') yet old labels had a clear
            unassigned real name (e.g. '云鹏'), carry it over and upgrade legacy voiceprint."""
            used_real = {
                str(s.get("speaker", "")).strip()
                for s in new_subset
                if not _is_generic_speaker_label(str(s.get("speaker", "")), my_label)
            }
            generic_groups: dict[str, list[int]] = {}
            for pos, s in enumerate(new_subset):
                lbl = str(s.get("speaker", "")).strip()
                if _is_generic_speaker_label(lbl, my_label):
                    generic_groups.setdefault(lbl, []).append(pos)

            legacy_vp_names = {
                vp["name"]
                for vp in voiceprint_store.list_voiceprints()
                if vp.get("embeddingDim", 0) != 192
            }
            now_iso = datetime.now(timezone.utc).isoformat()
            remap: dict[str, str] = {}

            for gen_lbl, positions in generic_groups.items():
                vote_counts: dict[str, int] = {}
                for pos in positions:
                    old_lbl = str(old_subset[pos].get("speaker", "")).strip()
                    if not _is_generic_speaker_label(old_lbl, my_label) and old_lbl not in used_real:
                        vote_counts[old_lbl] = vote_counts.get(old_lbl, 0) + 1
                if not vote_counts:
                    continue
                total_votes = sum(vote_counts.values())
                best_name, best_cnt = max(vote_counts.items(), key=lambda kv: kv[1])
                if best_cnt >= 2 and (best_cnt / float(total_votes)) >= 0.6:
                    remap[gen_lbl] = best_name
                    used_real.add(best_name)
                    if best_name in legacy_vp_names and gen_lbl in embs_map:
                        try:
                            voiceprint_store.upsert_voiceprint(
                                name=best_name,
                                embedding=embs_map[gen_lbl],
                                updated_at=now_iso,
                            )
                            legacy_vp_names.discard(best_name)
                        except Exception:
                            pass

            if not remap:
                return new_subset, embs_map

            renamed_segs = [
                {**s, "speaker": remap.get(str(s.get("speaker", "")), str(s.get("speaker", "")))}
                for s in new_subset
            ]
            renamed_embs = {remap.get(k, k): v for k, v in embs_map.items()}
            return renamed_segs, renamed_embs

        did_run = False
        if mode == "mic_only" and mic_indices and mic_path.is_file() and mic_path.stat().st_size > 44:
            try:
                mic_samples, sr_mic = load_wav_float32(mic_path)
                mic_subset = [raw_segments[i] for i in mic_indices]
                labeled_mic, mic_embs = assign_remote_speakers(
                    mic_samples,
                    mic_subset,
                    sr=sr_mic,
                    expected_speakers=None,
                    label_prefix="参会人",
                    voiceprint_store=voiceprint_store,
                )
                labeled_mic, mic_embs = _preserve_legacy_real_names(mic_subset, labeled_mic, mic_embs)
                for pos, orig_idx in enumerate(mic_indices):
                    updated_segments[orig_idx] = labeled_mic[pos]
                did_run = True
            except Exception:
                return saved
        elif mic_indices and mic_path.is_file() and mic_path.stat().st_size > 44:
            try:
                mic_samples, sr_mic = load_wav_float32(mic_path)
                mic_subset = [raw_segments[i] for i in mic_indices]
                mic_spk = str(mic_subset[0].get("speaker") or my_label).strip() or my_label
                mean_mic = extract_speaker_mean_embedding(mic_samples, mic_subset, sr=sr_mic)
                if mean_mic:
                    mic_embs[mic_spk] = mean_mic
            except Exception:
                pass

        if rem_indices and remote_path.is_file() and remote_path.stat().st_size > 44:
            try:
                rem_samples, sr_rem = load_wav_float32(remote_path)
                rem_subset = [raw_segments[i] for i in rem_indices]
                labeled_rem, remote_embs = assign_remote_speakers(
                    rem_samples,
                    rem_subset,
                    sr=sr_rem,
                    expected_speakers=None,
                    label_prefix="参会人",
                    voiceprint_store=voiceprint_store,
                )
                labeled_rem, remote_embs = _preserve_legacy_real_names(rem_subset, labeled_rem, remote_embs)
                for pos, orig_idx in enumerate(rem_indices):
                    updated_segments[orig_idx] = labeled_rem[pos]
                did_run = True
            except Exception:
                return saved

        if not did_run:
            saved["diarizerModel"] = "campplus-192"
            _save_native_session_result(session_dir.name, saved)
            return saved

        total_dur = max(
            float(saved.get("durationSec") or 0.0),
            _pcm16_duration_sec(mic_path) if mic_path.is_file() else 0.0,
            _pcm16_duration_sec(remote_path) if remote_path.is_file() else 0.0,
        )
        saved["segments"] = updated_segments
        saved["speakerStats"] = compute_speaker_stats(updated_segments, total_duration=total_dur or None)
        saved["speakerEmbeddings"] = {**mic_embs, **remote_embs}
        saved["diarizerModel"] = "campplus-192"
        _save_native_session_result(session_dir.name, saved)
        return saved


def _auto_migrate_legacy_history_and_voiceprints() -> None:
    """Background startup task: silently upgrade legacy MFCC voiceprints & history to CAM++."""
    try:
        time.sleep(0.8)
        ensure_campp_model_downloaded(timeout_sec=25.0)
        info = get_diarizer_backend_info()
        if info.get("diarizerModel") != "campplus-192":
            return
        if not RECORDINGS_DIR.is_dir():
            return
        with _MIGRATE_LOCK:
            _upgrade_legacy_voiceprints_from_disk()
        entries = [p for p in RECORDINGS_DIR.iterdir() if p.is_dir() and _SESSION_ID_RE.fullmatch(p.name)]
        # Process newest sessions first (also tends to have cleanest single-speaker voiceprints first)
        entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for d in entries[:40]:
            if (d / "result.json").is_file():
                _upgrade_single_session_result_sync(d)
    except Exception:
        pass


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
        resume_ev = threading.Event()
        resume_ev.set()
        cancel_ev = threading.Event()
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
            "_resumeEvent": resume_ev,
            "_cancelEvent": cancel_ev,
        }
    return job_id


def _job_wait_or_cancel_sync(job_id: str | None) -> None:
    """Cooperative pause/cancel checkpoint safe to call from worker threads."""
    if not job_id:
        return
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        resume_ev: threading.Event = job["_resumeEvent"]
        cancel_ev: threading.Event = job["_cancelEvent"]
    if cancel_ev.is_set():
        raise TranscriptionCancelledError("用户已取消当前转写任务")
    if not resume_ev.is_set():
        while not resume_ev.wait(timeout=0.25):
            if cancel_ev.is_set():
                raise TranscriptionCancelledError("用户已取消当前转写任务")
        if cancel_ev.is_set():
            raise TranscriptionCancelledError("用户已取消当前转写任务")


async def _job_wait_or_cancel_async(job_id: str | None) -> None:
    if not job_id:
        return
    await asyncio.to_thread(_job_wait_or_cancel_sync, job_id)


def _update_job(job_id: str | None, **fields: Any) -> None:
    if not job_id:
        return
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        # Don't accidentally overwrite explicit paused/cancelled status with routine progress updates
        cur_status = job.get("status")
        if cur_status == "cancelled" and fields.get("status") not in ("cancelled",):
            return
        if cur_status == "paused" and "status" not in fields:
            fields = {k: v for k, v in fields.items() if k not in ("stageLabel",)}
        job.update(fields)
        job["elapsedSec"] = round(max(0.0, time.monotonic() - float(job.get("_startedAt", 0.0))), 1)


def _cancel_all_active_jobs() -> None:
    """Unblock any paused/running worker threads cleanly during server shutdown."""
    with _JOBS_LOCK:
        for job in _JOBS.values():
            if job.get("status") in ("running", "paused"):
                cancel_ev = job.get("_cancelEvent")
                resume_ev = job.get("_resumeEvent")
                if isinstance(cancel_ev, threading.Event):
                    cancel_ev.set()
                if isinstance(resume_ev, threading.Event):
                    resume_ev.set()


def _get_job_snapshot(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return None
        snap = {k: v for k, v in job.items() if not k.startswith("_")}
        snap["paused"] = snap.get("status") == "paused"
        snap["cancelled"] = snap.get("status") == "cancelled"
        if snap.get("status") in ("running", "paused"):
            snap["elapsedSec"] = round(max(0.0, time.monotonic() - float(job.get("_startedAt", 0.0))), 1)
        return snap


def _save_native_session_result(session_id: str, record_payload: dict[str, Any]) -> None:
    """Persist completed/edited meeting transcript & analysis to recordings/<sessionId>/result.json."""
    try:
        session_dir = _resolve_session_dir(session_id)
    except HTTPException:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    to_save = {
        **record_payload,
        "nativeSessionId": session_id,
        "audioUrl": f"/api/native-recordings/{session_id}/audio",
        "createdAt": str(record_payload.get("createdAt") or now_iso),
        "updatedAt": now_iso,
    }
    target = session_dir / "result.json"
    tmp_target = session_dir / f"result.{uuid.uuid4().hex[:6]}.tmp"
    try:
        tmp_target.write_text(json.dumps(to_save, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_target.replace(target)
    except OSError:
        try:
            tmp_target.unlink(missing_ok=True)
        except OSError:
            pass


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


class CustomSummaryRequest(BaseModel):
    title: str = Field(default="未命名录音", max_length=200)
    duration: float = 0.0
    recordedAt: str = Field(default="", max_length=64)
    segments: list[dict[str, Any]] = Field(default_factory=list)
    templateName: str = Field(default="", max_length=80)
    templatePrompt: str = Field(default="", max_length=20000)
    llmConfig: dict[str, str] | None = None


class VoiceprintUpsertRequest(BaseModel):
    name: str
    embedding: list[float]


class VoiceprintSuggestRequest(BaseModel):
    embedding: list[float] = Field(default_factory=list)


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
    asrConfig: dict[str, str] | None = None


class LiveNativeBatchRequest(BaseModel):
    sessionId: str
    mode: str = "dual"
    micCursorSec: float = 0.0
    remoteCursorSec: float = 0.0
    language: str = "zh"
    myName: str = "我"
    isFinal: bool = False
    asrConfig: dict[str, str] | None = None
    micContext: str = ""
    remoteContext: str = ""


class FinalizeLiveNativeRequest(BaseModel):
    sessionId: str
    title: str = "腾讯会议纪要"
    mode: str = "dual"
    language: str = "zh"
    expectedSpeakers: int | None = None
    myName: str = "我"
    micCursorSec: float = 0.0
    remoteCursorSec: float = 0.0
    micSegments: list[dict[str, Any]] = Field(default_factory=list)
    remoteSegments: list[dict[str, Any]] = Field(default_factory=list)
    acousticEchoMutedSec: float = 0.0
    llmConfig: dict[str, str] | None = None
    asrConfig: dict[str, str] | None = None


class RediarizeNativeRequest(BaseModel):
    sessionId: str
    mode: str = "dual"
    expectedSpeakers: int | None = None
    myName: str = "我"
    segments: list[dict[str, Any]] = Field(default_factory=list)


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


def _current_rss_mb() -> float:
    if sys.platform == "darwin":
        try:
            class _MachTaskBasicInfo(ctypes.Structure):
                _fields_ = [
                    ("virtual_size", ctypes.c_uint64),
                    ("resident_size", ctypes.c_uint64),
                    ("resident_size_max", ctypes.c_uint64),
                    ("user_time", ctypes.c_uint32 * 2),
                    ("system_time", ctypes.c_uint32 * 2),
                    ("policy", ctypes.c_int32),
                    ("suspend_count", ctypes.c_int32),
                ]

            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            libc.mach_task_self.restype = ctypes.c_uint32
            info = _MachTaskBasicInfo()
            count = ctypes.c_uint32(ctypes.sizeof(info) // ctypes.sizeof(ctypes.c_int32))
            if libc.task_info(libc.mach_task_self(), 20, ctypes.byref(info), ctypes.byref(count)) == 0:
                return round(info.resident_size / (1024 * 1024), 1)
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_uint32),
                    ("PageFaultCount", ctypes.c_uint32),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            h_proc = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
            if ctypes.windll.psapi.GetProcessMemoryInfo(h_proc, ctypes.byref(counters), counters.cb):  # type: ignore[attr-defined]
                return round(counters.WorkingSetSize / (1024 * 1024), 1)
        except Exception:
            pass
        return 0.0
    if resource is None:
        return 0.0
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return round(usage / (1024 * 1024), 1)
    return round(usage / 1024, 1)


def _is_pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_uint32(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_self() -> None:
    if sys.platform == "win32":
        os._exit(0)
    os.kill(os.getpid(), signal.SIGTERM)


def _start_parent_watchdog() -> None:
    """Auto-exit this server if launched by the desktop app and the parent app terminates or crashes."""
    raw_ppid = os.getenv("MEETING_SCRIBE_PARENT_PID", "").strip()
    if not raw_ppid.isdigit():
        return
    target_pid = int(raw_ppid)
    if target_pid <= 1:
        return

    def _watch() -> None:
        while True:
            time.sleep(3.0)
            if not _is_pid_alive(target_pid):
                release_whisper_memory(unload_model=True)
                _terminate_self()
                return

    t = threading.Thread(target=_watch, name="parent-pid-watchdog", daemon=True)
    t.start()


_start_parent_watchdog()


@app.get("/health")
async def health() -> dict[str, Any]:
    active_repo = get_default_model_repo()
    cached, resolved_path = is_local_model_cached(active_repo)
    return {
        "status": "ok",
        "engine": get_local_whisper_engine(),
        "engineDetail": get_runtime_engine_tag(),
        "modelRepo": active_repo,
        "localModelCached": cached,
        "resolvedModelPath": resolved_path,
        "voiceprintsCount": len(voiceprint_store.list_voiceprints()),
        "nativeSupport": True,
        "modelLoaded": is_whisper_model_loaded(),
        "rssMb": _current_rss_mb(),
        **get_diarizer_backend_info(),
        **get_llm_config_status(),
    }


@app.post("/api/shutdown")
async def shutdown_engine(request: Request) -> dict[str, Any]:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="仅允许本机关闭服务")

    def _delayed_exit() -> None:
        _cancel_all_active_jobs()
        time.sleep(0.12)
        release_diarizer_session()
        release_whisper_memory(unload_model=True)
        _terminate_self()

    threading.Thread(target=_delayed_exit, daemon=True).start()
    return {"shuttingDown": True}


_EXPORTED_PATHS_LOCK = threading.Lock()
_EXPORTED_PATHS: list[str] = []
_MAX_EXPORTED_PATHS = 200


def _default_downloads_dir() -> Path:
    override = os.getenv("MEETING_SCRIBE_DOWNLOADS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "Downloads"


def _sanitize_export_filename(raw: str, fallback: str = "会议纪要.md") -> str:
    normalized = (raw or "").replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    leaf = parts[-1] if parts else ""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", leaf).strip().lstrip(".").strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    if len(cleaned) > 120:
        p = Path(cleaned)
        ext = p.suffix
        stem = p.stem
        max_stem = max(16, 115 - len(ext))
        cleaned = f"{stem[:max_stem]}{ext}" if ext else stem[:120]
    return cleaned


def _allocate_unique_download_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    canon_dir = directory.resolve()
    safe_name = _sanitize_export_filename(filename)
    p = Path(safe_name)
    stem = p.stem if p.suffix else safe_name
    ext = p.suffix

    candidate = (canon_dir / safe_name).resolve()
    counter = 1
    while candidate.exists() and counter < 1000:
        next_name = f"{stem} ({counter}){ext}" if ext else f"{stem} ({counter})"
        candidate = (canon_dir / next_name).resolve()
        counter += 1
    if candidate.exists():
        ts = int(time.time())
        next_name = f"{stem}_{ts}{ext}" if ext else f"{stem}_{ts}"
        candidate = (canon_dir / next_name).resolve()

    if candidate.parent != canon_dir:
        raise HTTPException(status_code=400, detail="非法导出文件名")
    return candidate


def _register_exported_path(path: Path) -> None:
    resolved = str(path.resolve())
    with _EXPORTED_PATHS_LOCK:
        if resolved in _EXPORTED_PATHS:
            _EXPORTED_PATHS.remove(resolved)
        _EXPORTED_PATHS.append(resolved)
        if len(_EXPORTED_PATHS) > _MAX_EXPORTED_PATHS:
            del _EXPORTED_PATHS[: len(_EXPORTED_PATHS) - _MAX_EXPORTED_PATHS]


def _validate_reveal_path(raw_path: str, downloads_dir: Path | None = None) -> Path | None:
    trimmed = (raw_path or "").strip()
    if not trimmed or "\x00" in trimmed:
        return None
    segments = trimmed.replace("\\", "/").split("/")
    if ".." in segments:
        return None
    candidate = Path(trimmed)
    if not candidate.is_file():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None

    dl_dir = (downloads_dir or _default_downloads_dir()).resolve()
    try:
        resolved.relative_to(dl_dir)
        return resolved
    except ValueError:
        pass

    with _EXPORTED_PATHS_LOCK:
        if str(resolved) in _EXPORTED_PATHS:
            return resolved
    return None


def _reveal_path_in_os(target: Path) -> bool:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if sys.platform == "win32":
            subprocess.Popen(["explorer.exe", f"/select,{target}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        subprocess.Popen(["xdg-open", str(target.parent)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


class LocalExportFileRequest(BaseModel):
    filename: str = "会议纪要.md"
    textContent: str | None = None
    base64Content: str | None = None
    sessionId: str | None = None
    autoReveal: bool = True


class LocalRevealFileRequest(BaseModel):
    path: str


def _require_loopback(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="仅允许本机请求访问该接口")


@app.post("/api/local/export-file")
async def local_export_file(request: Request, payload: LocalExportFileRequest) -> dict[str, Any]:
    _require_loopback(request)
    downloads_dir = _default_downloads_dir()
    dest = _allocate_unique_download_path(downloads_dir, payload.filename)

    if payload.textContent is not None:
        dest.write_text(payload.textContent, encoding="utf-8")
    elif payload.base64Content:
        try:
            raw_bytes = base64.b64decode(payload.base64Content, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="导出文件内容编码无效")
        dest.write_bytes(raw_bytes)
    elif payload.sessionId:
        session_dir = _resolve_session_dir(payload.sessionId)
        src: Path | None = None
        for name in ("mixed.wav", "remote.wav", "mic.wav"):
            cand = session_dir / name
            if cand.is_file():
                src = cand
                break
        if src is None:
            raise HTTPException(status_code=404, detail="未找到对应的录音文件")
        shutil.copy2(src, dest)
    else:
        raise HTTPException(status_code=400, detail="缺少可导出的内容")

    _register_exported_path(dest)
    revealed = _reveal_path_in_os(dest) if payload.autoReveal else False
    folder_name = "下载" if dest.parent.resolve() == downloads_dir.resolve() else (dest.parent.name or "下载")
    return {
        "saved": True,
        "path": str(dest),
        "filename": dest.name,
        "folderName": folder_name,
        "revealed": revealed,
    }


@app.post("/api/local/reveal-file")
async def local_reveal_file(request: Request, payload: LocalRevealFileRequest) -> dict[str, Any]:
    _require_loopback(request)
    safe_target = _validate_reveal_path(payload.path)
    if safe_target is None:
        raise HTTPException(status_code=403, detail="不允许打开该路径：文件不存在或不在允许的导出目录中")
    revealed = _reveal_path_in_os(safe_target)
    if not revealed:
        raise HTTPException(status_code=500, detail="打开文件夹失败")
    return {"revealed": True, "path": str(safe_target)}


_MODEL_DL_LOCK = threading.Lock()
_MODEL_DL_STATE: dict[str, Any] = {
    "downloading": False,
    "error": None,
    "message": "",
}


def _build_model_status() -> dict[str, Any]:
    active_repo = get_default_model_repo()
    expected_mb = get_expected_model_size_mb(active_repo)
    size_label = f"约 {round(expected_mb / 1024.0, 1)} GB" if expected_mb >= 900 else f"约 {int(expected_mb)} MB"
    cached, resolved = is_local_model_cached(active_repo)
    dl_bytes = get_cached_model_bytes(active_repo)
    dl_mb = round(dl_bytes / (1024 * 1024), 1)
    with _MODEL_DL_LOCK:
        downloading = bool(_MODEL_DL_STATE["downloading"])
        err = _MODEL_DL_STATE["error"]
        msg = str(_MODEL_DL_STATE["message"] or "")
    if cached:
        pct = 100
        downloading = False
        msg = "本机免费 Whisper 语音模型已就绪（永久离线可用）"
    elif downloading:
        pct = max(2, min(98, int((dl_mb / max(1.0, expected_mb)) * 100)))
        if dl_mb > 1.0:
            msg = f"正在下载本机免费 Whisper 语音模型：{dl_mb:.0f} / {expected_mb:.0f} MB ({pct}%)..."
        elif not msg:
            msg = f"正在连接国内加速镜像下载 Whisper 语音模型（{size_label}，仅首次需要）..."
    else:
        pct = 0
        if not msg:
            msg = "尚未下载本机 Whisper 语音模型（点击下方按钮一键下载，完成后永久免费离线可用）"
    return {
        "cached": cached,
        "modelRepo": active_repo,
        "resolvedPath": resolved if cached else "",
        "downloading": downloading,
        "percent": pct,
        "downloadedMb": dl_mb,
        "totalMb": expected_mb,
        "message": msg,
        "error": err,
    }


@app.get("/api/model/status")
async def get_model_status() -> dict[str, Any]:
    return _build_model_status()


@app.post("/api/model/download")
async def start_model_download() -> dict[str, Any]:
    active_repo = get_default_model_repo()
    expected_mb = get_expected_model_size_mb(active_repo)
    size_label = f"约 {round(expected_mb / 1024.0, 1)} GB" if expected_mb >= 900 else f"约 {int(expected_mb)} MB"
    cached, _ = is_local_model_cached(active_repo)
    if cached:
        return _build_model_status()
    with _MODEL_DL_LOCK:
        if _MODEL_DL_STATE["downloading"]:
            return _build_model_status()
        _MODEL_DL_STATE["downloading"] = True
        _MODEL_DL_STATE["error"] = None
        _MODEL_DL_STATE["message"] = f"正在连接镜像下载本机免费 Whisper 语音模型（{size_label}，仅首次需要）..."

    def _worker() -> None:
        try:
            download_whisper_model(active_repo)
            ensure_campp_model_downloaded()
            with _MODEL_DL_LOCK:
                _MODEL_DL_STATE["downloading"] = False
                _MODEL_DL_STATE["error"] = None
                _MODEL_DL_STATE["message"] = "Whisper 与 CAM++ 深度声纹模型均已下载完成！"
        except Exception as exc:
            with _MODEL_DL_LOCK:
                _MODEL_DL_STATE["downloading"] = False
                _MODEL_DL_STATE["error"] = f"下载语音模型失败：{exc}"
                _MODEL_DL_STATE["message"] = f"下载语音模型失败：{exc}"

    threading.Thread(target=_worker, name="whisper-model-dl", daemon=True).start()
    return _build_model_status()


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


@app.post("/api/voiceprints/suggest")
async def suggest_voiceprints(payload: VoiceprintSuggestRequest) -> dict[str, Any]:
    emb = np.asarray(payload.embedding, dtype=np.float32) if payload.embedding else None
    return {"items": voiceprint_store.rank_matches(emb)}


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


def _pcm16_duration_sec(track_path: Path) -> float:
    if not track_path.is_file():
        return 0.0
    try:
        size = track_path.stat().st_size
    except OSError:
        return 0.0
    if size <= 44:
        return 0.0
    return (size - 44) / float(SAMPLE_RATE * 2)


def _read_pcm16_slice(track_path: Path, start_sec: float, end_sec: float) -> np.ndarray:
    if not track_path.is_file():
        return np.zeros(0, dtype=np.float32)
    s_sec = max(0.0, float(start_sec))
    e_sec = max(s_sec, float(end_sec))
    start_sample = int(round(s_sec * SAMPLE_RATE))
    end_sample = int(round(e_sec * SAMPLE_RATE))
    if end_sample <= start_sample:
        return np.zeros(0, dtype=np.float32)

    byte_offset = 44 + start_sample * 2
    byte_len = (end_sample - start_sample) * 2
    with open(track_path, "rb") as f:
        f.seek(0, 2)
        file_size = f.tell()
        if file_size <= byte_offset:
            return np.zeros(0, dtype=np.float32)
        f.seek(byte_offset)
        raw = f.read(byte_len)

    usable = len(raw) - (len(raw) % 2)
    if usable < 2:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) / 32768.0


def _match_live_voiceprint(
    samples: np.ndarray,
    rel_start: float,
    rel_end: float,
    sr: int = SAMPLE_RATE,
) -> str:
    """Fast per-segment voiceprint lookup during live streaming (falls back to generic label)."""
    if not voiceprint_store.list_voiceprints():
        return "腾讯会议参会人"
    s_idx = max(0, int(rel_start * sr))
    e_idx = min(samples.size, int(rel_end * sr))
    if e_idx - s_idx < int(sr * 0.45):
        return "腾讯会议参会人"
    emb = extract_speaker_embedding(samples[s_idx:e_idx], sr=sr)
    if float(np.linalg.norm(emb)) <= 1e-6:
        return "腾讯会议参会人"
    matched_name, _score = voiceprint_store.match_embedding(emb)
    return matched_name or "腾讯会议参会人"


def _should_use_remote_asr(parsed_asr: dict[str, str] | None) -> bool:
    if not parsed_asr or parsed_asr.get("mode") != "cloud":
        return False
    api_key = str(parsed_asr.get("apiKey") or "").strip()
    if not api_key:
        return False
    api_base = str(parsed_asr.get("apiBase") or "").strip()
    model = str(parsed_asr.get("model") or "").strip().lower()
    return bool(api_base or model.startswith(("gemini-", "models/gemini-")))


async def _transcribe_live_slice_pair(
    *,
    session_dir: Path,
    mode: str,
    mic_cursor: float,
    remote_cursor: float,
    language: str,
    my_name: str,
    is_final: bool,
    parsed_asr: dict[str, str] | None = None,
    mic_context: str = "",
    remote_context: str = "",
) -> dict[str, Any]:
    use_remote_asr = _should_use_remote_asr(parsed_asr)
    mic_path = session_dir / "mic.wav"
    remote_path = session_dir / "remote.wav"
    use_mic = mode in ("dual", "mic_only") and mic_path.is_file()
    use_remote = mode in ("dual", "system_only") and remote_path.is_file()

    # Keep 0.4s safety margin behind live writer while actively recording
    margin = 0.0 if is_final else 0.4
    avail_mic = max(0.0, _pcm16_duration_sec(mic_path) - margin) if use_mic else 0.0
    avail_remote = max(0.0, _pcm16_duration_sec(remote_path) - margin) if use_remote else 0.0

    next_mic_cursor = mic_cursor
    next_remote_cursor = remote_cursor
    mic_out: list[dict[str, Any]] = []
    remote_out: list[dict[str, Any]] = []
    echo_muted_sec = 0.0

    mic_slice = np.zeros(0, dtype=np.float32)
    remote_slice = np.zeros(0, dtype=np.float32)
    mic_end = mic_cursor
    remote_end = remote_cursor

    if use_mic and avail_mic > mic_cursor + (0.25 if is_final else 8.0):
        raw_mic = await asyncio.to_thread(_read_pcm16_slice, mic_path, mic_cursor, avail_mic)
        if is_final:
            cut_rel = raw_mic.size / float(SAMPLE_RATE) if raw_mic.size > 0 else None
        else:
            cut_rel = await asyncio.to_thread(find_safe_cut_point, raw_mic, SAMPLE_RATE, 10.0, 26.0)
        if cut_rel is not None and cut_rel > 0.15:
            cut_samples = min(raw_mic.size, int(round(cut_rel * SAMPLE_RATE)))
            mic_slice = raw_mic[:cut_samples]
            mic_end = round(mic_cursor + cut_samples / float(SAMPLE_RATE), 2)
            next_mic_cursor = mic_end

    if use_remote and avail_remote > remote_cursor + (0.25 if is_final else 8.0):
        raw_rem = await asyncio.to_thread(_read_pcm16_slice, remote_path, remote_cursor, avail_remote)
        if is_final:
            cut_rel = raw_rem.size / float(SAMPLE_RATE) if raw_rem.size > 0 else None
        else:
            cut_rel = await asyncio.to_thread(find_safe_cut_point, raw_rem, SAMPLE_RATE, 10.0, 26.0)
        if cut_rel is not None and cut_rel > 0.15:
            cut_samples = min(raw_rem.size, int(round(cut_rel * SAMPLE_RATE)))
            remote_slice = raw_rem[:cut_samples]
            remote_end = round(remote_cursor + cut_samples / float(SAMPLE_RATE), 2)
            next_remote_cursor = remote_end

    with tempfile.TemporaryDirectory(prefix="ms_live_batch_", dir=_ensure_tmp_root()) as tmpdir:
        tmp = Path(tmpdir)
        aligned_rem_for_mic = np.zeros(0, dtype=np.float32)
        if mic_slice.size > int(SAMPLE_RATE * 0.2):
            mic_for_asr = mic_slice
            if use_remote:
                # Include up to 0.35s lookback before mic_cursor so speaker lag at slice boundary is covered
                pad_before = min(0.35, mic_cursor)
                padded_rem = await asyncio.to_thread(
                    _read_pcm16_slice, remote_path, mic_cursor - pad_before, mic_end
                )
                pad_samples = int(round(pad_before * SAMPLE_RATE))
                if pad_samples > 0 and padded_rem.size > pad_samples:
                    padded_mic = np.concatenate(
                        [
                            await asyncio.to_thread(_read_pcm16_slice, mic_path, mic_cursor - pad_before, mic_cursor),
                            mic_slice,
                        ]
                    )
                    cleaned_padded, muted = await asyncio.to_thread(
                        suppress_acoustic_echo_bleed, padded_mic, padded_rem, SAMPLE_RATE
                    )
                    mic_for_asr = cleaned_padded[max(0, cleaned_padded.size - mic_slice.size) :]
                    aligned_rem_for_mic = padded_rem[pad_samples : pad_samples + mic_slice.size]
                    echo_muted_sec += muted
                elif padded_rem.size >= int(SAMPLE_RATE * 0.2):
                    aligned_rem_for_mic = padded_rem[: mic_slice.size]
                    mic_for_asr, muted = await asyncio.to_thread(
                        suppress_acoustic_echo_bleed, mic_slice, aligned_rem_for_mic, SAMPLE_RATE
                    )
                    echo_muted_sec += muted
            if detect_speech_activity(mic_for_asr, sr=SAMPLE_RATE):
                mic_wav = write_wav_float32(tmp / "mic_slice.wav", mic_for_asr, sr=SAMPLE_RATE)
                if use_remote_asr and parsed_asr:
                    raw_m_segs = await transcribe_track_remote(
                        mic_wav,
                        api_base=str(parsed_asr.get("apiBase") or ""),
                        api_key=str(parsed_asr.get("apiKey") or ""),
                        model=str(parsed_asr.get("model") or "whisper-1"),
                        language=language,
                        initial_context=mic_context,
                    )
                else:
                    raw_m_segs = await asyncio.to_thread(transcribe_track_local, mic_wav, language=language)
                label_me = my_name.strip() or "我"
                for s in raw_m_segs:
                    mic_out.append(
                        {
                            "id": f"live-{uuid.uuid4().hex[:6]}",
                            "start": round(mic_cursor + float(s["start"]), 2),
                            "end": round(mic_cursor + float(s["end"]), 2),
                            "speaker": label_me,
                            "source": "mic",
                            "text": str(s["text"]).strip(),
                        }
                    )

        if remote_slice.size > int(SAMPLE_RATE * 0.2):
            if detect_speech_activity(remote_slice, sr=SAMPLE_RATE):
                rem_wav = write_wav_float32(tmp / "rem_slice.wav", remote_slice, sr=SAMPLE_RATE)
                if use_remote_asr and parsed_asr:
                    raw_r_segs = await transcribe_track_remote(
                        rem_wav,
                        api_base=str(parsed_asr.get("apiBase") or ""),
                        api_key=str(parsed_asr.get("apiKey") or ""),
                        model=str(parsed_asr.get("model") or "whisper-1"),
                        language=language,
                        initial_context=remote_context,
                    )
                else:
                    raw_r_segs = await asyncio.to_thread(transcribe_track_local, rem_wav, language=language)
                for s in raw_r_segs:
                    rel_s = float(s["start"])
                    rel_e = float(s["end"])
                    spk = await asyncio.to_thread(
                        _match_live_voiceprint, remote_slice, rel_s, rel_e, SAMPLE_RATE
                    )
                    remote_out.append(
                        {
                            "id": f"live-{uuid.uuid4().hex[:6]}",
                            "start": round(remote_cursor + rel_s, 2),
                            "end": round(remote_cursor + rel_e, 2),
                            "speaker": spk,
                            "source": "remote",
                            "text": str(s["text"]).strip(),
                        }
                    )

        # Also filter any residual echo segments during live streaming before returning to UI
        if mic_out and remote_out and aligned_rem_for_mic.size >= int(SAMPLE_RATE * 0.2):
            rel_mic = [
                {**s, "start": max(0.0, float(s["start"]) - mic_cursor), "end": max(0.0, float(s["end"]) - mic_cursor)}
                for s in mic_out
            ]
            rel_rem = [
                {**s, "start": max(0.0, float(s["start"]) - mic_cursor), "end": max(0.0, float(s["end"]) - mic_cursor)}
                for s in remote_out
            ]
            filtered_rel, _ = await asyncio.to_thread(
                filter_echo_segments, rel_mic, rel_rem, mic_slice, aligned_rem_for_mic, SAMPLE_RATE
            )
            kept_ids = {s["id"] for s in filtered_rel}
            mic_out = [s for s in mic_out if s["id"] in kept_ids]

    return {
        "micCursorSec": next_mic_cursor,
        "remoteCursorSec": next_remote_cursor,
        "micSegments": mic_out,
        "remoteSegments": remote_out,
        "acousticEchoMutedSec": round(echo_muted_sec, 1),
        "availableSec": round(max(avail_mic, avail_remote), 1),
    }


@app.post("/api/transcribe-live-native-batch")
async def transcribe_live_native_batch(payload: LiveNativeBatchRequest) -> dict[str, Any]:
    session_dir = _resolve_session_dir(payload.sessionId)
    return await _transcribe_live_slice_pair(
        session_dir=session_dir,
        mode=payload.mode,
        mic_cursor=max(0.0, float(payload.micCursorSec)),
        remote_cursor=max(0.0, float(payload.remoteCursorSec)),
        language=payload.language,
        my_name=payload.myName,
        is_final=payload.isFinal,
        parsed_asr=payload.asrConfig,
        mic_context=payload.micContext,
        remote_context=payload.remoteContext,
    )


def _count_voiceprint_auto_hits(embeddings_map: dict[str, Any], my_label: str) -> int:
    """Count distinct non-generic speaker names auto-matched against saved voiceprints."""
    if not embeddings_map:
        return 0
    known_names = {
        str(vp.get("name", "")).strip()
        for vp in voiceprint_store.list_voiceprints()
        if str(vp.get("name", "")).strip()
    }
    if not known_names:
        return 0
    hits = 0
    for spk in embeddings_map.keys():
        name = str(spk or "").strip()
        if not name or _is_generic_speaker_label(name, my_label):
            continue
        if name in known_names:
            hits += 1
    return hits


async def _execute_finalize_live_native_job(
    job_id: str,
    payload: FinalizeLiveNativeRequest,
) -> None:
    try:
        t_job_start = time.monotonic()
        session_dir = _resolve_session_dir(payload.sessionId)
        mic_path = session_dir / "mic.wav"
        remote_path = session_dir / "remote.wav"
        has_mic = payload.mode in ("dual", "mic_only") and mic_path.is_file() and mic_path.stat().st_size > 44
        has_remote = payload.mode in ("dual", "system_only") and remote_path.is_file() and remote_path.stat().st_size > 44
        if not has_mic and not has_remote:
            raise HTTPException(status_code=400, detail="会话目录中未找到有效的录音文件")

        dur_mic = _pcm16_duration_sec(mic_path) if has_mic else 0.0
        dur_rem = _pcm16_duration_sec(remote_path) if has_remote else 0.0
        total_dur = round(max(dur_mic, dur_rem), 1)
        rem_tail = max(
            max(0.0, dur_mic - payload.micCursorSec) if has_mic else 0.0,
            max(0.0, dur_rem - payload.remoteCursorSec) if has_remote else 0.0,
        )

        _update_job(
            job_id,
            stage="transcribing_remote",
            stageLabel=f"正在补转末尾 {rem_tail:.0f} 秒音频（复用已实时转写的逐字稿）",
            percent=14,
            segmentsFound=len(payload.micSegments) + len(payload.remoteSegments),
            detail=f"已复用 {len(payload.micSegments) + len(payload.remoteSegments)} 段实时文字，仅补转最后 {rem_tail:.1f}s 尾音...",
        )

        await _job_wait_or_cancel_async(job_id)
        mic_tail_ctx = " ".join(
            str(s.get("text", "")).strip() for s in payload.micSegments[-5:] if str(s.get("text", "")).strip()
        )[-200:]
        rem_tail_ctx = " ".join(
            str(s.get("text", "")).strip() for s in payload.remoteSegments[-5:] if str(s.get("text", "")).strip()
        )[-200:]
        tail_res = await _transcribe_live_slice_pair(
            session_dir=session_dir,
            mode=payload.mode,
            mic_cursor=max(0.0, float(payload.micCursorSec)),
            remote_cursor=max(0.0, float(payload.remoteCursorSec)),
            language=payload.language,
            my_name=payload.myName,
            is_final=True,
            parsed_asr=payload.asrConfig,
            mic_context=mic_tail_ctx,
            remote_context=rem_tail_ctx,
        )
        await _job_wait_or_cancel_async(job_id)

        my_label = payload.myName.strip() or "我"
        all_mic_segs = [
            {
                "start": float(s.get("start", 0.0)),
                "end": float(s.get("end", 0.0)),
                "text": str(s.get("text", "")).strip(),
                "speaker": my_label,
            }
            for s in [*payload.micSegments, *tail_res["micSegments"]]
            if str(s.get("text", "")).strip()
        ]
        all_remote_segs = [
            {
                "start": float(s.get("start", 0.0)),
                "end": float(s.get("end", 0.0)),
                "text": str(s.get("text", "")).strip(),
            }
            for s in [*payload.remoteSegments, *tail_res["remoteSegments"]]
            if str(s.get("text", "")).strip()
        ]

        acoustic_echo_sec = round(float(payload.acousticEchoMutedSec or 0.0) + float(tail_res["acousticEchoMutedSec"]), 1)

        _update_job(
            job_id,
            stage="diarizing",
            stageLabel="正在进行全局说话人声纹分离与身份识别",
            percent=45,
            segmentsFound=len(all_mic_segs) + len(all_remote_segs),
            detail="正在提取整场声纹特征、匹配团队声纹库并区分每位参会人...",
        )

        mic_samples: np.ndarray | None = None
        remote_samples: np.ndarray | None = None
        sr_mic = SAMPLE_RATE
        sr_remote = SAMPLE_RATE
        if has_mic:
            mic_samples, sr_mic = await asyncio.to_thread(load_wav_float32, mic_path)
        if has_remote:
            remote_samples, sr_remote = await asyncio.to_thread(load_wav_float32, remote_path)

        mic_embs: dict[str, list[float]] = {}
        remote_embs: dict[str, list[float]] = {}

        if payload.mode == "mic_only" and mic_samples is not None and all_mic_segs and (
            payload.expectedSpeakers is None or payload.expectedSpeakers > 1
        ):
            all_mic_segs, mic_embs = await asyncio.to_thread(
                assign_remote_speakers,
                mic_samples,
                all_mic_segs,
                sr=sr_mic,
                expected_speakers=payload.expectedSpeakers,
                label_prefix="参会人",
                voiceprint_store=voiceprint_store,
            )
        elif mic_samples is not None and all_mic_segs:
            mean_mic = await asyncio.to_thread(extract_speaker_mean_embedding, mic_samples, all_mic_segs, sr_mic)
            if mean_mic:
                mic_embs[my_label] = mean_mic

        if has_remote and remote_samples is not None and all_remote_segs:
            all_remote_segs, remote_embs = await asyncio.to_thread(
                assign_remote_speakers,
                remote_samples,
                all_remote_segs,
                sr=sr_remote,
                expected_speakers=payload.expectedSpeakers,
                label_prefix="参会人",
                voiceprint_store=voiceprint_store,
            )

        echo_dropped = 0
        if all_mic_segs and all_remote_segs and mic_samples is not None and remote_samples is not None:
            _update_job(
                job_id,
                stage="diarizing",
                stageLabel="正在执行全局回声去重与时间轴合并",
                percent=65,
                detail="正在比对双轨声学能量并合并连续同人发言...",
            )
            all_mic_segs, echo_dropped = await asyncio.to_thread(
                filter_echo_segments,
                all_mic_segs,
                all_remote_segs,
                mic_samples,
                remote_samples,
                sr=SAMPLE_RATE,
            )

        merged_segments = _merge_and_normalize_segments(all_mic_segs, all_remote_segs)
        speaker_stats = compute_speaker_stats(merged_segments, total_duration=total_dur or None)

        _update_job(
            job_id,
            stage="analyzing",
            stageLabel="正在生成会议智能摘要、决议与待办",
            percent=78,
            segmentsFound=len(merged_segments),
            latestText=merged_segments[-1]["text"] if merged_segments else "",
            detail=f"已完成 {len(speaker_stats)} 位参会人身份识别，正在调用大模型提炼纪要...",
        )

        await _job_wait_or_cancel_async(job_id)
        transcribe_elapsed_sec = round(max(0.01, time.monotonic() - t_job_start), 2)
        t_sum_start = time.monotonic()
        analysis = await analyze_meeting(
            title=payload.title,
            segments=merged_segments,
            duration=total_dur,
            llm_config=payload.llmConfig,
        )
        summary_elapsed_sec = round(max(0.01, time.monotonic() - t_sum_start), 2)

        speaker_embeddings = {**mic_embs, **remote_embs}
        vp_embs_for_hits = {**(mic_embs if payload.mode == "mic_only" else {}), **remote_embs}
        vp_auto_hits = _count_voiceprint_auto_hits(vp_embs_for_hits, my_label)
        diarizer_model_tag = get_diarizer_backend_info().get("diarizerModel", "campplus-192")
        rtf = round(transcribe_elapsed_sec / total_dur, 3) if total_dur > 0.5 else 0.0
        final_result = {
            "id": f"mtg-{payload.sessionId}",
            "title": payload.title,
            "mode": payload.mode,
            "language": payload.language,
            "durationSec": total_dur,
            "echoFilteredCount": echo_dropped,
            "acousticEchoMutedSec": acoustic_echo_sec,
            "segments": merged_segments,
            "speakerStats": speaker_stats,
            "speakerEmbeddings": speaker_embeddings,
            "analysis": analysis,
            "diarizerModel": diarizer_model_tag,
            "nativeSessionId": payload.sessionId,
            "audioUrl": f"/api/native-recordings/{payload.sessionId}/audio",
            "fastFinalized": True,
            "telemetryMeta": {
                "engine": "cloud" if _should_use_remote_asr(payload.asrConfig) else get_runtime_engine_tag(),
                "diarizerModel": diarizer_model_tag,
                "audioSec": total_dur,
                "transcribeElapsedSec": transcribe_elapsed_sec,
                "summaryElapsedSec": summary_elapsed_sec,
                "rtf": rtf,
                "vpAutoHitCount": vp_auto_hits,
            },
        }
        await asyncio.to_thread(_save_native_session_result, payload.sessionId, final_result)
        _update_job(
            job_id,
            status="done",
            stage="done",
            stageLabel="极速纪要生成完成",
            percent=100,
            segmentsFound=len(merged_segments),
            detail=f"共识别 {len(merged_segments)} 段发言、{len(speaker_stats)} 位说话人（跳过整场重转）",
            result=final_result,
        )
    except TranscriptionCancelledError as exc:
        _update_job(
            job_id,
            status="cancelled",
            stage="cancelled",
            stageLabel="已取消转写",
            detail=str(exc),
            error=str(exc),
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


@app.post("/api/meetings/finalize-live-native/start")
async def start_finalize_live_native_meeting(payload: FinalizeLiveNativeRequest) -> dict[str, Any]:
    _resolve_session_dir(payload.sessionId)
    job_id = _create_job(payload.title)
    asyncio.create_task(_execute_finalize_live_native_job(job_id, payload))
    return {"jobId": job_id}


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
    if payload.source == "mic":
        remote_path = session_dir / "remote.wav"
        if remote_path.is_file():
            aligned_rem = await asyncio.to_thread(_read_pcm16_slice, remote_path, start_sec, end_sec)
            if aligned_rem.size >= int(SAMPLE_RATE * 0.2):
                samples, _ = await asyncio.to_thread(
                    suppress_acoustic_echo_bleed, samples, aligned_rem, SAMPLE_RATE
                )
    if not detect_speech_activity(samples, sr=SAMPLE_RATE):
        return {"segments": []}

    with tempfile.TemporaryDirectory(prefix="ms_live_native_", dir=_ensure_tmp_root()) as tmpdir:
        tmp_wav = write_wav_float32(Path(tmpdir) / "slice.wav", samples, sr=SAMPLE_RATE)
        if _should_use_remote_asr(payload.asrConfig) and payload.asrConfig:
            segs = await transcribe_track_remote(
                tmp_wav,
                api_base=str(payload.asrConfig.get("apiBase") or ""),
                api_key=str(payload.asrConfig.get("apiKey") or ""),
                model=str(payload.asrConfig.get("model") or "whisper-1"),
                language=payload.language,
            )
        else:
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
    t_pipe_start = time.monotonic()
    use_remote_asr = _should_use_remote_asr(parsed_asr)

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
            detail=(
                "正在通过云端模型转写（自动跳过静音段以节省额度）..."
                if use_remote_asr
                else "正在执行语音活动检测（自动跳过静音段）并转写..."
            ),
        )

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

        await _job_wait_or_cancel_async(job_id)
        if use_remote_asr and parsed_asr:
            segs = await transcribe_track_remote(
                wav_file,
                api_base=str(parsed_asr.get("apiBase") or ""),
                api_key=str(parsed_asr.get("apiKey") or ""),
                model=str(parsed_asr.get("model") or "whisper-1"),
                language=language,
                progress_cb=_on_progress,
                control_cb=(lambda: _job_wait_or_cancel_sync(job_id)) if job_id else None,
            )
            await _job_wait_or_cancel_async(job_id)
            _update_job(
                job_id,
                percent=pct_end,
                segmentsFound=base_segments_count + len(segs),
                latestText=segs[-1]["text"] if segs else "",
                detail=f"{stage_label}完成（共识别 {len(segs)} 段）",
            )
            return segs

        segs = await asyncio.to_thread(
            transcribe_track_local,
            wav_file,
            language=language,
            progress_cb=_on_progress,
            control_cb=(lambda: _job_wait_or_cancel_sync(job_id)) if job_id else None,
        )
        await _job_wait_or_cancel_async(job_id)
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
    sr_mic = SAMPLE_RATE
    sr_remote = SAMPLE_RATE
    mic_embs: dict[str, list[float]] = {}
    remote_embs: dict[str, list[float]] = {}
    acoustic_echo_sec = 0.0

    mic_pct_end = 45 if (has_mic and has_remote) else 82
    remote_pct_start = 45 if (has_mic and has_remote) else 8

    if has_mic and mic_wav is not None:
        mic_samples, sr_mic = await asyncio.to_thread(load_wav_float32, mic_wav)
        dur_mic = mic_samples.size / float(sr_mic)
    if has_remote and remote_wav is not None:
        remote_samples, sr_remote = await asyncio.to_thread(load_wav_float32, remote_wav)
        dur_remote = remote_samples.size / float(sr_remote)

    with tempfile.TemporaryDirectory(prefix="ms_aec_", dir=_ensure_tmp_root()) as aec_tmp:
        mic_asr_wav = mic_wav
        if (
            mic_samples is not None
            and remote_samples is not None
            and mic_samples.size > 0
            and remote_samples.size > 0
            and sr_mic == sr_remote
        ):
            _update_job(
                job_id,
                stage="preparing",
                stageLabel="正在检测并消除外放回声串音",
                percent=7,
                detail="正在比对双轨声学相关性，自动分离扬声器外放回声...",
            )
            cleaned_mic, acoustic_echo_sec = await asyncio.to_thread(
                suppress_acoustic_echo_bleed, mic_samples, remote_samples, sr_mic
            )
            if acoustic_echo_sec >= 0.2:
                mic_asr_wav = await asyncio.to_thread(
                    write_wav_float32, Path(aec_tmp) / "mic_clean.wav", cleaned_mic, sr_mic
                )

        if has_mic and mic_asr_wav is not None and mic_samples is not None:
            mic_label = (
                f"正在转写「我的声音」（已前置消除 {acoustic_echo_sec:.0f}s 外放回声）"
                if acoustic_echo_sec >= 1.0
                else "正在转写「我的声音」（麦克风）"
            )
            raw_mic_segs = (
                await _run_asr(
                    mic_asr_wav,
                    stage="transcribing_mic",
                    stage_label=mic_label,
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
                    sr=sr_mic,
                    expected_speakers=expected_speakers,
                    label_prefix="参会人",
                    voiceprint_store=voiceprint_store,
                )
            else:
                my_lbl = my_name.strip() or "我"
                mic_segments = [{**s, "speaker": my_lbl} for s in raw_mic_segs]
                mean_mic = await asyncio.to_thread(extract_speaker_mean_embedding, mic_samples, mic_segments, sr_mic)
                if mean_mic:
                    mic_embs[my_lbl] = mean_mic

        if has_remote and remote_wav is not None and remote_samples is not None:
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
                sr=sr_remote,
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
    transcribe_elapsed_sec = round(max(0.01, time.monotonic() - t_pipe_start), 2)
    t_sum_start = time.monotonic()
    analysis = await analyze_meeting(
        title=title,
        segments=merged_segments,
        duration=total_duration,
        llm_config=parsed_llm,
    )
    summary_elapsed_sec = round(max(0.01, time.monotonic() - t_sum_start), 2)

    combined_embeddings = {**mic_embs, **remote_embs}
    vp_embs_for_hits = {**(mic_embs if mode == "mic_only" else {}), **remote_embs}
    vp_auto_hits = _count_voiceprint_auto_hits(vp_embs_for_hits, my_name.strip() or "我")
    diarizer_model_tag = get_diarizer_backend_info().get("diarizerModel", "campplus-192")
    engine_tag = "cloud" if use_remote_asr else get_runtime_engine_tag()
    rtf = round(transcribe_elapsed_sec / total_duration, 3) if total_duration > 0.5 else 0.0

    return {
        "title": title,
        "durationSec": total_duration,
        "echoFilteredCount": echo_dropped,
        "acousticEchoMutedSec": acoustic_echo_sec,
        "segments": merged_segments,
        "speakerStats": speaker_stats,
        "speakerEmbeddings": combined_embeddings,
        "diarizerModel": diarizer_model_tag,
        "analysis": analysis,
        "telemetryMeta": {
            "engine": engine_tag,
            "diarizerModel": diarizer_model_tag,
            "audioSec": total_duration,
            "transcribeElapsedSec": transcribe_elapsed_sec,
            "summaryElapsedSec": summary_elapsed_sec,
            "rtf": rtf,
            "vpAutoHitCount": vp_auto_hits,
        },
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


@app.post("/api/jobs/{job_id}/pause")
async def pause_job(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="未找到对应处理任务")
        if job["status"] == "running":
            job["_resumeEvent"].clear()
            job["status"] = "paused"
            job["stageLabel"] = "⏸ 转写已暂停（点击「继续」立即恢复）"
    return _get_job_snapshot(job_id) or {}


@app.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="未找到对应处理任务")
        if job["status"] == "paused":
            job["status"] = "running"
            job["stageLabel"] = "▶ 正在恢复转写处理..."
            job["_resumeEvent"].set()
    return _get_job_snapshot(job_id) or {}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="未找到对应处理任务")
        if job["status"] in ("running", "paused"):
            job["_cancelEvent"].set()
            job["_resumeEvent"].set()
            job["status"] = "cancelled"
            job["stage"] = "cancelled"
            job["stageLabel"] = "已取消转写"
            job["detail"] = "用户已取消当前转写任务（原始录音完好保留）"
    return _get_job_snapshot(job_id) or {}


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
            "id": f"mtg-{payload.sessionId}",
            "mode": payload.mode,
            "language": payload.language,
            "nativeSessionId": payload.sessionId,
            "audioUrl": f"/api/native-recordings/{payload.sessionId}/audio",
        }
        await asyncio.to_thread(_save_native_session_result, payload.sessionId, final_result)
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
    except TranscriptionCancelledError as exc:
        _update_job(
            job_id,
            status="cancelled",
            stage="cancelled",
            stageLabel="已取消转写",
            detail=str(exc),
            error=str(exc),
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
    except TranscriptionCancelledError as exc:
        _update_job(
            job_id,
            status="cancelled",
            stage="cancelled",
            stageLabel="已取消转写",
            detail=str(exc),
            error=str(exc),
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

    final_payload = {
        **result,
        "id": f"mtg-{payload.sessionId}",
        "mode": payload.mode,
        "language": payload.language,
        "nativeSessionId": payload.sessionId,
        "audioUrl": f"/api/native-recordings/{payload.sessionId}/audio",
    }
    await asyncio.to_thread(_save_native_session_result, payload.sessionId, final_payload)
    return final_payload


@app.get("/api/native-recordings")
async def list_native_recordings() -> dict[str, Any]:
    if not RECORDINGS_DIR.is_dir():
        return {"items": []}
    items: list[dict[str, Any]] = []
    entries = [p for p in RECORDINGS_DIR.iterdir() if p.is_dir() and _SESSION_ID_RE.fullmatch(p.name)]
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for d in entries[:40]:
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

        has_result = False
        segments_count = 0
        speakers_count = 0
        summary_preview = ""
        result_file = d / "result.json"
        if result_file.is_file():
            try:
                saved = json.loads(result_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and isinstance(saved.get("segments"), list):
                    has_result = True
                    if saved.get("title"):
                        suggested_title = str(saved["title"])
                    segments_count = len(saved.get("segments") or [])
                    speakers_count = len(saved.get("speakerStats") or [])
                    summary_raw = str((saved.get("analysis") or {}).get("summary") or "").strip()
                    summary_preview = summary_raw[:75] + ("…" if len(summary_raw) > 75 else "")
            except (OSError, json.JSONDecodeError):
                pass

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
                "hasResult": has_result,
                "segmentsCount": segments_count,
                "speakersCount": speakers_count,
                "summaryPreview": summary_preview,
            }
        )
    return {"items": items}


@app.get("/api/native-recordings/{session_id}/result")
async def get_native_recording_result(session_id: str) -> dict[str, Any]:
    session_dir = _resolve_session_dir(session_id)
    result_file = session_dir / "result.json"
    if not result_file.is_file():
        raise HTTPException(status_code=404, detail="该录音尚未生成纪要详情")
    try:
        upgraded = await asyncio.to_thread(_upgrade_single_session_result_sync, session_dir)
        if upgraded is not None:
            return upgraded
        return json.loads(result_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"读取历史纪要失败: {exc}")


@app.put("/api/native-recordings/{session_id}/result")
async def put_native_recording_result(session_id: str, request: Request) -> dict[str, Any]:
    _resolve_session_dir(session_id)
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="无效的会议记录格式")
    await asyncio.to_thread(_save_native_session_result, session_id, payload)
    return {"saved": True, "sessionId": session_id}


@app.delete("/api/native-recordings/{session_id}/result")
async def delete_native_recording_result(session_id: str) -> dict[str, Any]:
    session_dir = _resolve_session_dir(session_id)
    result_file = session_dir / "result.json"
    if result_file.is_file():
        result_file.unlink(missing_ok=True)
    return {"deleted": True, "sessionId": session_id}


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


@app.post("/api/meetings/rediarize-native")
async def rediarize_native_meeting(payload: RediarizeNativeRequest) -> dict[str, Any]:
    """Re-run neural speaker diarization & voiceprint matching (~1s) without re-transcribing audio."""
    session_dir = _resolve_session_dir(payload.sessionId)
    mic_path = session_dir / "mic.wav"
    remote_path = session_dir / "remote.wav"

    raw_segments = [dict(s) for s in payload.segments if str(s.get("text", "")).strip()]
    if not raw_segments:
        result_file = session_dir / "result.json"
        if result_file.is_file():
            try:
                saved = json.loads(result_file.read_text(encoding="utf-8"))
                raw_segments = [dict(s) for s in (saved.get("segments") or []) if str(s.get("text", "")).strip()]
            except (OSError, json.JSONDecodeError):
                pass
    if not raw_segments:
        raise HTTPException(status_code=400, detail="没有可重新分人的逐字稿片段")

    my_label = payload.myName.strip() or "我"
    mic_indices = [i for i, s in enumerate(raw_segments) if s.get("source") == "mic"]
    rem_indices = [i for i, s in enumerate(raw_segments) if s.get("source") != "mic"]

    mic_embs: dict[str, list[float]] = {}
    remote_embs: dict[str, list[float]] = {}
    updated_segments = [dict(s) for s in raw_segments]

    if payload.mode == "mic_only" and mic_indices and mic_path.is_file() and mic_path.stat().st_size > 44:
        mic_samples, sr_mic = await asyncio.to_thread(load_wav_float32, mic_path)
        mic_subset = [updated_segments[i] for i in mic_indices]
        labeled_mic, mic_embs = await asyncio.to_thread(
            assign_remote_speakers,
            mic_samples,
            mic_subset,
            sr=sr_mic,
            expected_speakers=payload.expectedSpeakers,
            label_prefix="参会人",
            voiceprint_store=voiceprint_store,
        )
        for pos, orig_idx in enumerate(mic_indices):
            updated_segments[orig_idx] = labeled_mic[pos]
    else:
        for orig_idx in mic_indices:
            updated_segments[orig_idx]["speaker"] = my_label
        if mic_indices and mic_path.is_file() and mic_path.stat().st_size > 44:
            mic_samples, sr_mic = await asyncio.to_thread(load_wav_float32, mic_path)
            mic_subset = [updated_segments[i] for i in mic_indices]
            mean_mic = await asyncio.to_thread(extract_speaker_mean_embedding, mic_samples, mic_subset, sr_mic)
            if mean_mic:
                mic_embs[my_label] = mean_mic

    if rem_indices and remote_path.is_file() and remote_path.stat().st_size > 44:
        rem_samples, sr_rem = await asyncio.to_thread(load_wav_float32, remote_path)
        rem_subset = [updated_segments[i] for i in rem_indices]
        labeled_rem, remote_embs = await asyncio.to_thread(
            assign_remote_speakers,
            rem_samples,
            rem_subset,
            sr=sr_rem,
            expected_speakers=payload.expectedSpeakers,
            label_prefix="参会人",
            voiceprint_store=voiceprint_store,
        )
        for pos, orig_idx in enumerate(rem_indices):
            updated_segments[orig_idx] = labeled_rem[pos]
    elif rem_indices and not remote_path.is_file():
        raise HTTPException(status_code=404, detail="未找到远端原始音轨文件 (remote.wav)")

    total_dur = max(
        _pcm16_duration_sec(mic_path) if mic_path.is_file() else 0.0,
        _pcm16_duration_sec(remote_path) if remote_path.is_file() else 0.0,
        max((float(s.get("end", 0.0)) for s in updated_segments), default=0.0),
    )
    stats = compute_speaker_stats(updated_segments, total_duration=total_dur)
    combined_embeddings = {**mic_embs, **remote_embs}

    # Update persisted disk result.json if present so history stays in sync
    result_file = session_dir / "result.json"
    if result_file.is_file():
        try:
            saved = json.loads(result_file.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                saved["segments"] = updated_segments
                saved["speakerStats"] = stats
                saved["speakerEmbeddings"] = combined_embeddings
                saved["diarizerModel"] = get_diarizer_backend_info().get("diarizerModel", "campplus-192")
                await asyncio.to_thread(_save_native_session_result, payload.sessionId, saved)
        except (OSError, json.JSONDecodeError):
            pass

    return {
        "segments": updated_segments,
        "speakerStats": stats,
        "speakerEmbeddings": combined_embeddings,
        **get_diarizer_backend_info(),
    }


class ExtractSpeakerEmbeddingRequest(BaseModel):
    speaker: str
    segments: list[dict[str, Any]] = Field(default_factory=list)


@app.post("/api/native-recordings/{session_id}/extract-speaker-embedding")
async def extract_native_speaker_embedding(
    session_id: str,
    payload: ExtractSpeakerEmbeddingRequest,
) -> dict[str, Any]:
    session_dir = _resolve_session_dir(session_id)
    target_speaker = payload.speaker.strip()
    if not target_speaker:
        raise HTTPException(status_code=400, detail="发言人名称不能为空")

    segs = [dict(s) for s in (payload.segments or [])]
    if not segs:
        result_file = session_dir / "result.json"
        if result_file.is_file():
            try:
                saved = json.loads(result_file.read_text(encoding="utf-8"))
                segs = [s for s in (saved.get("segments") or []) if str(s.get("speaker", "")).strip() == target_speaker]
            except (OSError, json.JSONDecodeError):
                segs = []

    mic_segs = [s for s in segs if s.get("source") == "mic"]
    rem_segs = [s for s in segs if s.get("source") != "mic"]
    mic_path = session_dir / "mic.wav"
    remote_path = session_dir / "remote.wav"

    emb: list[float] | None = None
    if len(rem_segs) >= len(mic_segs) and rem_segs and remote_path.is_file() and remote_path.stat().st_size > 44:
        samples, sr = await asyncio.to_thread(load_wav_float32, remote_path)
        emb = await asyncio.to_thread(extract_speaker_mean_embedding, samples, rem_segs, sr)
    if emb is None and mic_segs and mic_path.is_file() and mic_path.stat().st_size > 44:
        samples, sr = await asyncio.to_thread(load_wav_float32, mic_path)
        emb = await asyncio.to_thread(extract_speaker_mean_embedding, samples, mic_segs, sr)
    if emb is None and rem_segs and remote_path.is_file() and remote_path.stat().st_size > 44:
        samples, sr = await asyncio.to_thread(load_wav_float32, remote_path)
        emb = await asyncio.to_thread(extract_speaker_mean_embedding, samples, rem_segs, sr)

    if emb:
        result_file = session_dir / "result.json"
        if result_file.is_file():
            try:
                saved = json.loads(result_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    embs_map = dict(saved.get("speakerEmbeddings") or {})
                    embs_map[target_speaker] = emb
                    saved["speakerEmbeddings"] = embs_map
                    await asyncio.to_thread(_save_native_session_result, session_id, saved)
            except (OSError, json.JSONDecodeError):
                pass

    return {
        "speaker": target_speaker,
        "embedding": emb,
        **get_diarizer_backend_info(),
    }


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


@app.post("/api/custom-summary")
async def custom_summary(payload: CustomSummaryRequest) -> dict[str, Any]:
    """Generate a profession-template summary (e.g. 教师「家长课后反馈」) without touching the standard minutes."""
    problem = validate_custom_summary_input(payload.templatePrompt, payload.segments, payload.templateName)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    try:
        result = await generate_custom_summary(
            title=payload.title,
            segments=payload.segments,
            duration=payload.duration,
            template_prompt=payload.templatePrompt.strip(),
            template_name=payload.templateName.strip(),
            recorded_at=payload.recordedAt.strip(),
            llm_config=payload.llmConfig,
        )
    except CustomSummaryError as exc:
        raise HTTPException(status_code=503, detail=f"暂时无法生成专属总结：{exc}")
    return {**result, "templateName": payload.templateName.strip()}


@app.exception_handler(Exception)
async def global_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=500, content={"detail": f"服务内部错误: {exc}"})


DIST_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/app", StaticFiles(directory=str(DIST_DIR), html=True), name="studio_app")
