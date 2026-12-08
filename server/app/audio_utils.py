"""Audio standardization, channel splitting, VAD energy check, and echo suppression."""

from __future__ import annotations

import os
import shutil
import subprocess
import wave
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import numpy as np

SAMPLE_RATE = 16000


def _ensure_ffmpeg() -> str:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return ffmpeg
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError("未找到 ffmpeg，请先通过 brew install ffmpeg 安装。")


def _run_ffmpeg(args: list[str]) -> None:
    ffmpeg = _ensure_ffmpeg()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 处理音频失败: {proc.stderr.strip() or proc.stdout.strip()}")


def convert_to_wav16k_mono(input_path: str | Path, output_path: str | Path) -> Path:
    """Convert any browser/recorded audio container to 16kHz 16-bit mono WAV."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            "-y",
            "-i",
            str(input_path),
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-vn",
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            str(out),
        ]
    )
    return out


def probe_audio_channels(input_path: str | Path) -> int:
    """Return number of audio channels via ffprobe, fallback to 1."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 1
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=channels",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(input_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return 1
    try:
        return max(1, int(proc.stdout.strip().splitlines()[0]))
    except (ValueError, IndexError):
        return 1


def split_stereo_to_mono_wavs(
    input_path: str | Path, left_out: str | Path, right_out: str | Path
) -> tuple[Path, Path]:
    """Split a stereo recording into left (mic) and right (remote) 16kHz mono WAVs."""
    left_path = Path(left_out)
    right_path = Path(right_out)
    left_path.parent.mkdir(parents=True, exist_ok=True)
    right_path.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            "-y",
            "-i",
            str(input_path),
            "-filter_complex",
            "channelsplit=channel_layout=stereo[FL][FR]",
            "-map",
            "[FL]",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(left_path),
            "-map",
            "[FR]",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(right_path),
        ]
    )
    return left_path, right_path


def load_wav_float32(wav_path: str | Path) -> tuple[np.ndarray, int]:
    """Load a mono 16-bit PCM WAV file into a float32 array in [-1.0, 1.0]."""
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sampwidth != 2:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")
    if n_frames == 0:
        return np.zeros(0, dtype=np.float32), sr

    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data, sr


def write_wav_float32(wav_path: str | Path, samples: np.ndarray, sr: int = SAMPLE_RATE) -> Path:
    """Write float32 samples in [-1, 1] as 16-bit mono WAV."""
    out = Path(wav_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(out), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return out


def detect_speech_activity(
    samples: np.ndarray,
    sr: int = SAMPLE_RATE,
    frame_ms: int = 30,
    rms_threshold: float = 0.006,
) -> bool:
    """Return True if audio contains meaningful sustained speech energy above noise floor."""
    if samples.size == 0:
        return False
    frame_len = max(1, int(sr * frame_ms / 1000))
    usable = (samples.size // frame_len) * frame_len
    if usable == 0:
        return float(np.sqrt(np.mean(samples**2))) >= rms_threshold
    frames = samples[:usable].reshape(-1, frame_len)
    frame_rms = np.sqrt(np.mean(frames**2, axis=1))
    noise_floor = min(float(np.percentile(frame_rms, 25)), 0.006)
    adaptive_thresh = max(rms_threshold, noise_floor * 2.2)
    active_mask = frame_rms >= adaptive_thresh
    active_frames = int(np.sum(active_mask))
    if active_frames < 5:
        return False
    # Require at least 3 consecutive active frames (~90ms) to reject isolated clicks/taps
    max_run = 0
    cur_run = 0
    for flag in active_mask:
        if flag:
            cur_run += 1
            if cur_run > max_run:
                max_run = cur_run
        else:
            cur_run = 0
    return max_run >= 3 or (active_frames >= 8 and float(np.max(frame_rms)) >= adaptive_thresh * 2.0)


def extract_speech_regions(
    samples: np.ndarray,
    sr: int = SAMPLE_RATE,
    frame_ms: int = 30,
    rms_threshold: float = 0.006,
    min_speech_sec: float = 0.15,
    pad_sec: float = 0.35,
    merge_gap_sec: float = 1.2,
    max_chunk_sec: float = 45.0,
) -> list[tuple[float, float]]:
    """
    Extract active speech intervals [(start_sec, end_sec), ...] using adaptive energy VAD.
    Skips long silent sections (dramatically accelerating Whisper and preventing hallucinations)
    and splits overly long monologues at lowest-energy pause points <= max_chunk_sec.
    """
    if samples.size == 0:
        return []
    total_dur = samples.size / float(max(1, sr))
    frame_len = max(1, int(sr * frame_ms / 1000))
    n_frames = samples.size // frame_len
    if n_frames == 0:
        rms = float(np.sqrt(np.mean(samples**2)))
        return [(0.0, total_dur)] if rms >= rms_threshold else []

    frames = samples[: n_frames * frame_len].reshape(-1, frame_len)
    frame_rms = np.sqrt(np.mean(frames**2, axis=1))
    noise_floor = min(float(np.percentile(frame_rms, 25)), 0.006)
    adaptive_thresh = max(rms_threshold, noise_floor * 2.2)
    active = frame_rms >= adaptive_thresh

    frame_sec = frame_ms / 1000.0
    raw_runs: list[tuple[float, float]] = []
    in_run = False
    run_start = 0
    for idx, flag in enumerate(active):
        if flag and not in_run:
            in_run = True
            run_start = idx
        elif not flag and in_run:
            in_run = False
            run_len = idx - run_start
            run_dur = run_len * frame_sec
            run_peak = float(np.max(frame_rms[run_start:idx]))
            if run_dur >= min_speech_sec or (run_len >= 3 and run_peak >= adaptive_thresh * 2.0):
                raw_runs.append((run_start * frame_sec, idx * frame_sec))
    if in_run:
        run_len = n_frames - run_start
        run_dur = run_len * frame_sec
        run_peak = float(np.max(frame_rms[run_start:n_frames]))
        if run_dur >= min_speech_sec or (run_len >= 3 and run_peak >= adaptive_thresh * 2.0):
            raw_runs.append((run_start * frame_sec, total_dur))

    if not raw_runs:
        return []

    # Pad each run and merge close segments while keeping chunks <= max_chunk_sec
    padded = [(max(0.0, s - pad_sec), min(total_dur, e + pad_sec)) for s, e in raw_runs]
    merged: list[tuple[float, float]] = [padded[0]]
    for s, e in padded[1:]:
        prev_s, prev_e = merged[-1]
        if s - prev_e <= merge_gap_sec and (e - prev_s) <= max_chunk_sec:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))

    # Split any continuous interval longer than max_chunk_sec at its quietest frame
    final_regions: list[tuple[float, float]] = []
    for s, e in merged:
        cur_s = s
        while e - cur_s > max_chunk_sec:
            search_start = int((cur_s + max_chunk_sec * 0.65) / frame_sec)
            search_end = min(n_frames, int((cur_s + max_chunk_sec) / frame_sec))
            if search_end > search_start:
                quiet_rel = int(np.argmin(frame_rms[search_start:search_end]))
                split_t = (search_start + quiet_rel) * frame_sec
            else:
                split_t = cur_s + max_chunk_sec
            split_t = max(cur_s + 5.0, min(e - 0.5, split_t))
            final_regions.append((round(cur_s, 3), round(split_t, 3)))
            cur_s = split_t
        if e - cur_s >= 0.08:
            final_regions.append((round(cur_s, 3), round(e, 3)))

    return final_regions


def segment_rms(samples: np.ndarray, start: float, end: float, sr: int = SAMPLE_RATE) -> float:
    """Compute RMS energy for a [start, end] time range in seconds."""
    if samples.size == 0 or end <= start:
        return 0.0
    s_idx = max(0, int(start * sr))
    e_idx = min(samples.size, int(end * sr))
    if e_idx <= s_idx:
        return 0.0
    chunk = samples[s_idx:e_idx]
    return float(np.sqrt(np.mean(chunk**2)))


def _normalize_text(text: str) -> str:
    return "".join(ch for ch in text.strip().lower() if ch.isalnum())


def _overlap_ratio(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    inter = max(0.0, min(a_end, b_end) - max(a_start, b_start))
    if inter <= 0.0:
        return 0.0
    a_dur = max(0.05, a_end - a_start)
    return inter / a_dur


def filter_echo_segments(
    mic_segments: list[dict[str, Any]],
    remote_segments: list[dict[str, Any]],
    mic_samples: np.ndarray,
    remote_samples: np.ndarray,
    sr: int = SAMPLE_RATE,
) -> tuple[list[dict[str, Any]], int]:
    """
    Suppress speaker bleed / acoustic echo when user does not wear headphones.
    Drops mic segments that overlap remote segments with matching text or much higher remote energy.
    Returns (filtered_mic_segments, dropped_count).
    """
    if not mic_segments or not remote_segments:
        return mic_segments, 0

    kept: list[dict[str, Any]] = []
    dropped = 0

    for m in mic_segments:
        m_start = float(m["start"])
        m_end = float(m["end"])
        m_norm = _normalize_text(str(m.get("text", "")))
        m_rms = segment_rms(mic_samples, m_start, m_end, sr)

        is_echo = False
        for r in remote_segments:
            r_start = float(r["start"])
            r_end = float(r["end"])
            # Allow +/- 0.8s slack for acoustic playback + AEC latency
            ov = _overlap_ratio(m_start, m_end, r_start - 0.8, r_end + 0.8)
            if ov < 0.35:
                continue

            r_norm = _normalize_text(str(r.get("text", "")))
            if not m_norm or not r_norm:
                continue

            text_sim = SequenceMatcher(None, m_norm, r_norm).ratio()
            r_rms = segment_rms(remote_samples, max(0.0, r_start - 0.2), r_end + 0.2, sr)

            # Case 1: Nearly identical text spoken at the same time, and remote isn't tiny
            if text_sim >= 0.72 and r_rms >= m_rms * 0.45:
                is_echo = True
                break
            # Case 2: Moderate text similarity + remote acoustic energy clearly dominates mic bleed
            if text_sim >= 0.45 and r_rms > m_rms * 1.4:
                is_echo = True
                break

        if is_echo:
            dropped += 1
        else:
            kept.append(m)

    return kept, dropped
