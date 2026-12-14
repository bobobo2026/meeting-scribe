"""Speaker acoustic embedding extraction (3D-Speaker CAM++ ONNX + MFCC fallback),
anchor-first clustering diarization, and persistent team voiceprint store."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import urllib.request
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
from scipy.fftpack import dct
from sklearn.cluster import AgglomerativeClustering
from sklearn.metrics import silhouette_score

from .audio_utils import SAMPLE_RATE


def _resolve_default_data_dir() -> Path:
    override = os.environ.get("MEETING_SCRIBE_DATA_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "MeetingScribe"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MeetingScribe"
    return Path.home() / ".local" / "share" / "MeetingScribe"


APP_SUPPORT_DIR = _resolve_default_data_dir()
DEFAULT_VOICEPRINT_PATH = APP_SUPPORT_DIR / "voiceprints.json"
LEGACY_VOICEPRINT_PATH = Path(__file__).resolve().parent.parent / "data" / "voiceprints.json"

MODELS_DIR = APP_SUPPORT_DIR / "models"
CAMPP_MODEL_FILENAME = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
CAMPP_MODEL_PATH = MODELS_DIR / CAMPP_MODEL_FILENAME
CAMPP_MIN_BYTES = 20_000_000  # ~27 MB ONNX file
CAMPP_EMBEDDING_DIM = 192
MFCC_EMBEDDING_DIM = 74

CAMPP_MODEL_URLS = [
    "https://spacebit.cn/meeting-scribe/models/campplus_zh_en_16k.onnx",
    "https://hf-mirror.com/csukuangfj/speaker-embedding-models/resolve/main/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
    "https://huggingface.co/csukuangfj/speaker-embedding-models/resolve/main/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
]

# Calibrated cosine similarity thresholds per embedding model
CAMPP_CLUSTER_DISTANCE_THRESHOLD = 0.55  # average cosine distance between distinct speakers
CAMPP_CENTROID_MERGE_THRESHOLD = 0.72    # merge two clusters if centroids are this close
CAMPP_VOICEPRINT_CLUSTER_THRESHOLD = 0.58  # cross-meeting cluster centroid match
CAMPP_VOICEPRINT_SEGMENT_THRESHOLD = 0.55  # single-utterance live match
CAMPP_HIGH_MATCH_THRESHOLD = 0.52          # UI suggestion highlight threshold

MFCC_VOICEPRINT_THRESHOLD = 0.88
MFCC_HIGH_MATCH_THRESHOLD = 0.82

_CAMPP_LOCK = threading.Lock()
_CAMPP_SESSION: Any = None
_CAMPP_DOWNLOAD_FAILED = False


def _onnxruntime_available() -> bool:
    try:
        import onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def is_campp_model_cached() -> bool:
    try:
        return CAMPP_MODEL_PATH.is_file() and CAMPP_MODEL_PATH.stat().st_size >= CAMPP_MIN_BYTES
    except OSError:
        return False


def ensure_campp_model_downloaded(timeout_sec: float = 45.0) -> Path | None:
    """Ensure the 27 MB 3D-Speaker CAM++ ONNX model is cached locally, downloading if needed."""
    global _CAMPP_DOWNLOAD_FAILED
    if is_campp_model_cached():
        return CAMPP_MODEL_PATH

    if os.environ.get("MEETING_SCRIBE_OFFLINE_DIARIZER", "").strip() == "1":
        return None

    with _CAMPP_LOCK:
        if is_campp_model_cached():
            return CAMPP_MODEL_PATH
        if _CAMPP_DOWNLOAD_FAILED:
            return None

        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = MODELS_DIR / f"{CAMPP_MODEL_FILENAME}.{uuid.uuid4().hex[:6]}.tmp"

        for url in CAMPP_MODEL_URLS:
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "MeetingScribe/0.4.5"},
                )
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    if getattr(resp, "status", 200) != 200:
                        continue
                    with open(tmp_path, "wb") as out_f:
                        shutil.copyfileobj(resp, out_f, length=256 * 1024)
                if tmp_path.is_file() and tmp_path.stat().st_size >= CAMPP_MIN_BYTES:
                    tmp_path.replace(CAMPP_MODEL_PATH)
                    return CAMPP_MODEL_PATH
                tmp_path.unlink(missing_ok=True)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                continue

        _CAMPP_DOWNLOAD_FAILED = True
        return None


def _get_campp_session(auto_download: bool = True) -> Any | None:
    """Return cached onnxruntime InferenceSession for CAM++, or None if unavailable."""
    global _CAMPP_SESSION
    forced = os.environ.get("MEETING_SCRIBE_DIARIZER_BACKEND", "auto").strip().lower()
    if forced == "mfcc":
        return None
    if not _onnxruntime_available():
        return None

    if _CAMPP_SESSION is not None:
        return _CAMPP_SESSION

    model_path: Path | None = CAMPP_MODEL_PATH if is_campp_model_cached() else None
    if model_path is None and auto_download:
        model_path = ensure_campp_model_downloaded()
    if model_path is None:
        return None

    with _CAMPP_LOCK:
        if _CAMPP_SESSION is not None:
            return _CAMPP_SESSION
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = max(1, min(4, os.cpu_count() or 2))
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            _CAMPP_SESSION = ort.InferenceSession(
                str(model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            return _CAMPP_SESSION
        except Exception:
            return None


def release_diarizer_session() -> None:
    """Release cached ONNX Runtime session to free RAM when idle."""
    global _CAMPP_SESSION
    with _CAMPP_LOCK:
        _CAMPP_SESSION = None


def get_diarizer_backend_info() -> dict[str, Any]:
    forced = os.environ.get("MEETING_SCRIBE_DIARIZER_BACKEND", "auto").strip().lower()
    ort_ok = _onnxruntime_available()
    cached = is_campp_model_cached()
    use_campp = forced != "mfcc" and ort_ok and cached
    return {
        "diarizerModel": "campplus-192" if use_campp else "mfcc-74",
        "diarizerModelLabel": "3D-Speaker CAM++ 深度声纹" if use_campp else "基础声学特征 (MFCC)",
        "diarizerModelCached": cached,
        "diarizerOnnxReady": ort_ok,
        "diarizerModelPath": str(CAMPP_MODEL_PATH) if cached else "",
    }


def _model_name_for_dim(dim: int) -> str:
    return "campplus-192" if dim == CAMPP_EMBEDDING_DIM else f"mfcc-{dim}"


def _default_vp_threshold(dim: int, *, for_cluster: bool = False) -> float:
    if dim == CAMPP_EMBEDDING_DIM:
        return CAMPP_VOICEPRINT_CLUSTER_THRESHOLD if for_cluster else CAMPP_VOICEPRINT_SEGMENT_THRESHOLD
    return MFCC_VOICEPRINT_THRESHOLD


def _high_match_threshold(dim: int) -> float:
    return CAMPP_HIGH_MATCH_THRESHOLD if dim == CAMPP_EMBEDDING_DIM else MFCC_HIGH_MATCH_THRESHOLD


# ---------------------------------------------------------------------------
# Kaldi-compatible 80-dim Fbank for 3D-Speaker CAM++
# ---------------------------------------------------------------------------

def _kaldi_mel(freq: np.ndarray | float) -> np.ndarray | float:
    return 1127.0 * np.log(1.0 + np.asarray(freq, dtype=np.float64) / 700.0)


@lru_cache(maxsize=8)
def _kaldi_mel_filterbank(sr: int = 16000, n_fft: int = 512, num_bins: int = 80) -> np.ndarray:
    low_mel = float(_kaldi_mel(20.0))
    high_mel = float(_kaldi_mel(sr / 2.0))
    mel_delta = (high_mel - low_mel) / (num_bins + 1)
    fft_freqs = (sr / float(n_fft)) * np.arange(n_fft // 2 + 1, dtype=np.float64)
    fft_mels = _kaldi_mel(fft_freqs)

    fb = np.zeros((num_bins, n_fft // 2 + 1), dtype=np.float64)
    for m in range(num_bins):
        left = low_mel + m * mel_delta
        center = low_mel + (m + 1) * mel_delta
        right = low_mel + (m + 2) * mel_delta
        up = (fft_mels - left) / (center - left)
        down = (right - fft_mels) / (right - center)
        fb[m] = np.maximum(0.0, np.minimum(up, down))
    return fb


@lru_cache(maxsize=8)
def _povey_window(frame_len: int) -> np.ndarray:
    n = np.arange(frame_len, dtype=np.float64)
    return np.power(0.5 - 0.5 * np.cos(2.0 * np.pi * n / max(1, frame_len - 1)), 0.85)


def _extract_kaldi_fbank_80(samples: np.ndarray, sr: int = SAMPLE_RATE) -> np.ndarray:
    """Exact numpy match to torchaudio.compliance.kaldi.fbank(num_mel_bins=80) + global-mean CMN."""
    frame_len = int(round(0.025 * sr))   # 400 @ 16kHz
    frame_shift = int(round(0.010 * sr)) # 160 @ 16kHz
    n_fft = 512

    x = np.asarray(samples, dtype=np.float32)
    # Cap long utterances to center 15 seconds so inference stays fast & crisp
    max_samples = int(sr * 15.0)
    if x.size > max_samples:
        start = (x.size - max_samples) // 2
        x = x[start : start + max_samples]
    if x.size < frame_len:
        x = np.pad(x, (0, frame_len - x.size))

    n_frames = 1 + (x.size - frame_len) // frame_shift
    idx = np.arange(frame_len)[None, :] + np.arange(n_frames)[:, None] * frame_shift
    frames = x[idx].astype(np.float64)

    # Trim near-silent frames if enough active voice frames exist (prevents long pauses diluting CMN)
    frame_rms = np.sqrt(np.mean(frames**2, axis=1))
    if frame_rms.size >= 40:
        rms_thresh = max(0.0025, float(np.percentile(frame_rms, 25)) * 0.8)
        active = frame_rms >= rms_thresh
        if int(np.sum(active)) >= 25:
            frames = frames[active]

    frames = frames - np.mean(frames, axis=1, keepdims=True)
    frames[:, 1:] = frames[:, 1:] - 0.97 * frames[:, :-1]
    frames[:, 0] = frames[:, 0] * 0.03
    frames = frames * _povey_window(frame_len)[None, :]

    spec = np.abs(np.fft.rfft(frames, n=n_fft)) ** 2
    fb = _kaldi_mel_filterbank(sr, n_fft, 80)
    mel_e = np.maximum(np.dot(spec, fb.T), np.finfo(np.float32).eps)
    log_mel = np.log(mel_e).astype(np.float32)
    # 3D-Speaker global-mean cepstral mean normalization
    log_mel = log_mel - np.mean(log_mel, axis=0, keepdims=True)
    return log_mel


def _extract_campp_embedding(samples: np.ndarray, sr: int = SAMPLE_RATE, session: Any = None) -> np.ndarray | None:
    if samples.size < int(sr * 0.25):
        return None
    sess = session or _get_campp_session(auto_download=True)
    if sess is None:
        return None
    try:
        feat = _extract_kaldi_fbank_80(samples, sr=sr)[None, :, :]
        if feat.shape[1] < 8:
            return None
        out = sess.run(["embedding"], {"x": feat})[0][0].astype(np.float32)
        if not np.all(np.isfinite(out)):
            return None
        norm = float(np.linalg.norm(out))
        if norm > 1e-8:
            out = out / norm
        return out
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Legacy 74-dim MFCC + F0 fallback (offline / no onnxruntime)
# ---------------------------------------------------------------------------

def _hz_to_mel(hz: np.ndarray | float) -> np.ndarray | float:
    return 2595.0 * np.log10(1.0 + np.asarray(hz) / 700.0)


def _mel_to_hz(mel: np.ndarray | float) -> np.ndarray | float:
    return 700.0 * (10.0 ** (np.asarray(mel) / 2595.0) - 1.0)


@lru_cache(maxsize=8)
def _build_mel_filterbank(sr: int, n_fft: int, n_mels: int = 40) -> np.ndarray:
    low_mel = float(_hz_to_mel(60.0))
    high_mel = float(_hz_to_mel(sr / 2.0))
    mel_points = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    bins = np.floor((n_fft + 1) * hz_points / sr).astype(int)

    fbank = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = int(bins[m - 1]), int(bins[m]), int(bins[m + 1])
        center = max(center, left + 1)
        right = max(right, center + 1)
        for k in range(left, min(center, fbank.shape[1])):
            fbank[m - 1, k] = (k - left) / (center - left)
        for k in range(center, min(right, fbank.shape[1])):
            fbank[m - 1, k] = (right - k) / (right - center)
    return fbank


def _estimate_frame_f0(frame: np.ndarray, sr: int, fmin: float = 70.0, fmax: float = 380.0) -> float:
    energy = float(np.dot(frame, frame))
    if energy < 1e-6:
        return 0.0
    centered = frame - np.mean(frame)
    acf = np.correlate(centered, centered, mode="full")[len(centered) - 1 :]
    if acf[0] <= 1e-8:
        return 0.0
    min_lag = max(1, int(sr / fmax))
    max_lag = min(len(acf) - 1, int(sr / fmin))
    if max_lag <= min_lag:
        return 0.0
    sub = acf[min_lag : max_lag + 1]
    peak_idx = int(np.argmax(sub))
    peak_val = float(sub[peak_idx] / acf[0])
    if peak_val < 0.3:
        return 0.0
    return float(sr / (min_lag + peak_idx))


def _extract_mfcc_embedding(samples: np.ndarray, sr: int = SAMPLE_RATE) -> np.ndarray:
    """Fallback 74-dim acoustic speaker embedding (MFCC + spectral envelope + F0)."""
    if samples.size < int(sr * 0.2):
        return np.zeros(MFCC_EMBEDDING_DIM, dtype=np.float32)

    emphasized = np.append(samples[0], samples[1:] - 0.97 * samples[:-1]).astype(np.float32)
    frame_len = int(0.025 * sr)
    hop_len = int(0.010 * sr)
    n_fft = 512

    if emphasized.size < frame_len:
        emphasized = np.pad(emphasized, (0, frame_len - emphasized.size))

    n_frames = 1 + (emphasized.size - frame_len) // hop_len
    indices = np.arange(frame_len)[None, :] + np.arange(n_frames)[:, None] * hop_len
    frames = emphasized[indices]

    frame_rms = np.sqrt(np.mean(frames**2, axis=1))
    thresh = max(0.004, float(np.percentile(frame_rms, 30)) * 1.1)
    active_mask = frame_rms >= thresh
    active_frames = frames[active_mask] if np.sum(active_mask) >= 5 else frames

    windowed = active_frames * np.hamming(frame_len)[None, :]
    mag_spec = np.abs(np.fft.rfft(windowed, n=n_fft))
    pow_spec = (1.0 / n_fft) * (mag_spec**2)

    fbank = _build_mel_filterbank(sr, n_fft, n_mels=40)
    mel_energy = np.dot(pow_spec, fbank.T)
    mel_energy = np.where(mel_energy <= 1e-10, 1e-10, mel_energy)
    log_mel = np.log(mel_energy)

    mfcc = dct(log_mel, type=2, axis=1, norm="ortho")[:, 1:21]
    mfcc_mean = np.mean(mfcc, axis=0)
    mfcc_std = np.std(mfcc, axis=0)

    if mfcc.shape[0] > 1:
        delta = np.diff(mfcc, axis=0)
        delta_mean = np.mean(np.abs(delta), axis=0)
    else:
        delta_mean = np.zeros(20, dtype=np.float32)

    coarse_mel = np.mean(log_mel.reshape(log_mel.shape[0], 8, 5), axis=2)
    coarse_mel_mean = np.mean(coarse_mel, axis=0)
    coarse_mel_mean = coarse_mel_mean - np.mean(coarse_mel_mean)

    step = max(1, active_frames.shape[0] // 40)
    f0_vals = [
        _estimate_frame_f0(active_frames[i], sr)
        for i in range(0, active_frames.shape[0], step)
    ]
    voiced = [v for v in f0_vals if v > 0.0]
    if voiced:
        f0_med = float(np.median(voiced)) / 300.0
        f0_iqr = float(np.percentile(voiced, 75) - np.percentile(voiced, 25)) / 100.0
        voiced_ratio = float(len(voiced) / max(1, len(f0_vals)))
    else:
        f0_med, f0_iqr, voiced_ratio = 0.0, 0.0, 0.0

    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    spec_sum = np.sum(mag_spec, axis=1) + 1e-8
    centroids = np.sum(mag_spec * freqs[None, :], axis=1) / spec_sum
    centroid_mean = float(np.mean(centroids)) / (sr / 2.0)
    centroid_std = float(np.std(centroids)) / (sr / 2.0)

    pitch_vec = np.array(
        [f0_med * 3.0, f0_iqr * 1.5, voiced_ratio, centroid_mean * 2.5, centroid_std * 1.5, 0.0],
        dtype=np.float32,
    )

    emb = np.concatenate(
        [
            mfcc_mean / (np.linalg.norm(mfcc_mean) + 1e-8) * 2.0,
            mfcc_std / (np.linalg.norm(mfcc_std) + 1e-8),
            delta_mean / (np.linalg.norm(delta_mean) + 1e-8) * 0.7,
            coarse_mel_mean / (np.linalg.norm(coarse_mel_mean) + 1e-8),
            pitch_vec,
        ]
    ).astype(np.float32)

    norm = float(np.linalg.norm(emb))
    if norm > 1e-8:
        emb = emb / norm
    return emb


def extract_speaker_embedding(
    samples: np.ndarray,
    sr: int = SAMPLE_RATE,
    *,
    backend: str = "auto",
) -> np.ndarray:
    """
    Extract an L2-normalized speaker embedding.
    Uses Alibaba 3D-Speaker CAM++ (192-dim ONNX) when available, falling back to 74-dim MFCC.
    """
    use_mode = backend.strip().lower()
    if use_mode == "auto":
        use_mode = os.environ.get("MEETING_SCRIBE_DIARIZER_BACKEND", "auto").strip().lower()

    if use_mode != "mfcc":
        sess = _get_campp_session(auto_download=True)
        if sess is not None:
            if samples.size < int(sr * 0.25):
                return np.zeros(CAMPP_EMBEDDING_DIM, dtype=np.float32)
            emb = _extract_campp_embedding(samples, sr=sr, session=sess)
            if emb is not None:
                return emb

    return _extract_mfcc_embedding(samples, sr=sr)


def extract_speaker_mean_embedding(
    audio_samples: np.ndarray,
    segments: list[dict[str, Any]],
    sr: int = SAMPLE_RATE,
    max_segments: int = 24,
) -> list[float] | None:
    """Compute a normalized mean speaker embedding across a speaker's segments."""
    if audio_samples.size == 0 or not segments:
        return None
    ranked = sorted(
        segments,
        key=lambda s: max(0.0, float(s.get("end", 0.0)) - float(s.get("start", 0.0))),
        reverse=True,
    )
    vecs: list[np.ndarray] = []
    weights: list[float] = []
    for seg in ranked:
        if len(vecs) >= max_segments:
            break
        start_sec = max(0.0, float(seg.get("start", 0.0)))
        end_sec = max(start_sec, float(seg.get("end", 0.0)))
        dur = end_sec - start_sec
        if dur < 0.35:
            continue
        i0 = int(start_sec * sr)
        i1 = min(int(audio_samples.size), int(end_sec * sr))
        if i1 - i0 < int(sr * 0.30):
            continue
        clip = audio_samples[i0:i1]
        if float(np.sqrt(np.mean(clip * clip))) < 0.004:
            continue
        emb = extract_speaker_embedding(clip, sr=sr)
        if float(np.linalg.norm(emb)) > 1e-6:
            vecs.append(emb.astype(np.float64))
            weights.append(min(dur, 12.0))

    if not vecs:
        return None
    w = np.asarray(weights, dtype=np.float64)[:, None]
    mean_v = np.sum(np.vstack(vecs) * w, axis=0) / float(np.sum(w))
    norm = float(np.linalg.norm(mean_v))
    if norm <= 1e-8:
        return None
    mean_v = mean_v / norm
    return [round(float(x), 6) for x in mean_v]


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    a64 = np.asarray(a, dtype=np.float64)
    b64 = np.asarray(b, dtype=np.float64)
    na = float(np.linalg.norm(a64))
    nb = float(np.linalg.norm(b64))
    if na < 1e-8 or nb < 1e-8:
        return 0.0
    return float(np.dot(a64, b64) / (na * nb))


class VoiceprintStore:
    """Persistent JSON-backed team voiceprint library supporting CAM++ (192-dim) and legacy MFCC (74-dim)."""

    def __init__(self, path: str | Path = DEFAULT_VOICEPRINT_PATH) -> None:
        self.path = Path(path)
        if self.path == DEFAULT_VOICEPRINT_PATH and not self.path.exists() and LEGACY_VOICEPRINT_PATH.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(LEGACY_VOICEPRINT_PATH, self.path)

    def _load_raw(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _save_raw(self, items: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def list_voiceprints(self) -> list[dict[str, Any]]:
        items = self._load_raw()
        campp_ready = is_campp_model_cached() and _onnxruntime_available()
        result: list[dict[str, Any]] = []
        for item in items:
            dim = len(item.get("embedding", []))
            model = str(item.get("model") or _model_name_for_dim(dim))
            result.append(
                {
                    "id": item["id"],
                    "name": item["name"],
                    "samplesCount": int(item.get("samplesCount", 1)),
                    "updatedAt": item.get("updatedAt", ""),
                    "embeddingDim": dim,
                    "model": model,
                    "needsUpgrade": bool(campp_ready and dim != CAMPP_EMBEDDING_DIM),
                }
            )
        return result

    def match_embedding(
        self,
        emb: np.ndarray,
        threshold: float | None = None,
        *,
        for_cluster: bool = False,
    ) -> tuple[str | None, float]:
        eff_thresh = (
            float(threshold)
            if threshold is not None
            else _default_vp_threshold(int(emb.size), for_cluster=for_cluster)
        )
        items = self._load_raw()
        best_name: str | None = None
        best_score = -1.0
        for item in items:
            vec = np.asarray(item.get("embedding", []), dtype=np.float32)
            if vec.size != emb.size or vec.size == 0:
                continue
            score = cosine_similarity(emb, vec)
            if score > best_score:
                best_score = score
                best_name = str(item["name"])
        if best_name and best_score >= eff_thresh:
            return best_name, best_score
        return None, best_score

    def match_clusters_one_to_one(
        self,
        cluster_centroids: dict[int, np.ndarray],
        threshold: float | None = None,
    ) -> dict[int, tuple[str, float]]:
        """
        Greedily match cluster centroids to saved team voiceprints 1-to-1.
        Guarantees two distinct speaker clusters in the same meeting never collapse onto the same saved name.
        """
        if not cluster_centroids:
            return {}
        items = self._load_raw()
        if not items:
            return {}

        vp_entries: list[tuple[str, np.ndarray]] = []
        for item in items:
            vec = np.asarray(item.get("embedding", []), dtype=np.float32)
            if vec.size > 0 and float(np.linalg.norm(vec)) > 1e-6:
                vp_entries.append((str(item["name"]), vec))
        if not vp_entries:
            return {}

        candidates: list[tuple[float, int, str]] = []
        for cid, cent in cluster_centroids.items():
            eff_thresh = (
                float(threshold)
                if threshold is not None
                else _default_vp_threshold(int(cent.size), for_cluster=True)
            )
            for vp_name, vp_vec in vp_entries:
                if vp_vec.size != cent.size:
                    continue
                score = cosine_similarity(cent, vp_vec)
                if score >= eff_thresh:
                    candidates.append((score, cid, vp_name))

        candidates.sort(key=lambda x: x[0], reverse=True)
        matched: dict[int, tuple[str, float]] = {}
        used_names: set[str] = set()
        for score, cid, vp_name in candidates:
            if cid in matched or vp_name in used_names:
                continue
            matched[cid] = (vp_name, score)
            used_names.add(vp_name)
        return matched

    def rank_matches(self, emb: np.ndarray | None = None) -> list[dict[str, Any]]:
        """Return all saved voiceprints ranked by cosine similarity to `emb` (or recency if no emb)."""
        items = self._load_raw()
        has_valid_emb = emb is not None and emb.size > 0 and float(np.linalg.norm(emb)) > 1e-6
        emb_dim = int(emb.size) if (has_valid_emb and emb is not None) else 0
        high_thresh = _high_match_threshold(emb_dim) if emb_dim else CAMPP_HIGH_MATCH_THRESHOLD

        ranked: list[dict[str, Any]] = []
        for item in items:
            vec = np.asarray(item.get("embedding", []), dtype=np.float32)
            vp_dim = int(vec.size)
            vp_model = str(item.get("model") or _model_name_for_dim(vp_dim))
            sim: float | None = None
            compatible = True
            if has_valid_emb and emb is not None:
                if vp_dim == emb_dim and float(np.linalg.norm(vec)) > 1e-6:
                    sim = round(max(0.0, min(1.0, float(cosine_similarity(emb, vec)))), 4)
                else:
                    compatible = False
            ranked.append(
                {
                    "id": item["id"],
                    "name": item["name"],
                    "samplesCount": int(item.get("samplesCount", 1)),
                    "updatedAt": item.get("updatedAt", ""),
                    "model": vp_model,
                    "compatible": compatible,
                    "similarity": sim,
                    "isHighMatch": bool(sim is not None and sim >= high_thresh),
                }
            )
        if has_valid_emb:
            ranked.sort(
                key=lambda x: (x["similarity"] is not None, x["similarity"] or 0.0, str(x.get("updatedAt") or "")),
                reverse=True,
            )
        else:
            ranked.sort(key=lambda x: str(x.get("updatedAt") or ""), reverse=True)
        return ranked

    def upsert_voiceprint(
        self, name: str, embedding: list[float], updated_at: str = ""
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("说话人名称不能为空")
        vec = np.asarray(embedding, dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm > 1e-8:
            vec = vec / norm
        model_name = _model_name_for_dim(int(vec.size))

        items = self._load_raw()
        for item in items:
            if item["name"] == clean_name:
                old_vec = np.asarray(item["embedding"], dtype=np.float32)
                count = int(item.get("samplesCount", 1))
                if old_vec.size == vec.size:
                    merged = (old_vec * count + vec) / (count + 1)
                    merged_norm = float(np.linalg.norm(merged))
                    if merged_norm > 1e-8:
                        merged = merged / merged_norm
                    item["embedding"] = [round(float(x), 6) for x in merged]
                    item["samplesCount"] = count + 1
                else:
                    # Seamless upgrade when migrating legacy MFCC (74-dim) -> CAM++ (192-dim)
                    item["embedding"] = [round(float(x), 6) for x in vec]
                    item["samplesCount"] = 1
                item["model"] = model_name
                item["updatedAt"] = updated_at
                self._save_raw(items)
                return {
                    "id": item["id"],
                    "name": item["name"],
                    "samplesCount": item["samplesCount"],
                    "updatedAt": item["updatedAt"],
                    "model": model_name,
                }

        new_item = {
            "id": str(uuid.uuid4())[:8],
            "name": clean_name,
            "samplesCount": 1,
            "updatedAt": updated_at,
            "model": model_name,
            "embedding": [round(float(x), 6) for x in vec],
        }
        items.append(new_item)
        self._save_raw(items)
        return {
            "id": new_item["id"],
            "name": new_item["name"],
            "samplesCount": 1,
            "updatedAt": updated_at,
            "model": model_name,
        }

    def delete_voiceprint(self, speaker_id: str) -> bool:
        items = self._load_raw()
        kept = [item for item in items if item.get("id") != speaker_id]
        if len(kept) == len(items):
            return False
        self._save_raw(kept)
        return True


def _speaker_label(index: int, prefix: str = "参会人") -> str:
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    suffix = letters[index] if index < len(letters) else str(index + 1)
    return f"{prefix} {suffix}"


def _compute_centroids(embeddings: np.ndarray, labels: np.ndarray) -> dict[int, np.ndarray]:
    centroids: dict[int, np.ndarray] = {}
    for cid in sorted(set(int(x) for x in labels)):
        idx = np.where(labels == cid)[0]
        if idx.size == 0:
            continue
        mean_v = np.mean(embeddings[idx].astype(np.float64), axis=0)
        norm = float(np.linalg.norm(mean_v))
        if norm > 1e-8:
            mean_v = mean_v / norm
        centroids[cid] = mean_v.astype(np.float32)
    return centroids


def _refine_campp_clusters(
    embeddings: np.ndarray,
    labels: np.ndarray,
    anchor_durations: list[float] | None = None,
) -> np.ndarray:
    """
    Post-process CAM++ clusters:
    1. Merge pairs of clusters whose centroids are very close (>= 0.72, same speaker in different tone).
    2. Absorb noisy singleton outliers into nearest real cluster when total anchors >= 6.
    """
    refined = labels.astype(int).copy()
    n = embeddings.shape[0]

    # Step 1: Merge overly close cluster centroids (same person speaking louder/softer)
    while True:
        centroids = _compute_centroids(embeddings, refined)
        cids = list(centroids.keys())
        if len(cids) <= 1:
            break
        best_sim = -1.0
        best_pair: tuple[int, int] | None = None
        for i in range(len(cids)):
            for j in range(i + 1, len(cids)):
                sim = cosine_similarity(centroids[cids[i]], centroids[cids[j]])
                if sim > best_sim:
                    best_sim = sim
                    best_pair = (cids[i], cids[j])
        if best_pair is not None and best_sim >= CAMPP_CENTROID_MERGE_THRESHOLD:
            keep, drop = best_pair
            refined[refined == drop] = keep
        else:
            break

    # Step 2: Absorb noisy singleton clusters when enough anchors exist
    if n >= 6:
        counts = {c: int(np.sum(refined == c)) for c in set(int(x) for x in refined)}
        real_clusters = [c for c, cnt in counts.items() if cnt >= 2]
        if real_clusters:
            centroids = _compute_centroids(embeddings, refined)
            for c, cnt in counts.items():
                if cnt >= 2:
                    continue
                single_idx = np.where(refined == c)[0]
                for si in single_idx:
                    best_c = max(
                        real_clusters,
                        key=lambda rc: cosine_similarity(embeddings[si], centroids[rc]),
                    )
                    best_s = cosine_similarity(embeddings[si], centroids[best_c])
                    seg_dur = anchor_durations[si] if anchor_durations and si < len(anchor_durations) else 2.0
                    # A single brief utterance (< 3.5s) is almost always noise/laughter/crosstalk;
                    # only preserve a singleton cluster if it is both long (>= 3.5s) and very distinct (< 0.22).
                    if best_s >= 0.22 or seg_dur < 3.5:
                        refined[si] = best_c

    return refined


def _choose_cluster_count_campp(
    embeddings: np.ndarray,
    expected_speakers: int | None,
    anchor_durations: list[float] | None = None,
) -> np.ndarray:
    n = embeddings.shape[0]
    if n <= 1:
        return np.zeros(n, dtype=int)

    emb64 = np.asarray(embeddings, dtype=np.float64)

    if expected_speakers is not None and expected_speakers >= 1:
        k = min(expected_speakers, n)
        if k == 1:
            return np.zeros(n, dtype=int)
        with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
            model = AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average")
            return model.fit_predict(emb64)

    # Check if all anchor segments clearly belong to a single speaker
    with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
        sims = np.clip(emb64 @ emb64.T, -1.0, 1.0)
    iu = np.triu_indices(n, k=1)
    pair_sims = sims[iu]
    if pair_sims.size > 0 and float(np.percentile(pair_sims, 10)) >= 0.45:
        return np.zeros(n, dtype=int)

    # Distance-threshold clustering calibrated on real Tencent Meeting CAM++ audio
    with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
        model = AgglomerativeClustering(
            n_clusters=None,
            distance_threshold=CAMPP_CLUSTER_DISTANCE_THRESHOLD,
            metric="cosine",
            linkage="average",
        )
        labels = model.fit_predict(emb64)
    labels = _refine_campp_clusters(embeddings, labels, anchor_durations=anchor_durations)

    # Cap pathological over-splitting to max 8 speakers
    uniq = set(int(x) for x in labels)
    if len(uniq) > 8:
        with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
            capped = AgglomerativeClustering(n_clusters=8, metric="cosine", linkage="average")
            labels = capped.fit_predict(emb64)

    return labels


def _choose_cluster_count_mfcc(
    embeddings: np.ndarray, expected_speakers: int | None
) -> np.ndarray:
    n = embeddings.shape[0]
    if n <= 1:
        return np.zeros(n, dtype=int)

    emb64 = np.asarray(embeddings, dtype=np.float64)

    if expected_speakers is not None and expected_speakers >= 1:
        k = min(expected_speakers, n)
        if k == 1:
            return np.zeros(n, dtype=int)
        model = AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average")
        return model.fit_predict(emb64)

    max_k = min(6, n)
    if max_k == 1:
        return np.zeros(n, dtype=int)

    sims = np.clip(emb64 @ emb64.T, -1.0, 1.0)
    min_sim = float(np.min(sims))
    if min_sim >= 0.88:
        return np.zeros(n, dtype=int)

    best_score = -1.0
    best_labels = np.zeros(n, dtype=int)

    for k in range(2, max_k + 1):
        if k >= n:
            break
        model = AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average")
        labels = model.fit_predict(emb64)
        if len(set(labels)) < 2:
            continue
        score = float(silhouette_score(emb64, labels, metric="cosine"))
        if score > best_score:
            best_score = score
            best_labels = labels

    if best_score < 0.12:
        dist_model = AgglomerativeClustering(
            n_clusters=None,
            distance_threshold=0.14,
            metric="cosine",
            linkage="average",
        )
        labels = dist_model.fit_predict(emb64)
        if len(set(labels)) >= 2:
            return labels
        return best_labels if best_score > 0.0 else np.zeros(n, dtype=int)

    return best_labels


def assign_remote_speakers(
    samples: np.ndarray,
    segments: list[dict[str, Any]],
    sr: int = SAMPLE_RATE,
    expected_speakers: int | None = None,
    label_prefix: str = "参会人",
    voiceprint_store: VoiceprintStore | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[float]]]:
    """
    Assign speaker labels to segments from a mixed remote/system audio track:
    1. Extracts deep 192-dim 3D-Speaker CAM++ embeddings (or 74-dim MFCC fallback).
    2. Clusters clean anchor segments (>= 1.2s) globally so distinct speakers separate cleanly.
    3. Attaches shorter utterances (0.35s..1.2s) to the closest cluster centroid with mild
       temporal continuity to prevent flip-flopping on short backchannels ("嗯/哦/好的").
    4. Matches cluster centroids 1-to-1 against saved team voiceprints so two distinct people
       never collapse onto the same saved name.
    Returns (labeled_segments, speaker_embeddings_map).
    """
    if not segments:
        return [], {}

    store = voiceprint_store or VoiceprintStore()
    campp_sess = _get_campp_session(auto_download=True)
    use_campp = campp_sess is not None
    emb_dim = CAMPP_EMBEDDING_DIM if use_campp else MFCC_EMBEDDING_DIM

    seg_embeddings: list[np.ndarray] = []
    seg_durations: list[float] = []
    valid_flags: list[bool] = []

    for seg in segments:
        start_s = float(seg["start"])
        end_s = float(seg["end"])
        dur = max(0.0, end_s - start_s)
        seg_durations.append(dur)

        s_idx = max(0, int(start_s * sr))
        e_idx = min(samples.size, int(end_s * sr))
        chunk = samples[s_idx:e_idx]
        if chunk.size >= int(sr * 0.35):
            if use_campp:
                emb = _extract_campp_embedding(chunk, sr=sr, session=campp_sess)
            else:
                emb = _extract_mfcc_embedding(chunk, sr=sr)
            if emb is not None and float(np.linalg.norm(emb)) > 1e-6:
                seg_embeddings.append(emb)
                valid_flags.append(True)
                continue
        seg_embeddings.append(np.zeros(emb_dim, dtype=np.float32))
        valid_flags.append(False)

    valid_indices = [i for i, ok in enumerate(valid_flags) if ok]
    if not valid_indices:
        fallback = _speaker_label(0, prefix=label_prefix)
        return [{**seg, "speaker": fallback} for seg in segments], {}

    # Anchor segments (>= 1.5s for CAM++) form clean, low-noise clusters; fall back gracefully if scarce
    if use_campp:
        min_req = max(4, expected_speakers or 2)
        anchor_indices = [i for i in valid_indices if seg_durations[i] >= 1.5]
        if len(anchor_indices) < min_req:
            anchor_indices = [i for i in valid_indices if seg_durations[i] >= 1.0]
        if len(anchor_indices) < max(2, expected_speakers or 2):
            anchor_indices = list(valid_indices)
    else:
        anchor_indices = list(valid_indices)

    anchor_mat = np.vstack([seg_embeddings[i] for i in anchor_indices])
    anchor_durs = [seg_durations[i] for i in anchor_indices]
    if use_campp:
        anchor_labels = _choose_cluster_count_campp(anchor_mat, expected_speakers, anchor_durations=anchor_durs)
    else:
        anchor_labels = _choose_cluster_count_mfcc(anchor_mat, expected_speakers)

    seg_cluster_ids: list[int | None] = [None] * len(segments)
    for pos, seg_idx in enumerate(anchor_indices):
        seg_cluster_ids[seg_idx] = int(anchor_labels[pos])

    cluster_centroids = _compute_centroids(anchor_mat, anchor_labels)

    # Assign shorter valid segments (0.35s..1.2s) to nearest cluster centroid with mild temporal bias
    short_valid = [i for i in valid_indices if seg_cluster_ids[i] is None]
    for idx in short_valid:
        emb = seg_embeddings[idx]
        prev_cid: int | None = None
        for back in range(idx - 1, -1, -1):
            if seg_cluster_ids[back] is not None:
                prev_cid = seg_cluster_ids[back]
                break
        best_cid = None
        best_score = -1e9
        for cid, cent in cluster_centroids.items():
            score = cosine_similarity(emb, cent)
            if prev_cid is not None and cid == prev_cid:
                score += 0.05
            if score > best_score:
                best_score = score
                best_cid = cid
        seg_cluster_ids[idx] = best_cid

    # Recompute cluster centroids using anchor segments (falling back to all cluster members)
    final_centroids: dict[int, np.ndarray] = {}
    for cid in sorted(set(c for c in seg_cluster_ids if c is not None)):
        anchor_vecs = [seg_embeddings[i] for i in anchor_indices if seg_cluster_ids[i] == cid]
        vecs = anchor_vecs or [seg_embeddings[i] for i in valid_indices if seg_cluster_ids[i] == cid]
        mean_v = np.mean(np.vstack(vecs).astype(np.float64), axis=0)
        norm = float(np.linalg.norm(mean_v))
        if norm > 1e-8:
            mean_v = mean_v / norm
        final_centroids[cid] = mean_v.astype(np.float32)

    # Strict 1-to-1 voiceprint matching against saved team library
    vp_matches = store.match_clusters_one_to_one(final_centroids)

    # Map each cluster ID to either matched voiceprint name or sequential "参会人 A/B/C"
    cluster_to_name: dict[int, str] = {}
    used_names: set[str] = {name for name, _ in vp_matches.values()}
    next_unknown_idx = 0
    for idx in range(len(segments)):
        cid = seg_cluster_ids[idx]
        if cid is None or cid in cluster_to_name:
            continue
        if cid in vp_matches:
            cluster_to_name[cid] = vp_matches[cid][0]
        else:
            while True:
                cand = _speaker_label(next_unknown_idx, prefix=label_prefix)
                next_unknown_idx += 1
                if cand not in used_names:
                    cluster_to_name[cid] = cand
                    used_names.add(cand)
                    break

    assigned_names: list[str | None] = [
        cluster_to_name[c] if (c is not None and c in cluster_to_name) else None
        for c in seg_cluster_ids
    ]

    # Fill any tiny (<0.35s) segments by nearest valid neighbor
    fallback_name = _speaker_label(0, prefix=label_prefix)
    for idx in range(len(segments)):
        if assigned_names[idx] is None:
            neighbor = None
            for offset in range(1, len(segments)):
                if idx - offset >= 0 and assigned_names[idx - offset] is not None:
                    neighbor = assigned_names[idx - offset]
                    break
                if idx + offset < len(segments) and assigned_names[idx + offset] is not None:
                    neighbor = assigned_names[idx + offset]
                    break
            assigned_names[idx] = neighbor or fallback_name

    # Build final segments and per-speaker normalized embeddings map
    speaker_vecs: dict[str, list[np.ndarray]] = {}
    labeled_segments: list[dict[str, Any]] = []
    for idx, seg in enumerate(segments):
        speaker = assigned_names[idx] or fallback_name
        if valid_flags[idx]:
            speaker_vecs.setdefault(speaker, []).append(seg_embeddings[idx])
        labeled_segments.append({**seg, "speaker": speaker})

    speaker_embeddings_map: dict[str, list[float]] = {}
    for cid, spk_name in cluster_to_name.items():
        if cid in final_centroids:
            speaker_embeddings_map[spk_name] = [round(float(x), 6) for x in final_centroids[cid]]
    for spk, vecs in speaker_vecs.items():
        if spk not in speaker_embeddings_map:
            mean_v = np.mean(np.vstack(vecs).astype(np.float64), axis=0)
            norm = float(np.linalg.norm(mean_v))
            if norm > 1e-8:
                mean_v = mean_v / norm
            speaker_embeddings_map[spk] = [round(float(x), 6) for x in mean_v]

    return labeled_segments, speaker_embeddings_map
