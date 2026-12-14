"""Whisper transcription via local cached MLX model or optional remote OpenAI-compatible ASR."""

from __future__ import annotations

import gc
import os
import platform
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable

import httpx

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


async def transcribe_track_remote(
    wav_path: str | Path,
    api_base: str,
    api_key: str,
    model: str = "whisper-1",
    language: str = "zh",
) -> list[dict[str, Any]]:
    """Optional cloud ASR via OpenAI-compatible /audio/transcriptions endpoint."""
    url = api_base.rstrip("/") + "/audio/transcriptions"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    data: dict[str, str] = {
        "model": model,
        "response_format": "verbose_json",
    }
    if language and language != "auto":
        data["language"] = language

    with open(wav_path, "rb") as f:
        files = {"file": (Path(wav_path).name, f, "audio/wav")}
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(url, headers=headers, data=data, files=files)
            resp.raise_for_status()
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
    samples, sr = load_wav_float32(wav_path)
    dur = round(samples.size / max(1, sr), 2)
    return [{"start": 0.0, "end": max(0.5, dur), "text": full_text}]
