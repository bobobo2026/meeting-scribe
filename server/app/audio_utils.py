"""Audio standardization, channel splitting, VAD energy check, and echo suppression."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import wave
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import numpy as np

SAMPLE_RATE = 16000


def _find_ffmpeg() -> str | None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return ffmpeg
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _find_afconvert() -> str | None:
    if os.path.isfile("/usr/bin/afconvert") and os.access("/usr/bin/afconvert", os.X_OK):
        return "/usr/bin/afconvert"
    return shutil.which("afconvert")


def _ensure_ffmpeg() -> str:
    ffmpeg = _find_ffmpeg()
    if ffmpeg:
        return ffmpeg
    raise RuntimeError("未找到 ffmpeg（且当前音频格式不支持 macOS 内置转换器），请转为 m4a/mp3/wav 或安装 ffmpeg。")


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


def _run_afconvert(input_path: str | Path, output_path: Path, channels: int) -> None:
    afconvert = _find_afconvert()
    if not afconvert:
        raise RuntimeError("未找到 ffmpeg 或 macOS 内置 afconvert 音频转换工具。")
    proc = subprocess.run(
        [
            afconvert,
            "-f",
            "WAVE",
            "-d",
            f"LEI16@{SAMPLE_RATE}",
            "-c",
            str(channels),
            str(input_path),
            str(output_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(
            f"macOS 内置音频转换器不支持该文件格式（如 .webm 需安装 ffmpeg）：{err}"
        )


def _decode_with_pyav(input_path: str | Path, channels: int = 1) -> tuple[np.ndarray, int]:
    """Cross-platform decode fallback using PyAV (bundled with faster-whisper on Windows)."""
    import av  # type: ignore[import-not-found]

    layout = "mono" if channels == 1 else "stereo"
    resampler = av.audio.resampler.AudioResampler(format="flt", layout=layout, rate=SAMPLE_RATE)
    chunks: list[np.ndarray] = []
    with av.open(str(input_path)) as container:
        audio_streams = [s for s in container.streams if s.type == "audio"]
        if not audio_streams:
            raise RuntimeError("文件中未包含音频轨道。")
        stream = audio_streams[0]
        for frame in container.decode(stream):
            for resampled in resampler.resample(frame):
                arr = resampled.to_ndarray()
                if arr.ndim == 2:
                    if channels == 1:
                        chunks.append(arr.mean(axis=0).astype(np.float32))
                    else:
                        chunks.append(arr.T.astype(np.float32))
                else:
                    chunks.append(arr.astype(np.float32))
        for resampled in resampler.resample(None):
            arr = resampled.to_ndarray()
            if arr.ndim == 2:
                chunks.append(arr.mean(axis=0).astype(np.float32) if channels == 1 else arr.T.astype(np.float32))
            else:
                chunks.append(arr.astype(np.float32))

    if not chunks:
        empty = np.zeros((0, channels), dtype=np.float32) if channels > 1 else np.zeros(0, dtype=np.float32)
        return empty, SAMPLE_RATE
    return np.concatenate(chunks, axis=0), SAMPLE_RATE


def convert_to_wav16k_mono(input_path: str | Path, output_path: str | Path) -> Path:
    """Convert any audio container to 16kHz 16-bit mono WAV (fast WAV copy, ffmpeg, macOS afconvert, or PyAV)."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Fast-path: already 16kHz 16-bit mono PCM WAV
    try:
        with wave.open(str(input_path), "rb") as wf:
            if wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == SAMPLE_RATE:
                if Path(input_path).resolve() != out.resolve():
                    shutil.copy2(input_path, out)
                return out
    except Exception:
        pass
    if _find_ffmpeg():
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
    if _find_afconvert():
        try:
            _run_afconvert(input_path, out, channels=1)
            return out
        except Exception:
            try:
                samples, sr = _decode_with_pyav(input_path, channels=1)
                write_wav_float32(out, samples, sr=sr)
                return out
            except Exception:
                raise
    try:
        samples, sr = _decode_with_pyav(input_path, channels=1)
        write_wav_float32(out, samples, sr=sr)
        return out
    except Exception as exc:
        raise RuntimeError(f"无法转换音频格式（请转为 WAV/MP3/M4A 或安装 ffmpeg）：{exc}") from exc


def probe_audio_channels(input_path: str | Path) -> int:
    """Return number of audio channels via ffprobe, WAV header, or macOS afinfo; fallback to 1."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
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
        if proc.returncode == 0:
            try:
                return max(1, int(proc.stdout.strip().splitlines()[0]))
            except (ValueError, IndexError):
                pass
    try:
        with wave.open(str(input_path), "rb") as wf:
            return max(1, int(wf.getnchannels()))
    except Exception:
        pass
    afinfo = "/usr/bin/afinfo" if os.path.isfile("/usr/bin/afinfo") else shutil.which("afinfo")
    if afinfo:
        proc = subprocess.run([afinfo, str(input_path)], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            m = re.search(r"(\d+)\s+ch\b", proc.stdout)
            if m:
                return max(1, int(m.group(1)))
    try:
        import av  # type: ignore[import-not-found]

        with av.open(str(input_path)) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if audio_streams and audio_streams[0].channels:
                return max(1, int(audio_streams[0].channels))
    except Exception:
        pass
    return 1


def split_stereo_to_mono_wavs(
    input_path: str | Path, left_out: str | Path, right_out: str | Path
) -> tuple[Path, Path]:
    """Split a stereo recording into left (mic) and right (remote) 16kHz mono WAVs."""
    left_path = Path(left_out)
    right_path = Path(right_out)
    left_path.parent.mkdir(parents=True, exist_ok=True)
    right_path.parent.mkdir(parents=True, exist_ok=True)
    if _find_ffmpeg():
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

    # Pure macOS fallback using built-in afconvert + numpy channel slicing, or cross-platform PyAV
    if _find_afconvert():
        with tempfile.TemporaryDirectory(prefix="ms_afsplit_") as tmpdir:
            stereo_wav = Path(tmpdir) / "stereo.wav"
            _run_afconvert(input_path, stereo_wav, channels=2)
            with wave.open(str(stereo_wav), "rb") as wf:
                n_ch = wf.getnchannels()
                raw = wf.readframes(wf.getnframes())
            arr = np.frombuffer(raw, dtype=np.int16)
            if n_ch >= 2 and arr.size >= 2:
                frames = arr.reshape(-1, n_ch)
                left_pcm = frames[:, 0].astype(np.float32) / 32768.0
                right_pcm = frames[:, 1].astype(np.float32) / 32768.0
            else:
                mono = arr.astype(np.float32) / 32768.0
                left_pcm = mono
                right_pcm = mono
            write_wav_float32(left_path, left_pcm, sr=SAMPLE_RATE)
            write_wav_float32(right_path, right_pcm, sr=SAMPLE_RATE)
        return left_path, right_path

    stereo_arr, sr = _decode_with_pyav(input_path, channels=2)
    if stereo_arr.ndim == 2 and stereo_arr.shape[1] >= 2:
        left_pcm = stereo_arr[:, 0]
        right_pcm = stereo_arr[:, 1]
    else:
        flat = stereo_arr.reshape(-1)
        left_pcm = flat
        right_pcm = flat
    write_wav_float32(left_path, left_pcm, sr=sr)
    write_wav_float32(right_path, right_pcm, sr=sr)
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


def normalize_low_gain_speech(
    samples: np.ndarray,
    sr: int = SAMPLE_RATE,
    frame_ms: int = 30,
) -> tuple[np.ndarray, float]:
    """
    Safely boost abnormally quiet but clean (high-SNR) speech tracks (e.g. low-gain Bluetooth HFP
    or attenuated mic inputs at -30..-50 dB) so downstream VAD & Whisper decode them accurately.
    Pure silence and flat noise floors (low SNR) are left completely untouched (gain = 1.0).
    """
    if samples.size == 0:
        return samples, 1.0
    peak = float(np.max(np.abs(samples)))
    if peak <= 1e-5 or peak >= 0.28:
        return samples, 1.0

    frame_len = max(1, int(sr * frame_ms / 1000))
    usable = (samples.size // frame_len) * frame_len
    if usable < frame_len * 5:
        return samples, 1.0

    frames = samples[:usable].reshape(-1, frame_len)
    frame_rms = np.sqrt(np.mean(frames**2, axis=1))
    noise_floor = float(np.percentile(frame_rms, 25))
    speech_rms = float(np.percentile(frame_rms, 99))
    snr = speech_rms / max(noise_floor, 1e-6)

    # Only boost when genuine speech stands well above the electronic noise floor
    if speech_rms < 0.0008 or snr < 3.5:
        return samples, 1.0

    target_by_peak = 0.55 / peak
    target_by_rms = 0.09 / speech_rms
    gain = min(22.0, target_by_peak, target_by_rms)
    if gain <= 1.35:
        return samples, 1.0

    boosted = np.clip(samples * gain, -1.0, 1.0).astype(np.float32)
    return boosted, round(gain, 2)


def _compute_adaptive_vad_threshold(
    frame_rms: np.ndarray,
    rms_threshold: float,
) -> float:
    noise_floor = min(float(np.percentile(frame_rms, 25)), rms_threshold)
    speech_rms = float(np.percentile(frame_rms, 99))
    snr = speech_rms / max(noise_floor, 1e-6)
    # For clean low-gain mics (e.g. noise floor < -60 dB with >= 4x speech SNR), lower the floor
    # so genuine quiet speech isn't dropped as silence while preserving strict noise rejection.
    if noise_floor < 0.001 and speech_rms >= 0.0012 and snr >= 4.0:
        return max(0.0010, noise_floor * 3.0)
    return max(rms_threshold, noise_floor * 2.2)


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
    adaptive_thresh = _compute_adaptive_vad_threshold(frame_rms, rms_threshold)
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
    adaptive_thresh = _compute_adaptive_vad_threshold(frame_rms, rms_threshold)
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


def suppress_acoustic_echo_bleed(
    mic_samples: np.ndarray,
    remote_samples: np.ndarray,
    sr: int = SAMPLE_RATE,
) -> tuple[np.ndarray, float]:
    """
    Adaptive pre-ASR acoustic echo gate for loudspeaker meetings (no headphones).
    Combines sliding 0.5s FFT waveform normalized cross-correlation ([-20ms .. +250ms],
    handling mid-meeting lag jumps and low-gain echo down to k_echo=0.002) with 50ms envelope correlation.
    - When user wears headphones (no waveform/envelope correlation), returns mic_samples untouched.
    - When Mac/Win speakers bleed into mic, smoothly zeroes echo frames BEFORE any low-gain normalization
      while preserving genuine user speech & loud double-talk.
    Returns (cleaned_mic_samples, muted_echo_seconds).
    """
    n = min(mic_samples.size, remote_samples.size)
    if n < max(1, sr // 2):
        return mic_samples, 0.0

    frame_len = max(1, int(sr * 0.05))  # 50ms
    nf = n // frame_len
    if nf < 10:
        return mic_samples, 0.0

    m_trim = mic_samples[: nf * frame_len]
    r_trim = remote_samples[: nf * frame_len]
    m_env = np.sqrt(np.mean(m_trim.reshape(nf, frame_len) ** 2, axis=1))
    r_env = np.sqrt(np.mean(r_trim.reshape(nf, frame_len) ** 2, axis=1))

    # 1. Sliding 0.5s window FFT waveform normalized cross-correlation over [-20ms .. +250ms]
    win_f = 10   # 500ms
    step_f = 5   # 250ms hop
    min_lag = -int(sr * 0.02)
    max_lag = int(sr * 0.25)

    frame_wave_corr = np.zeros(nf, dtype=np.float32)
    frame_lag_s = np.full(nf, -1, dtype=np.int32)
    high_corr_lags: list[int] = []
    high_corr_ratios: list[float] = []
    rem_active_wins = 0
    high_corr_wins = 0

    for sf in range(0, max(1, nf - win_f + 1), step_f):
        ef = min(nf, sf + win_f)
        if ef - sf < 6:
            continue
        mw = m_trim[sf * frame_len : ef * frame_len]
        rw = r_trim[sf * frame_len : ef * frame_len]
        r_rms = float(np.sqrt(np.mean(rw**2)))
        m_rms = float(np.sqrt(np.mean(mw**2)))
        if r_rms < 0.005:
            continue
        rem_active_wins += 1
        if m_rms < 0.00015:
            continue
        m0 = mw - float(np.mean(mw))
        r0 = rw - float(np.mean(rw))
        denom = float(np.linalg.norm(m0) * np.linalg.norm(r0)) + 1e-12
        nfft = 1 << (mw.size * 2 - 1).bit_length()
        xc = np.fft.irfft(np.fft.rfft(m0, nfft) * np.conj(np.fft.rfft(r0, nfft)), nfft)
        pos_part = xc[: max_lag + 1]
        neg_part = xc[min_lag:] if min_lag < 0 else np.zeros(0, dtype=np.float32)
        all_xc = np.concatenate([neg_part, pos_part]) / denom
        bi = int(np.argmax(np.abs(all_xc)))
        bc = float(abs(all_xc[bi]))
        blag = bi + min_lag

        frame_wave_corr[sf:ef] = np.maximum(frame_wave_corr[sf:ef], bc)
        if bc >= 0.30:
            high_corr_wins += 1
            high_corr_lags.append(blag)
            high_corr_ratios.append(m_rms / max(r_rms, 1e-5))
            frame_lag_s[sf:ef] = blag

    # 2. Envelope correlation over [-100ms .. +400ms]
    best_env_corr = -1.0
    best_env_lag_f = 0
    for lag in range(-2, 9):
        if nf - abs(lag) < 12:
            continue
        if lag >= 0:
            a, b = r_env[: nf - lag], m_env[lag:]
        else:
            a, b = r_env[-lag:], m_env[: nf + lag]
        mask = a > 0.008
        if int(np.sum(mask)) >= 8:
            a_sub, b_sub = a[mask], b[mask]
            if float(np.std(a_sub)) > 1e-6 and float(np.std(b_sub)) > 1e-6:
                c = float(np.corrcoef(a_sub, b_sub)[0, 1])
                if c > best_env_corr:
                    best_env_corr, best_env_lag_f = c, lag

    wave_echo_frac = (high_corr_wins / float(rem_active_wins)) if rem_active_wins > 0 else 0.0
    max_wave_corr = float(np.max(frame_wave_corr)) if frame_wave_corr.size > 0 else 0.0
    has_speaker_echo = (
        (best_env_corr >= 0.35 and max_wave_corr >= 0.20)
        or (high_corr_wins >= 2 and wave_echo_frac >= 0.12)
        or (high_corr_wins >= 1 and rem_active_wins <= 5 and max_wave_corr >= 0.38)
    )
    # Headphone / isolated mic auto-bypass
    if not has_speaker_echo:
        return mic_samples, 0.0

    # 3. Propagate nearest valid lag per frame (handles mid-recording lag jumps cleanly)
    default_lag_f = (
        int(round(float(np.median(high_corr_lags)) / float(frame_len)))
        if high_corr_lags
        else best_env_lag_f
    )
    local_lag_f = np.full(nf, default_lag_f, dtype=np.int32)
    last_valid = default_lag_f
    for i in range(nf):
        if frame_lag_s[i] >= 0:
            last_valid = int(round(frame_lag_s[i] / float(frame_len)))
        local_lag_f[i] = last_valid

    # Build locally-aligned & reverb-dilated remote envelope ([-100ms .. +200ms] around local lag)
    r_aligned = np.zeros(nf, dtype=np.float32)
    r_dilated = np.zeros(nf, dtype=np.float32)
    for i in range(nf):
        base = i - int(local_lag_f[i])
        if 0 <= base < nf:
            r_aligned[i] = r_env[base]
        lo = max(0, base - 2)
        hi = min(nf, base + 5)
        if hi > lo:
            r_dilated[i] = float(np.max(r_env[lo:hi]))

    # Estimate coupling ratio down to 0.002 so low-gain echoes (like 1% bleed) are caught BEFORE AGC/normalization
    if high_corr_ratios:
        k_echo = float(np.percentile(high_corr_ratios, 60))
    else:
        rem_strong = r_aligned > 0.012
        if int(np.sum(rem_strong)) < 8:
            return mic_samples, 0.0
        k_echo = float(
            np.percentile(m_env[rem_strong] / np.maximum(1e-5, r_aligned[rem_strong]), 50)
        )
    k_echo = min(1.2, max(0.002, k_echo))

    expected_echo = r_dilated * k_echo
    is_wave_echo = (frame_wave_corr >= 0.30) & (r_dilated > 0.004) & ~(
        (frame_wave_corr < 0.45) & (m_env > np.maximum(0.03, expected_echo * 3.0))
    )
    is_env_echo = (r_dilated > 0.008) & (m_env <= expected_echo * 1.95) & ~(
        (frame_wave_corr < 0.18) & (m_env > expected_echo * 2.2)
    )
    is_echo = is_wave_echo | is_env_echo

    # Close isolated 1-2 frame gaps inside echo spans to prevent choppy whisper fragments
    if nf >= 4:
        is_echo[1:-1] = is_echo[1:-1] | (is_echo[:-2] & is_echo[2:])
        is_echo[2:-2] = is_echo[2:-2] | (is_echo[:-4] & is_echo[4:])

    mic_floor = float(np.percentile(m_env, 15))
    active_thresh = max(0.0002, min(0.006, mic_floor * 2.0))
    muted_sec = float(np.sum(is_echo & (m_env > active_thresh))) * 0.05
    if muted_sec < 0.2:
        return mic_samples, 0.0

    # Build smooth per-sample gain envelope (25ms fade)
    frame_gain = np.where(is_echo, 0.0, 1.0).astype(np.float32)
    sample_gain = np.repeat(frame_gain, frame_len)
    ramp = max(1, int(sr * 0.025))
    kernel = np.ones(ramp, dtype=np.float32) / float(ramp)
    sample_gain = np.convolve(sample_gain, kernel, mode="same")

    cleaned = mic_samples.copy()
    cleaned[: nf * frame_len] *= sample_gain
    return cleaned, round(muted_sec, 1)


def _local_wave_corr(
    mic_samples: np.ndarray,
    remote_samples: np.ndarray,
    start: float,
    end: float,
    sr: int = SAMPLE_RATE,
) -> float:
    """Compute max normalized FFT waveform cross-correlation between mic and remote in [start, end] over [-20ms..+250ms]."""
    s_idx = max(0, int(start * sr))
    e_idx = min(min(mic_samples.size, remote_samples.size), int(end * sr))
    if e_idx - s_idx < int(sr * 0.25):
        return 0.0
    mw = mic_samples[s_idx:e_idx]
    rw = remote_samples[s_idx:e_idx]
    if float(np.sqrt(np.mean(rw**2))) < 0.004 or float(np.sqrt(np.mean(mw**2))) < 0.00015:
        return 0.0
    # Evaluate in 1.0s sub-windows so even a brief lag shift inside a long segment is detected
    win = int(sr * 1.0)
    min_lag = -int(sr * 0.02)
    max_lag = int(sr * 0.25)
    best = 0.0
    for off in range(0, mw.size, max(1, win // 2)):
        sub_m = mw[off : min(mw.size, off + win)]
        sub_r = rw[off : min(rw.size, off + win)]
        if sub_m.size < int(sr * 0.25):
            continue
        m0 = sub_m - float(np.mean(sub_m))
        r0 = sub_r - float(np.mean(sub_r))
        denom = float(np.linalg.norm(m0) * np.linalg.norm(r0)) + 1e-12
        nfft = 1 << (sub_m.size * 2 - 1).bit_length()
        xc = np.fft.irfft(np.fft.rfft(m0, nfft) * np.conj(np.fft.rfft(r0, nfft)), nfft)
        pos_part = xc[: min(max_lag + 1, nfft)]
        neg_part = xc[min_lag:] if min_lag < 0 else np.zeros(0, dtype=np.float32)
        c = float(np.max(np.abs(np.concatenate([neg_part, pos_part])))) / denom
        if c > best:
            best = c
        if off + win >= mw.size:
            break
    return best


def _local_envelope_corr(
    mic_samples: np.ndarray,
    remote_samples: np.ndarray,
    start: float,
    end: float,
    sr: int = SAMPLE_RATE,
) -> float:
    """Compute max 50ms envelope correlation between mic and remote in [start, end] over lags 0..250ms."""
    s_idx = max(0, int(start * sr))
    e_idx = min(min(mic_samples.size, remote_samples.size), int(end * sr))
    fl = max(1, int(sr * 0.05))
    nf = (e_idx - s_idx) // fl
    if nf < 8:
        return 0.0
    m_env = np.sqrt(np.mean(mic_samples[s_idx : s_idx + nf * fl].reshape(nf, fl) ** 2, axis=1))
    r_env = np.sqrt(np.mean(remote_samples[s_idx : s_idx + nf * fl].reshape(nf, fl) ** 2, axis=1))
    best = 0.0
    for lag in range(0, min(5, nf - 4)):
        a = r_env[: nf - lag]
        b = m_env[lag:]
        if float(np.std(a)) > 1e-6 and float(np.std(b)) > 1e-6:
            c = float(np.corrcoef(a, b)[0, 1])
            if c > best:
                best = c
    return best


def filter_echo_segments(
    mic_segments: list[dict[str, Any]],
    remote_segments: list[dict[str, Any]],
    mic_samples: np.ndarray,
    remote_samples: np.ndarray,
    sr: int = SAMPLE_RATE,
) -> tuple[list[dict[str, Any]], int]:
    """
    Suppress residual speaker bleed / acoustic echo when user does not wear headphones.
    Uses 1-to-1 text similarity, concatenated-remote containment ratio (for split fragments),
    and local acoustic envelope correlation + remote energy dominance.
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
        r_rms_local = segment_rms(remote_samples, max(0.0, m_start - 0.3), m_end + 0.3, sr)

        is_echo = False
        overlapping_remote_norms: list[str] = []

        for r in remote_segments:
            r_start = float(r["start"])
            r_end = float(r["end"])
            # Allow +/- 1.0s slack for acoustic playback + AEC latency
            ov = _overlap_ratio(m_start, m_end, r_start - 1.0, r_end + 1.0)
            if ov < 0.30:
                continue

            r_norm = _normalize_text(str(r.get("text", "")))
            if not m_norm or not r_norm:
                continue
            overlapping_remote_norms.append(r_norm)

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

        # Case 3: Partial echo fragment contained inside concatenated overlapping remote utterances
        if not is_echo and m_norm and overlapping_remote_norms:
            combined_remote = "".join(overlapping_remote_norms)
            matched_chars = sum(
                blk.size
                for blk in SequenceMatcher(None, m_norm, combined_remote).get_matching_blocks()
            )
            containment = matched_chars / max(1, len(m_norm))
            if (containment >= 0.65 and r_rms_local >= m_rms * 0.40) or (
                containment >= 0.50 and r_rms_local > m_rms * 1.3
            ):
                is_echo = True

        # Case 4: Strong local acoustic envelope correlation + remote clearly dominates mic
        if not is_echo and overlapping_remote_norms and r_rms_local > max(0.015, m_rms * 1.35):
            if _local_envelope_corr(mic_samples, remote_samples, m_start, m_end, sr=sr) >= 0.55:
                is_echo = True

        # Case 5: Direct waveform cross-correlation confirms speaker echo even when ASR text differs or AGC boosted echo
        if not is_echo and overlapping_remote_norms and r_rms_local > 0.005 and m_rms <= r_rms_local * 1.15:
            if _local_wave_corr(mic_samples, remote_samples, m_start, m_end, sr=sr) >= 0.32:
                is_echo = True

        if is_echo:
            dropped += 1
        else:
            kept.append(m)

    return kept, dropped


def find_safe_cut_point(
    samples: np.ndarray,
    sr: int = SAMPLE_RATE,
    min_sec: float = 10.0,
    max_sec: float = 26.0,
    silence_sec: float = 0.35,
    frame_ms: int = 30,
) -> float | None:
    """
    Find a pause-aligned cut offset (seconds from start of `samples`) for live incremental ASR.
    - Returns None when `samples` is shorter than `min_sec`, or between `min_sec` and `max_sec`
      while the speaker is still mid-sentence without a pause.
    - When a silence gap >= `silence_sec` exists in `[min_sec, min(dur, max_sec)]`, returns the
      midpoint of the latest pause so sentences are not chopped mid-word.
    - When `dur >= max_sec` with continuous speech, falls back to the quietest 90ms window inside
      the last 4 seconds so live latency stays bounded.
    """
    if samples.size == 0 or sr <= 0:
        return None
    total_dur = samples.size / float(sr)
    if total_dur < min_sec:
        return None

    frame_len = max(1, int(sr * frame_ms / 1000))
    usable_len = min(samples.size, int(max_sec * sr))
    n_frames = usable_len // frame_len
    if n_frames <= 0:
        return None

    trimmed = samples[: n_frames * frame_len].reshape(n_frames, frame_len)
    rms = np.sqrt(np.mean(trimmed**2, axis=1))
    noise_floor = min(0.006, float(np.percentile(rms, 20)))
    silence_thresh = max(0.0085, noise_floor * 2.4)

    min_frame = max(0, int((min_sec * 1000.0) / frame_ms))
    needed_silent_frames = max(2, int(round((silence_sec * 1000.0) / frame_ms)))

    # Search backward from the end of the search window for the latest sustained pause
    run_end: int | None = None
    run_len = 0
    for idx in range(n_frames - 1, min_frame - 1, -1):
        if rms[idx] < silence_thresh:
            if run_end is None:
                run_end = idx
            run_len += 1
            if run_len >= needed_silent_frames:
                # Expand slightly backward to find full pause center
                start_idx = idx
                while start_idx > min_frame and rms[start_idx - 1] < silence_thresh:
                    start_idx -= 1
                mid_frame = (start_idx + run_end + 1) / 2.0
                return round(min(total_dur, mid_frame * frame_ms / 1000.0), 2)
        else:
            run_end = None
            run_len = 0

    # No clean pause found yet; if under max_sec wait for natural pause
    if total_dur < max_sec:
        return None

    # Continuous speech hit max_sec: cut at quietest 90ms window in the trailing 4 seconds
    tail_start = max(min_frame, n_frames - int((4.0 * 1000.0) / frame_ms))
    if n_frames - tail_start >= 3:
        smooth = np.convolve(rms[tail_start:n_frames], np.ones(3) / 3.0, mode="valid")
        best_rel = int(np.argmin(smooth)) + 1
        cut_frame = tail_start + best_rel
        return round(min(total_dur, cut_frame * frame_ms / 1000.0), 2)
    return round(min(total_dur, max_sec), 2)

