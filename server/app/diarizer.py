"""Speaker acoustic embedding extraction, clustering diarization, and persistent voiceprint store."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

import numpy as np
from scipy.fftpack import dct
from sklearn.cluster import AgglomerativeClustering
from sklearn.metrics import silhouette_score

from .audio_utils import SAMPLE_RATE

APP_SUPPORT_DIR = Path(
    os.environ.get(
        "MEETING_SCRIBE_DATA_DIR",
        str(Path.home() / "Library" / "Application Support" / "MeetingScribe"),
    )
)
DEFAULT_VOICEPRINT_PATH = APP_SUPPORT_DIR / "voiceprints.json"
LEGACY_VOICEPRINT_PATH = Path(__file__).resolve().parent.parent / "data" / "voiceprints.json"


def _hz_to_mel(hz: np.ndarray | float) -> np.ndarray | float:
    return 2595.0 * np.log10(1.0 + np.asarray(hz) / 700.0)


def _mel_to_hz(mel: np.ndarray | float) -> np.ndarray | float:
    return 700.0 * (10.0 ** (np.asarray(mel) / 2595.0) - 1.0)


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


def extract_speaker_embedding(samples: np.ndarray, sr: int = SAMPLE_RATE) -> np.ndarray:
    """
    Extract an L2-normalized acoustic speaker embedding combining:
    - 20 MFCC mean + std + delta mean (vocal tract / timbre)
    - Log-Mel band statistics (spectral envelope)
    - Pitch (F0) quantiles + spectral centroid (gender/register & brightness)
    """
    if samples.size < int(sr * 0.2):
        return np.zeros(74, dtype=np.float32)

    # Pre-emphasis
    emphasized = np.append(samples[0], samples[1:] - 0.97 * samples[:-1]).astype(np.float32)
    frame_len = int(0.025 * sr)  # 400 samples @ 16kHz
    hop_len = int(0.010 * sr)    # 160 samples @ 16kHz
    n_fft = 512

    if emphasized.size < frame_len:
        emphasized = np.pad(emphasized, (0, frame_len - emphasized.size))

    n_frames = 1 + (emphasized.size - frame_len) // hop_len
    indices = np.arange(frame_len)[None, :] + np.arange(n_frames)[:, None] * hop_len
    frames = emphasized[indices]

    # Voice activity mask at frame level so silence gaps don't dilute timbre
    frame_rms = np.sqrt(np.mean(frames**2, axis=1))
    thresh = max(0.004, float(np.percentile(frame_rms, 30)) * 1.1)
    active_mask = frame_rms >= thresh
    if np.sum(active_mask) >= 5:
        active_frames = frames[active_mask]
    else:
        active_frames = frames

    windowed = active_frames * np.hamming(frame_len)[None, :]
    mag_spec = np.abs(np.fft.rfft(windowed, n=n_fft))
    pow_spec = (1.0 / n_fft) * (mag_spec**2)

    fbank = _build_mel_filterbank(sr, n_fft, n_mels=40)
    mel_energy = np.dot(pow_spec, fbank.T)
    mel_energy = np.where(mel_energy <= 1e-10, 1e-10, mel_energy)
    log_mel = np.log(mel_energy)

    mfcc = dct(log_mel, type=2, axis=1, norm="ortho")[:, 1:21]  # skip c0 energy
    mfcc_mean = np.mean(mfcc, axis=0)
    mfcc_std = np.std(mfcc, axis=0)

    if mfcc.shape[0] > 1:
        delta = np.diff(mfcc, axis=0)
        delta_mean = np.mean(np.abs(delta), axis=0)
    else:
        delta_mean = np.zeros(20, dtype=np.float32)

    # Compact spectral envelope summary (8 coarse mel groups)
    coarse_mel = np.mean(log_mel.reshape(log_mel.shape[0], 8, 5), axis=2)
    coarse_mel_mean = np.mean(coarse_mel, axis=0)
    coarse_mel_mean = coarse_mel_mean - np.mean(coarse_mel_mean)

    # Pitch F0 stats over sampled active frames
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

    # Spectral centroid (normalized)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    spec_sum = np.sum(mag_spec, axis=1) + 1e-8
    centroids = np.sum(mag_spec * freqs[None, :], axis=1) / spec_sum
    centroid_mean = float(np.mean(centroids)) / (sr / 2.0)
    centroid_std = float(np.std(centroids)) / (sr / 2.0)

    # Weight pitch & spectral brightness strongly alongside MFCC timbre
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


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-8 or nb < 1e-8:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


class VoiceprintStore:
    """Persistent JSON-backed team voiceprint library."""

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
        self.path.write_text(
            json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def list_voiceprints(self) -> list[dict[str, Any]]:
        items = self._load_raw()
        return [
            {
                "id": item["id"],
                "name": item["name"],
                "samplesCount": int(item.get("samplesCount", 1)),
                "updatedAt": item.get("updatedAt", ""),
                "embeddingDim": len(item.get("embedding", [])),
            }
            for item in items
        ]

    def match_embedding(
        self, emb: np.ndarray, threshold: float = 0.88
    ) -> tuple[str | None, float]:
        items = self._load_raw()
        best_name: str | None = None
        best_score = -1.0
        for item in items:
            vec = np.asarray(item.get("embedding", []), dtype=np.float32)
            if vec.size != emb.size:
                continue
            score = cosine_similarity(emb, vec)
            if score > best_score:
                best_score = score
                best_name = str(item["name"])
        if best_name and best_score >= threshold:
            return best_name, best_score
        return None, best_score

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
                    item["embedding"] = [round(float(x), 6) for x in vec]
                    item["samplesCount"] = 1
                item["updatedAt"] = updated_at
                self._save_raw(items)
                return {
                    "id": item["id"],
                    "name": item["name"],
                    "samplesCount": item["samplesCount"],
                    "updatedAt": item["updatedAt"],
                }

        new_item = {
            "id": str(uuid.uuid4())[:8],
            "name": clean_name,
            "samplesCount": 1,
            "updatedAt": updated_at,
            "embedding": [round(float(x), 6) for x in vec],
        }
        items.append(new_item)
        self._save_raw(items)
        return {
            "id": new_item["id"],
            "name": new_item["name"],
            "samplesCount": 1,
            "updatedAt": updated_at,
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


def _choose_cluster_count(
    embeddings: np.ndarray, expected_speakers: int | None
) -> np.ndarray:
    n = embeddings.shape[0]
    if n <= 1:
        return np.zeros(n, dtype=int)

    if expected_speakers is not None and expected_speakers >= 1:
        k = min(expected_speakers, n)
        if k == 1:
            return np.zeros(n, dtype=int)
        model = AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average")
        return model.fit_predict(embeddings)

    # Auto-estimate speaker count (1..6) using cosine threshold + silhouette score
    max_k = min(6, n)
    if max_k == 1:
        return np.zeros(n, dtype=int)

    # Check if all segments are very close to each other -> single speaker
    sims = np.dot(embeddings, embeddings.T)
    min_sim = float(np.min(sims))
    if min_sim >= 0.88:
        return np.zeros(n, dtype=int)

    best_k = 2
    best_score = -1.0
    best_labels = np.zeros(n, dtype=int)

    for k in range(2, max_k + 1):
        if k >= n:
            break
        model = AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average")
        labels = model.fit_predict(embeddings)
        if len(set(labels)) < 2:
            continue
        score = float(silhouette_score(embeddings, labels, metric="cosine"))
        if score > best_score:
            best_score = score
            best_k = k
            best_labels = labels

    # If silhouette separation is weak, try distance-threshold clustering
    if best_score < 0.12:
        dist_model = AgglomerativeClustering(
            n_clusters=None,
            distance_threshold=0.14,
            metric="cosine",
            linkage="average",
        )
        labels = dist_model.fit_predict(embeddings)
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
    Assign speaker labels to segments from a mixed remote/system audio track.
    1. Matches segments against saved team voiceprints if available.
    2. Clusters remaining segments using acoustic embeddings.
    Returns (labeled_segments, speaker_embeddings_map).
    """
    if not segments:
        return [], {}

    store = voiceprint_store or VoiceprintStore()
    seg_embeddings: list[np.ndarray] = []
    valid_flags: list[bool] = []

    for seg in segments:
        s_idx = max(0, int(float(seg["start"]) * sr))
        e_idx = min(samples.size, int(float(seg["end"]) * sr))
        chunk = samples[s_idx:e_idx]
        if chunk.size >= int(sr * 0.35):
            emb = extract_speaker_embedding(chunk, sr=sr)
            seg_embeddings.append(emb)
            valid_flags.append(float(np.linalg.norm(emb)) > 1e-6)
        else:
            seg_embeddings.append(np.zeros(74, dtype=np.float32))
            valid_flags.append(False)

    assigned_names: list[str | None] = [None] * len(segments)
    unknown_indices: list[int] = []

    for idx, is_valid in enumerate(valid_flags):
        if is_valid:
            matched_name, _score = store.match_embedding(seg_embeddings[idx])
            if matched_name:
                assigned_names[idx] = matched_name
                continue
        if is_valid:
            unknown_indices.append(idx)

    if unknown_indices:
        emb_matrix = np.vstack([seg_embeddings[i] for i in unknown_indices])
        raw_labels = _choose_cluster_count(emb_matrix, expected_speakers)

        # Order cluster labels sequentially by first appearance
        cluster_to_name: dict[int, str] = {}
        next_idx = 0
        for pos, seg_idx in enumerate(unknown_indices):
            cid = int(raw_labels[pos])
            if cid not in cluster_to_name:
                cluster_to_name[cid] = _speaker_label(next_idx, prefix=label_prefix)
                next_idx += 1
            assigned_names[seg_idx] = cluster_to_name[cid]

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

    # Compute mean embedding per assigned speaker for voiceprint registration
    speaker_vecs: dict[str, list[np.ndarray]] = {}
    labeled_segments: list[dict[str, Any]] = []
    for idx, seg in enumerate(segments):
        speaker = assigned_names[idx] or fallback_name
        if valid_flags[idx]:
            speaker_vecs.setdefault(speaker, []).append(seg_embeddings[idx])
        labeled_segments.append(
            {
                **seg,
                "speaker": speaker,
            }
        )

    speaker_embeddings_map: dict[str, list[float]] = {}
    for spk, vecs in speaker_vecs.items():
        mean_vec = np.mean(np.vstack(vecs), axis=0)
        norm = float(np.linalg.norm(mean_vec))
        if norm > 1e-8:
            mean_vec = mean_vec / norm
        speaker_embeddings_map[spk] = [round(float(x), 6) for x in mean_vec]

    return labeled_segments, speaker_embeddings_map
