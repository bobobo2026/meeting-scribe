"""Whisper transcription via local cached MLX model or optional remote cloud ASR (OpenAI Whisper / Google AI Studio Gemini)."""

from __future__ import annotations

import asyncio
import base64
import gc
import io
import json
import math
import os
import platform
import re
import sys
import threading
import wave
from pathlib import Path
from typing import Any, Callable

import httpx
import numpy as np

from .audio_utils import (
    detect_speech_activity,
    extract_speech_regions,
    load_wav_float32,
    normalize_low_gain_speech,
    segment_rms,
)

MLX_DEFAULT_MODEL_REPO = "mlx-community/whisper-large-v3-turbo"
FASTER_CPU_MODEL_REPO = "Systran/faster-whisper-small"
FASTER_CUDA_MODEL_REPO = "deepdml/faster-whisper-large-v3-turbo-ct2"


def _has_cuda_gpu() -> bool:
    try:
        import ctranslate2  # type: ignore[import-not-found]

        return int(ctranslate2.get_cuda_device_count()) > 0
    except Exception:
        return False


def get_local_whisper_engine() -> str:
    forced = os.environ.get("MEETING_SCRIBE_WHISPER_ENGINE", "").strip().lower()
    if forced in ("mlx-whisper", "faster-whisper"):
        return forced
    if sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64"):
        return "mlx-whisper"
    return "faster-whisper"


def get_runtime_engine_tag() -> str:
    """Return granular engine tag for anonymous product telemetry."""
    eng = get_local_whisper_engine()
    if eng == "mlx-whisper":
        return "mlx-whisper"
    return "faster-whisper-cuda" if _has_cuda_gpu() else "faster-whisper-cpu"


def get_default_model_repo() -> str:
    override = os.environ.get("MEETING_SCRIBE_WHISPER_MODEL", "").strip()
    if override:
        return override
    if get_local_whisper_engine() == "mlx-whisper":
        return MLX_DEFAULT_MODEL_REPO
    return FASTER_CUDA_MODEL_REPO if _has_cuda_gpu() else FASTER_CPU_MODEL_REPO


def get_expected_model_size_mb(repo_id: str | None = None) -> float:
    repo = (repo_id or get_default_model_repo()).lower()
    if "small" in repo:
        return 490.0
    if "tiny" in repo:
        return 80.0
    if "base" in repo:
        return 150.0
    if "medium" in repo:
        return 1530.0
    return 1620.0


DEFAULT_MODEL_REPO = get_default_model_repo()
# Neutral natural Simplified Chinese prefix (avoid meta-instructions that leak into silence hallucinations)
DEFAULT_CHINESE_PROMPT = "你好，我们开始今天的会议讨论。"

HALLUCINATION_PHRASES = {
    "谢谢观看",
    "感谢收看",
    "感谢观看",
    "谢谢收看",
    "谢谢大家观看",
    "谢谢大家",
    "请订阅",
    "字幕由amaraorg提供",
    "谢谢",
    "你好我们开始今天的会议讨论",
    "thankyouforwatching",
    "thanksforwatching",
    "subtitlesby",
}

HALLUCINATION_PATTERNS = [
    re.compile(r"明镜与点点|明镜火拍|明镜电视", re.IGNORECASE),
    re.compile(r"请不吝点赞|打赏支持|一键三连|开启小铃铛", re.IGNORECASE),
    re.compile(r"点赞.{0,4}订阅|订阅.{0,4}转发|转发.{0,4}打赏", re.IGNORECASE),
    re.compile(r"优优独播|中文字幕|字幕志愿者|字幕制作|字幕组|字幕由.{0,12}提供", re.IGNORECASE),
    re.compile(r"amara\.org|mbc뉴스|请使用简体中文|普通话多人会议逐字稿", re.IGNORECASE),
    re.compile(r"感谢您的观看|感谢收看本|谢谢大家的观看|欢迎订阅|支持本频道", re.IGNORECASE),
]

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_transcribe_lock = threading.Lock()
_idle_unload_timer: threading.Timer | None = None
_idle_timer_lock = threading.Lock()
IDLE_UNLOAD_SECONDS = 120.0

_faster_whisper_model: Any = None
_faster_whisper_model_path: str | None = None


class TranscriptionCancelledError(Exception):
    """Raised when a user explicitly cancels an in-flight transcription job."""


def is_whisper_model_loaded() -> bool:
    if _faster_whisper_model is not None:
        return True
    mod = sys.modules.get("mlx_whisper.transcribe")
    if mod is None or not hasattr(mod, "ModelHolder"):
        return False
    return getattr(mod.ModelHolder, "model", None) is not None


def release_whisper_memory(unload_model: bool = False) -> bool:
    """Release MLX/CTranslate2 cache buffers, and optionally unload cached Whisper weights to free RAM."""
    global _faster_whisper_model, _faster_whisper_model_path
    unloaded = False
    if unload_model:
        with _transcribe_lock:
            if _faster_whisper_model is not None:
                _faster_whisper_model = None
                _faster_whisper_model_path = None
                unloaded = True
            mod = sys.modules.get("mlx_whisper.transcribe")
            if mod is not None and hasattr(mod, "ModelHolder"):
                if getattr(mod.ModelHolder, "model", None) is not None:
                    mod.ModelHolder.model = None
                    mod.ModelHolder.model_path = None
                    unloaded = True
    gc.collect()
    mx_mod = sys.modules.get("mlx.core")
    if mx_mod is not None:
        clear_fn = getattr(mx_mod, "clear_cache", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass
    return unloaded


def _cancel_idle_unload() -> None:
    global _idle_unload_timer
    with _idle_timer_lock:
        if _idle_unload_timer is not None:
            _idle_unload_timer.cancel()
            _idle_unload_timer = None


def _schedule_idle_unload(delay_sec: float = IDLE_UNLOAD_SECONDS) -> None:
    global _idle_unload_timer
    with _idle_timer_lock:
        if _idle_unload_timer is not None:
            _idle_unload_timer.cancel()
        timer = threading.Timer(delay_sec, lambda: release_whisper_memory(unload_model=True))
        timer.daemon = True
        timer.start()
        _idle_unload_timer = timer


def resolve_whisper_model_path(repo_id: str = DEFAULT_MODEL_REPO) -> str:
    """
    Resolve local HuggingFace snapshot directory first so runtime never stalls on network lookups.
    Falls back to repo_id if no complete local snapshot exists.
    """
    hub_dir = Path.home() / ".cache" / "huggingface" / "hub"
    repo_dir_name = "models--" + repo_id.replace("/", "--")
    snapshots_dir = hub_dir / repo_dir_name / "snapshots"
    if snapshots_dir.is_dir():
        candidates = sorted(
            [p for p in snapshots_dir.iterdir() if p.is_dir()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for snap in candidates:
            has_config = (snap / "config.json").exists()
            has_weights = (
                (snap / "weights.safetensors").exists()
                or (snap / "model.safetensors").exists()
                or (snap / "model.bin").exists()
            )
            if has_config and has_weights:
                return str(snap)
    return repo_id


def is_local_model_cached(repo_id: str = DEFAULT_MODEL_REPO) -> tuple[bool, str]:
    resolved = resolve_whisper_model_path(repo_id)
    return resolved != repo_id, resolved


def _ensure_hf_mirror_if_needed() -> None:
    """Auto-select hf-mirror.com when huggingface.co is unreachable (e.g. mainland China)."""
    if os.environ.get("HF_ENDPOINT"):
        return
    try:
        resp = httpx.head("https://huggingface.co", timeout=2.5, follow_redirects=True)
        if resp.status_code < 500:
            return
    except Exception:
        pass
    os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"


def get_cached_model_bytes(repo_id: str = DEFAULT_MODEL_REPO) -> int:
    """Estimate bytes downloaded so far in ~/.cache/huggingface/hub for this model repo."""
    hub_dir = Path.home() / ".cache" / "huggingface" / "hub"
    repo_dir = hub_dir / ("models--" + repo_id.replace("/", "--"))
    if not repo_dir.is_dir():
        return 0
    total = 0
    for sub in ("blobs", "snapshots"):
        p = repo_dir / sub
        if not p.is_dir():
            continue
        for f in p.rglob("*"):
            try:
                if f.is_file() and not f.is_symlink():
                    total += f.stat().st_size
            except OSError:
                continue
    return total


def download_whisper_model(repo_id: str = DEFAULT_MODEL_REPO) -> str:
    """Download Whisper MLX snapshot into HuggingFace cache with automatic China mirror fallback."""
    cached, resolved = is_local_model_cached(repo_id)
    if cached:
        return resolved
    _ensure_hf_mirror_if_needed()
    from huggingface_hub import snapshot_download

    return snapshot_download(repo_id=repo_id)


def _is_hallucination(text: str) -> bool:
    stripped = text.strip()
    cleaned = "".join(ch for ch in stripped.lower() if ch.isalnum())
    if not cleaned:
        return True
    if cleaned in HALLUCINATION_PHRASES:
        return True
    for pat in HALLUCINATION_PATTERNS:
        if pat.search(stripped):
            return True
    return False


def _is_implausible_segment(
    text: str,
    start: float,
    end: float,
    rms: float,
    no_speech_prob: float,
    avg_logprob: float,
    compression_ratio: float,
) -> bool:
    """Filter Whisper silence/noise hallucinations using energy, confidence, and speaking-rate checks."""
    if _is_hallucination(text):
        return True
    # Unconditional audio floor: literal silence / ultra-quiet hiss cannot contain audible speech
    if rms < 0.0035:
        return True
    if no_speech_prob > 0.65:
        return True
    if no_speech_prob > 0.35 and rms < 0.008:
        return True
    if avg_logprob < -1.05:
        return True
    if avg_logprob < -0.85 and rms < 0.012:
        return True
    if compression_ratio > 2.4:
        return True
    # Physically impossible speaking rate (e.g. 20 Chinese chars crammed into 0.5s tap)
    dur = max(0.15, end - start)
    cjk_count = len(_CJK_RE.findall(text))
    if cjk_count >= 10 and (cjk_count / dur) > 16.0:
        return True
    return False


def _split_segment_by_word_pauses(seg: dict[str, Any]) -> list[dict[str, Any]]:
    """Split a Whisper segment at clear inter-word pauses (>=0.55s or sentence end >=0.25s) so speaker turns separate cleanly."""
    words = seg.get("words")
    if not isinstance(words, list) or len(words) < 2:
        text = str(seg.get("text", "")).strip()
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", start))
        return [{"start": start, "end": max(end, start + 0.3), "text": text}] if text else []

    parts: list[dict[str, Any]] = []
    cur_tokens: list[str] = []
    cur_start: float | None = None
    prev_end: float | None = None
    prev_text = ""

    for w in words:
        w_text = str(w.get("word", ""))
        if not w_text:
            continue
        w_start = float(w.get("start", prev_end or 0.0))
        w_end = float(w.get("end", w_start + 0.1))

        if cur_start is None:
            cur_start = w_start
        elif prev_end is not None:
            gap = w_start - prev_end
            cur_dur = prev_end - cur_start
            ends_sentence = prev_text.rstrip().endswith(("。", "！", "？", ".", "!", "?"))
            if cur_dur >= 1.2 and (gap >= 0.55 or (ends_sentence and gap >= 0.25)):
                joined = "".join(cur_tokens).strip()
                if joined:
                    parts.append({"start": cur_start, "end": max(prev_end, cur_start + 0.3), "text": joined})
                cur_tokens = []
                cur_start = w_start

        cur_tokens.append(w_text)
        prev_end = w_end
        prev_text = w_text

    if cur_tokens and cur_start is not None and prev_end is not None:
        joined = "".join(cur_tokens).strip()
        if joined:
            parts.append({"start": cur_start, "end": max(prev_end, cur_start + 0.3), "text": joined})

    return parts


def _get_or_load_faster_whisper(model_path: str) -> Any:
    global _faster_whisper_model, _faster_whisper_model_path
    if _faster_whisper_model is not None and _faster_whisper_model_path == model_path:
        return _faster_whisper_model
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    use_cuda = _has_cuda_gpu()
    device = "cuda" if use_cuda else "cpu"
    compute_type = "float16" if use_cuda else "int8"
    cpu_threads = max(2, min(8, (os.cpu_count() or 4)))
    _faster_whisper_model = WhisperModel(
        model_path,
        device=device,
        compute_type=compute_type,
        cpu_threads=cpu_threads,
    )
    _faster_whisper_model_path = model_path
    return _faster_whisper_model


def _transcribe_chunk_faster_whisper(
    chunk_samples: Any,
    model_path: str,
    language: str,
    initial_prompt: str,
) -> list[dict[str, Any]]:
    model = _get_or_load_faster_whisper(model_path)
    fw_kwargs: dict[str, Any] = {
        "beam_size": 3,
        "temperature": [0.0, 0.2],
        "condition_on_previous_text": False,
        "no_speech_threshold": 0.6,
        "compression_ratio_threshold": 2.4,
        "log_prob_threshold": -0.95,
        "word_timestamps": True,
        "vad_filter": False,
    }
    if language and language != "auto":
        fw_kwargs["language"] = language
        if language == "zh" and initial_prompt:
            fw_kwargs["initial_prompt"] = initial_prompt
    elif initial_prompt:
        fw_kwargs["initial_prompt"] = initial_prompt

    seg_iter, _info = model.transcribe(chunk_samples, **fw_kwargs)
    raw_segments: list[dict[str, Any]] = []
    for seg in seg_iter:
        words_list = []
        if getattr(seg, "words", None):
            for w in seg.words:
                words_list.append(
                    {
                        "start": float(getattr(w, "start", seg.start)),
                        "end": float(getattr(w, "end", seg.end)),
                        "word": str(getattr(w, "word", "")),
                    }
                )
        raw_segments.append(
            {
                "start": float(seg.start),
                "end": float(seg.end),
                "text": str(seg.text or ""),
                "no_speech_prob": float(getattr(seg, "no_speech_prob", 0.0) or 0.0),
                "avg_logprob": float(getattr(seg, "avg_logprob", 0.0) or 0.0),
                "compression_ratio": float(getattr(seg, "compression_ratio", 1.0) or 1.0),
                "words": words_list,
            }
        )
    return raw_segments


def transcribe_track_local(
    wav_path: str | Path,
    language: str = "zh",
    initial_prompt: str = DEFAULT_CHINESE_PROMPT,
    model_repo: str | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    control_cb: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """
    Transcribe a 16kHz mono WAV track using cached local Whisper (mlx-whisper on macOS arm64,
    faster-whisper CTranslate2 on Windows/x64) with VAD region chunking.
    Only active speech regions are decoded, accelerating long recordings and emitting real-time progress.
    """
    samples, sr = load_wav_float32(wav_path)
    total_dur = samples.size / float(max(1, sr))
    samples, _applied_gain = normalize_low_gain_speech(samples, sr=sr)
    if total_dur <= 0.0 or not detect_speech_activity(samples, sr=sr):
        if progress_cb:
            progress_cb(
                {
                    "audioProcessedSec": total_dur,
                    "audioTotalSec": total_dur,
                    "chunkIndex": 0,
                    "chunkTotal": 0,
                    "skippedSilenceSec": round(total_dur, 1),
                    "segmentsFound": 0,
                    "latestText": "",
                }
            )
        return []

    regions = extract_speech_regions(samples, sr=sr)
    if not regions:
        if progress_cb:
            progress_cb(
                {
                    "audioProcessedSec": total_dur,
                    "audioTotalSec": total_dur,
                    "chunkIndex": 0,
                    "chunkTotal": 0,
                    "skippedSilenceSec": round(total_dur, 1),
                    "segmentsFound": 0,
                    "latestText": "",
                }
            )
        return []

    engine_name = get_local_whisper_engine()
    active_repo = model_repo or get_default_model_repo()
    model_path = resolve_whisper_model_path(active_repo)
    if model_path == active_repo:
        _ensure_hf_mirror_if_needed()
        size_hint = f"约 {round(get_expected_model_size_mb(active_repo) / 1024.0, 1)} GB" if get_expected_model_size_mb(active_repo) >= 900 else f"约 {int(get_expected_model_size_mb(active_repo))} MB"
        if progress_cb:
            progress_cb(
                {
                    "audioProcessedSec": 0.0,
                    "audioTotalSec": round(total_dur, 1),
                    "chunkIndex": 0,
                    "chunkTotal": len(regions),
                    "skippedSilenceSec": 0.0,
                    "segmentsFound": 0,
                    "latestText": f"首次使用正在自动下载本地语音模型（{size_hint}，仅需一次，完成后永久离线可用）...",
                }
            )

    mlx_whisper_mod: Any = None
    mlx_kwargs: dict[str, Any] = {}
    if engine_name == "mlx-whisper":
        import mlx_whisper  # Lazy import so Windows & mocked unit tests run cleanly

        mlx_whisper_mod = mlx_whisper
        mlx_kwargs = {
            "path_or_hf_repo": model_path,
            "temperature": (0.0, 0.2),
            "condition_on_previous_text": False,
            "no_speech_threshold": 0.6,
            "compression_ratio_threshold": 2.4,
            "logprob_threshold": -0.95,
            "hallucination_silence_threshold": 1.5,
            "word_timestamps": True,
        }
        if language and language != "auto":
            mlx_kwargs["language"] = language
            if language == "zh" and initial_prompt:
                mlx_kwargs["initial_prompt"] = initial_prompt
        elif initial_prompt:
            mlx_kwargs["initial_prompt"] = initial_prompt
    elif model_path == active_repo:
        # Download snapshot via HF mirror once before loading faster-whisper
        model_path = download_whisper_model(active_repo)

    active_total = sum(max(0.0, e - s) for s, e in regions)
    skipped_silence = max(0.0, total_dur - active_total)
    cleaned: list[dict[str, Any]] = []

    _cancel_idle_unload()
    try:
        for idx, (reg_start, reg_end) in enumerate(regions):
            if control_cb:
                control_cb()
            s_idx = max(0, int(reg_start * sr))
            e_idx = min(samples.size, int(reg_end * sr))
            chunk_samples = samples[s_idx:e_idx]
            if chunk_samples.size < int(sr * 0.1):
                continue

            with _transcribe_lock:
                if engine_name == "mlx-whisper":
                    result = mlx_whisper_mod.transcribe(chunk_samples, **mlx_kwargs)
                    raw_segments = result.get("segments") or []
                else:
                    raw_segments = _transcribe_chunk_faster_whisper(
                        chunk_samples,
                        model_path=model_path,
                        language=language,
                        initial_prompt=initial_prompt,
                    )
            for seg in raw_segments:
                no_speech_prob = float(seg.get("no_speech_prob", 0.0))
                avg_logprob = float(seg.get("avg_logprob", 0.0))
                compression_ratio = float(seg.get("compression_ratio", 1.0))
                for sub in _split_segment_by_word_pauses(seg):
                    text = sub["text"]
                    rel_start = float(sub["start"])
                    rel_end = float(sub["end"])
                    if not text:
                        continue
                    abs_start = reg_start + rel_start
                    abs_end = min(reg_end, reg_start + rel_end)
                    if abs_end <= abs_start:
                        abs_end = abs_start + 0.2
                    rms = segment_rms(samples, abs_start, abs_end, sr=sr)
                    if _is_implausible_segment(
                        text=text,
                        start=abs_start,
                        end=abs_end,
                        rms=rms,
                        no_speech_prob=no_speech_prob,
                        avg_logprob=avg_logprob,
                        compression_ratio=compression_ratio,
                    ):
                        continue
                    cleaned.append(
                        {
                            "start": round(abs_start, 2),
                            "end": round(abs_end, 2),
                            "text": text,
                        }
                    )

            if progress_cb:
                progress_cb(
                    {
                        "audioProcessedSec": round(reg_end, 1),
                        "audioTotalSec": round(total_dur, 1),
                        "chunkIndex": idx + 1,
                        "chunkTotal": len(regions),
                        "skippedSilenceSec": round(skipped_silence, 1),
                        "segmentsFound": len(cleaned),
                        "latestText": cleaned[-1]["text"] if cleaned else "",
                    }
                )
    finally:
        # Immediately return Metal scratch buffers to macOS and auto-unload full weights after idle
        release_whisper_memory(unload_model=False)
        _schedule_idle_unload()
    return cleaned


_CHAT_AUDIO_MODEL_PREFIXES = (
    "gemini-",
    "models/gemini-",
    "gpt-4o-audio",
    "gpt-4o-mini-audio",
    "qwen-audio",
    "qwen2-audio",
    "qwen2.5-omni",
    "qwen-omni",
    "glm-4-voice",
)

_NO_SPEECH_MARKERS = {
    "无语音",
    "无有效语音",
    "没有语音",
    "静音",
    "无人说话",
    "silence",
    "nospeech",
    "noaudio",
    "none",
    "null",
    "na",
}

_TIMESTAMP_LINE_RE = re.compile(
    r"^\s*\[?\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)\s*(?:[-–—~]\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?))?\s*\]?\s*[:：\-]?\s*(.+)$"
)


def resolve_remote_asr_target(api_base: str, model: str) -> tuple[str, str, str]:
    """
    Detect cloud ASR protocol and normalize target URL + model name.
    Returns (protocol, url, effective_model) where protocol is one of:
      - 'gemini_native': Google AI Studio native REST (:generateContent)
      - 'chat_audio':    OpenAI-compatible /chat/completions with input_audio (incl. Google AI Studio OpenAI layer)
      - 'whisper_audio': OpenAI-compatible /audio/transcriptions multipart upload
    """
    raw_base = (api_base or "").strip()
    raw_model = (model or "").strip()
    lower_model = raw_model.lower()

    if not raw_base and lower_model.startswith(("gemini-", "models/gemini-")):
        raw_base = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

    base_no_slash = raw_base.rstrip("/")
    base_no_query = base_no_slash.split("?", 1)[0].rstrip("/")
    lower_base = base_no_query.lower()

    is_google_host = "generativelanguage.googleapis.com" in lower_base
    is_chat_audio_model = any(lower_model.startswith(p) for p in _CHAT_AUDIO_MODEL_PREFIXES)

    # 1) Native Gemini :generateContent endpoint
    if ":generatecontent" in lower_base:
        eff_model = raw_model.removeprefix("models/") if raw_model else "gemini-2.5-flash"
        return "gemini_native", base_no_slash, eff_model

    if is_google_host and "/openai" not in lower_base and not lower_base.endswith("/audio/transcriptions"):
        eff_model = (raw_model.removeprefix("models/") if raw_model else "") or "gemini-2.5-flash"
        root = base_no_query
        if root.lower().endswith("/models"):
            root = root[: -len("/models")]
        if not re.search(r"/v\d+(?:alpha|beta\d*)?$", root, re.IGNORECASE):
            root = root + "/v1beta"
        return "gemini_native", f"{root}/models/{eff_model}:generateContent", eff_model

    # 2) OpenAI-compatible /chat/completions with input_audio (Google AI Studio OpenAI layer or multimodal proxies)
    if (
        lower_base.endswith("/chat/completions")
        or (is_google_host and "/openai" in lower_base)
        or (is_chat_audio_model and not lower_base.endswith("/audio/transcriptions"))
    ):
        eff_model = raw_model or "gemini-2.5-flash"
        if lower_base.endswith("/chat/completions"):
            url = base_no_slash
        else:
            url = base_no_slash + "/chat/completions"
        return "chat_audio", url, eff_model

    # 3) Standard OpenAI-compatible /audio/transcriptions (Whisper / SenseVoice / Groq / SiliconFlow)
    eff_model = raw_model or "whisper-1"
    if lower_base.endswith("/audio/transcriptions"):
        url = base_no_slash
    else:
        url = base_no_slash + "/audio/transcriptions"
    return "whisper_audio", url, eff_model


def _encode_wav_bytes(samples: np.ndarray, sr: int = 16000) -> bytes:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _parse_timestamp_seconds(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) and v >= 0.0 else None
    if not isinstance(value, str):
        return None
    s = value.strip().strip("[]()").strip()
    if not s:
        return None
    if s.lower().endswith("s") and ":" not in s:
        s = s[:-1].strip()
    try:
        v = float(s)
        return v if math.isfinite(v) and v >= 0.0 else None
    except ValueError:
        pass
    parts = s.split(":")
    if len(parts) in (2, 3):
        try:
            nums = [float(p) for p in parts]
            if any(not math.isfinite(n) or n < 0.0 for n in nums):
                return None
            if len(nums) == 2:
                return nums[0] * 60.0 + nums[1]
            return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
        except ValueError:
            return None
    return None


def _is_no_speech_placeholder(text: str) -> bool:
    cleaned = "".join(ch for ch in text.strip().lower() if ch.isalnum())
    return (not cleaned) or (cleaned in _NO_SPEECH_MARKERS)


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts).strip()
    return ""


def _build_multimodal_asr_prompt(
    language: str,
    chunk_dur: float,
    context_hint: str = "",
) -> str:
    if language == "zh":
        lang_rule = "中文语音请输出简体中文并加正确标点；夹杂的英文单词、专业术语或数字请保留原文。"
    elif language == "en":
        lang_rule = "Transcribe spoken English accurately with proper punctuation."
    else:
        lang_rule = "保留原始 spoken language（中英混合请原样保留）并加正确标点。"
    lines = [
        f"请将这段音频（总时长 {chunk_dur:.1f} 秒）逐字转写为带时间戳的文本。",
        "严格要求：",
        '1. 只输出合法 JSON 对象，格式为：{"segments":[{"start":0.0,"end":3.5,"text":"..."}]}，不要输出 Markdown 代码块或任何解释。',
        f"2. start 和 end 是相对于本段音频开头的秒数（范围 0.0 到 {chunk_dur:.1f}），按自然停顿、换气或说话人切换切分为简短句子（每句建议 2~15 秒）。",
        f"3. {lang_rule}",
        "4. 必须忠实逐字转写，不要总结、不要翻译、不要编造未说出的内容、不要在 text 中添加“说话人A:”前缀。",
        '5. 如果音频中只有静音、呼吸声或背景噪音，没有清晰人声，请返回 {"segments":[]}。',
    ]
    hint = context_hint.strip()
    if hint:
        lines.append(
            f"6. 前文上下文（仅供对齐人名、专业术语和语义连贯，严禁重复输出前文内容，只转写本段音频中新说出的话）：「{hint}」"
        )
    return "\n".join(lines)


def _tail_context_hint(segments: list[dict[str, Any]], max_chars: int = 200) -> str:
    if not segments:
        return ""
    texts: list[str] = []
    total = 0
    for seg in reversed(segments[-6:]):
        t = str(seg.get("text", "")).strip()
        if not t:
            continue
        texts.append(t)
        total += len(t)
        if total >= max_chars:
            break
    joined = " ".join(reversed(texts))
    return joined[-max_chars:].strip()


def _parse_llm_asr_segments(raw_content: Any, chunk_dur: float) -> list[dict[str, Any]]:
    text = _extract_message_text(raw_content)
    if not text:
        return []
    safe_dur = max(0.5, float(chunk_dur))

    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped)
        stripped = stripped.strip()

    parsed: Any = None
    for candidate in (stripped,):
        try:
            parsed = json.loads(candidate)
            break
        except json.JSONDecodeError:
            pass
    if parsed is None:
        first_obj, last_obj = stripped.find("{"), stripped.rfind("}")
        first_arr, last_arr = stripped.find("["), stripped.rfind("]")
        slices: list[str] = []
        if first_obj != -1 and last_obj > first_obj:
            slices.append(stripped[first_obj : last_obj + 1])
        if first_arr != -1 and last_arr > first_arr:
            slices.append(stripped[first_arr : last_arr + 1])
        for cand in slices:
            try:
                parsed = json.loads(cand)
                break
            except json.JSONDecodeError:
                continue

    raw_items: list[dict[str, Any]] = []
    if isinstance(parsed, dict):
        for key in ("segments", "items", "utterances", "transcript", "results"):
            val = parsed.get(key)
            if isinstance(val, list):
                raw_items = [x for x in val if isinstance(x, dict)]
                break
        if not raw_items and isinstance(parsed.get("text"), str):
            full = parsed["text"].strip()
            if full and not _is_no_speech_placeholder(full) and not _is_hallucination(full):
                return [{"start": 0.0, "end": round(safe_dur, 2), "text": full}]
            return []
    elif isinstance(parsed, list):
        raw_items = [x for x in parsed if isinstance(x, dict)]

    if parsed is not None:
        out: list[dict[str, Any]] = []
        valid_items: list[tuple[float | None, float | None, str]] = []
        for item in raw_items:
            seg_text = str(
                item.get("text") or item.get("content") or item.get("transcript") or ""
            ).strip()
            if not seg_text or _is_no_speech_placeholder(seg_text) or _is_hallucination(seg_text):
                continue
            s_val = _parse_timestamp_seconds(
                item.get("start")
                if item.get("start") is not None
                else item.get("start_time", item.get("startTime", item.get("from")))
            )
            e_val = _parse_timestamp_seconds(
                item.get("end")
                if item.get("end") is not None
                else item.get("end_time", item.get("endTime", item.get("to")))
            )
            valid_items.append((s_val, e_val, seg_text))

        n = len(valid_items)
        for idx, (s_val, e_val, seg_text) in enumerate(valid_items):
            if s_val is None:
                s_val = (safe_dur * idx) / max(1, n)
            s_val = max(0.0, min(safe_dur, s_val))
            if e_val is None or e_val <= s_val:
                next_s = valid_items[idx + 1][0] if idx + 1 < n else None
                fallback_end = next_s if (next_s is not None and next_s > s_val) else (safe_dur * (idx + 1)) / max(1, n)
                e_val = max(s_val + 0.3, min(safe_dur, fallback_end))
            else:
                e_val = max(s_val + 0.2, min(safe_dur, e_val))
            out.append({"start": round(s_val, 2), "end": round(e_val, 2), "text": seg_text})
        return out

    # Fallback 1: timestamped lines like [00:01 - 00:05] 文本 or [00:01] 文本
    line_hits: list[tuple[float, float | None, str]] = []
    for line in stripped.splitlines():
        m = _TIMESTAMP_LINE_RE.match(line)
        if not m:
            continue
        s_t = _parse_timestamp_seconds(m.group(1))
        e_t = _parse_timestamp_seconds(m.group(2)) if m.group(2) else None
        seg_text = m.group(3).strip()
        if s_t is not None and seg_text and not _is_no_speech_placeholder(seg_text) and not _is_hallucination(seg_text):
            line_hits.append((min(safe_dur, s_t), min(safe_dur, e_t) if e_t is not None else None, seg_text))
    if line_hits:
        out = []
        for idx, (s_t, e_t, seg_text) in enumerate(line_hits):
            if e_t is None or e_t <= s_t:
                next_s = line_hits[idx + 1][0] if idx + 1 < len(line_hits) else safe_dur
                e_t = max(s_t + 0.3, min(safe_dur, next_s))
            out.append({"start": round(s_t, 2), "end": round(e_t, 2), "text": seg_text})
        return out

    # Fallback 2: plain transcript text
    if _is_no_speech_placeholder(stripped) or _is_hallucination(stripped):
        return []
    return [{"start": 0.0, "end": round(safe_dur, 2), "text": stripped}]


def _format_remote_asr_error(resp: httpx.Response, protocol: str, model: str) -> str:
    detail = ""
    try:
        err_json = resp.json()
        if isinstance(err_json, dict):
            err_obj = err_json.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                detail = str(err_obj["message"])
            elif isinstance(err_obj, str):
                detail = err_obj
            elif err_json.get("detail"):
                detail = str(err_json["detail"])
        elif isinstance(err_json, list) and err_json and isinstance(err_json[0], dict):
            err_obj = err_json[0].get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                detail = str(err_obj["message"])
    except Exception:
        pass
    if not detail:
        detail = (resp.text or "").strip()[:240]

    provider_hint = "Google AI Studio / 云端多模态" if protocol in ("chat_audio", "gemini_native") else "云端 ASR"
    if resp.status_code in (401, 403):
        hint = "请检查 API Key 是否正确及项目权限/赠金状态"
    elif resp.status_code == 404:
        hint = f"请检查接口地址与模型名「{model}」是否存在（例如 gemini-2.5-flash）"
    elif resp.status_code == 429:
        hint = "请求频率或额度已达上限，请稍后重试或切换计费/赠金项目"
    else:
        hint = "请检查网络与接口配置"
    return f"{provider_hint}转写失败 (HTTP {resp.status_code})：{hint}。{detail}".strip()


async def _call_remote_whisper_chunk(
    client: httpx.AsyncClient,
    *,
    url: str,
    api_key: str,
    model: str,
    language: str,
    wav_bytes: bytes,
    chunk_dur: float,
    filename: str = "chunk.wav",
) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    data: dict[str, str] = {
        "model": model,
        "response_format": "verbose_json",
    }
    if language and language != "auto":
        data["language"] = language

    files = {"file": (filename, wav_bytes, "audio/wav")}
    resp = await client.post(url, headers=headers, data=data, files=files)
    if resp.status_code >= 400:
        raise RuntimeError(_format_remote_asr_error(resp, "whisper_audio", model))
    payload = resp.json()

    segments = payload.get("segments")
    if isinstance(segments, list) and segments:
        out: list[dict[str, Any]] = []
        for seg in segments:
            text = str(seg.get("text", "")).strip()
            if not text or _is_hallucination(text):
                continue
            out.append(
                {
                    "start": round(float(seg.get("start", 0.0)), 2),
                    "end": round(float(seg.get("end", 0.0)), 2),
                    "text": text,
                }
            )
        return out

    full_text = str(payload.get("text", "")).strip()
    if not full_text or _is_hallucination(full_text):
        return []
    return [{"start": 0.0, "end": round(max(0.5, chunk_dur), 2), "text": full_text}]


async def _call_remote_chat_audio_chunk(
    client: httpx.AsyncClient,
    *,
    url: str,
    api_key: str,
    model: str,
    language: str,
    wav_bytes: bytes,
    chunk_dur: float,
    context_hint: str = "",
) -> list[dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    b64_audio = base64.b64encode(wav_bytes).decode("ascii")
    prompt = _build_multimodal_asr_prompt(language, chunk_dur, context_hint=context_hint)
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": b64_audio,
                            "format": "wav",
                        },
                    },
                ],
            }
        ],
    }
    resp = await client.post(url, headers=headers, json=body)
    if resp.status_code == 400 and "response_format" in body:
        body.pop("response_format", None)
        resp = await client.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        raise RuntimeError(_format_remote_asr_error(resp, "chat_audio", model))
    payload = resp.json()
    choices = payload.get("choices") or []
    if not choices:
        return []
    msg = choices[0].get("message") or {}
    return _parse_llm_asr_segments(msg.get("content"), chunk_dur)


async def _call_remote_gemini_native_chunk(
    client: httpx.AsyncClient,
    *,
    url: str,
    api_key: str,
    model: str,
    language: str,
    wav_bytes: bytes,
    chunk_dur: float,
    context_hint: str = "",
) -> list[dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if api_key and "key=" not in url.lower():
        headers["x-goog-api-key"] = api_key
    b64_audio = base64.b64encode(wav_bytes).decode("ascii")
    prompt = _build_multimodal_asr_prompt(language, chunk_dur, context_hint=context_hint)
    body: dict[str, Any] = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": "audio/wav",
                            "data": b64_audio,
                        }
                    },
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }
    resp = await client.post(url, headers=headers, json=body)
    if resp.status_code == 400 and "responseMimeType" in body.get("generationConfig", {}):
        body["generationConfig"].pop("responseMimeType", None)
        resp = await client.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        raise RuntimeError(_format_remote_asr_error(resp, "gemini_native", model))
    payload = resp.json()
    candidates = payload.get("candidates") or []
    if not candidates:
        return []
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return _parse_llm_asr_segments(parts, chunk_dur)


async def transcribe_track_remote(
    wav_path: str | Path,
    api_base: str,
    api_key: str,
    model: str = "whisper-1",
    language: str = "zh",
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    control_cb: Callable[[], None] | None = None,
    initial_context: str = "",
) -> list[dict[str, Any]]:
    """
    Cloud ASR via:
      1. Google AI Studio / OpenAI-compatible multimodal /chat/completions (input_audio)
      2. Google AI Studio native Gemini REST (:generateContent with inline_data)
      3. OpenAI-compatible /audio/transcriptions (Whisper / SenseVoice / Groq / SiliconFlow)
    Automatically skips silence via VAD and chunks long audio so payload sizes stay small and
    API credits are not wasted on silent sections.
    """
    protocol, url, eff_model = resolve_remote_asr_target(api_base, model)
    samples, sr = load_wav_float32(wav_path)
    total_dur = samples.size / float(max(1, sr))
    samples, _applied_gain = normalize_low_gain_speech(samples, sr=sr)

    if total_dur <= 0.0 or not detect_speech_activity(samples, sr=sr):
        if progress_cb:
            progress_cb(
                {
                    "audioProcessedSec": total_dur,
                    "audioTotalSec": total_dur,
                    "chunkIndex": 0,
                    "chunkTotal": 0,
                    "skippedSilenceSec": round(total_dur, 1),
                    "segmentsFound": 0,
                    "latestText": "",
                }
            )
        return []

    is_llm_audio = protocol in ("chat_audio", "gemini_native")
    regions = extract_speech_regions(
        samples,
        sr=sr,
        min_speech_sec=0.25 if is_llm_audio else 0.15,
        pad_sec=0.8 if is_llm_audio else 0.45,
        merge_gap_sec=12.0 if is_llm_audio else 6.0,
        max_chunk_sec=120.0,
    )
    if not regions:
        if progress_cb:
            progress_cb(
                {
                    "audioProcessedSec": total_dur,
                    "audioTotalSec": total_dur,
                    "chunkIndex": 0,
                    "chunkTotal": 0,
                    "skippedSilenceSec": round(total_dur, 1),
                    "segmentsFound": 0,
                    "latestText": "",
                }
            )
        return []

    active_total = sum(max(0.0, e - s) for s, e in regions)
    skipped_silence = max(0.0, total_dur - active_total)
    cleaned: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=180.0) as client:
        for idx, (reg_start, reg_end) in enumerate(regions):
            if control_cb:
                await asyncio.to_thread(control_cb)
            s_idx = max(0, int(reg_start * sr))
            e_idx = min(samples.size, int(reg_end * sr))
            chunk_samples = samples[s_idx:e_idx]
            if chunk_samples.size < int(sr * 0.1):
                continue
            chunk_dur = chunk_samples.size / float(max(1, sr))
            wav_bytes = _encode_wav_bytes(chunk_samples, sr=sr)
            context_hint = (
                (_tail_context_hint(cleaned) or initial_context.strip()[-200:])
                if is_llm_audio
                else ""
            )

            if protocol == "chat_audio":
                chunk_segs = await _call_remote_chat_audio_chunk(
                    client,
                    url=url,
                    api_key=api_key,
                    model=eff_model,
                    language=language,
                    wav_bytes=wav_bytes,
                    chunk_dur=chunk_dur,
                    context_hint=context_hint,
                )
            elif protocol == "gemini_native":
                chunk_segs = await _call_remote_gemini_native_chunk(
                    client,
                    url=url,
                    api_key=api_key,
                    model=eff_model,
                    language=language,
                    wav_bytes=wav_bytes,
                    chunk_dur=chunk_dur,
                    context_hint=context_hint,
                )
            else:
                chunk_segs = await _call_remote_whisper_chunk(
                    client,
                    url=url,
                    api_key=api_key,
                    model=eff_model,
                    language=language,
                    wav_bytes=wav_bytes,
                    chunk_dur=chunk_dur,
                    filename=f"{Path(wav_path).stem}_{idx}.wav",
                )

            for seg in chunk_segs:
                seg_text = str(seg.get("text", "")).strip()
                if not seg_text or _is_hallucination(seg_text):
                    continue
                rel_start = max(0.0, min(chunk_dur, float(seg.get("start", 0.0))))
                rel_end = max(rel_start + 0.2, min(chunk_dur, float(seg.get("end", rel_start + 0.5))))
                abs_start = round(reg_start + rel_start, 2)
                abs_end = round(min(total_dur, max(abs_start + 0.2, reg_start + rel_end)), 2)
                cleaned.append({"start": abs_start, "end": abs_end, "text": seg_text})

            if progress_cb:
                progress_cb(
                    {
                        "audioProcessedSec": round(reg_end, 1),
                        "audioTotalSec": round(total_dur, 1),
                        "chunkIndex": idx + 1,
                        "chunkTotal": len(regions),
                        "skippedSilenceSec": round(skipped_silence, 1),
                        "segmentsFound": len(cleaned),
                        "latestText": cleaned[-1]["text"] if cleaned else "",
                    }
                )

    return cleaned
