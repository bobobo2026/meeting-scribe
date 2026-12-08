import type { CaptureMode } from "../shared/types";

export class MissingSystemAudioError extends Error {
  constructor() {
    super(
      "未获取到腾讯会议/系统音频轨道！请在浏览器弹窗底部务必勾选「同时共享系统音频 / Share system audio」（选腾讯会议网页标签页时请勾选「同时共享标签页音频」）。"
    );
    this.name = "MissingSystemAudioError";
  }
}

export interface RecorderResult {
  micBlob?: Blob;
  remoteBlob?: Blob;
  mixedBlob: Blob;
  durationSec: number;
}

export interface RecorderCallbacks {
  onLevels?: (micLevel: number, remoteLevel: number) => void;
  onTick?: (elapsedSec: number) => void;
  onChunksSaved?: (payload: {
    micChunks: Blob[];
    remoteChunks: Blob[];
    mixedChunks: Blob[];
  }) => void;
  onLiveChunk?: (source: "mic" | "remote", chunk: Blob, offsetSec: number) => void;
  onUnexpectedStop?: (reason: string) => void;
}

function pickSupportedAudioMime(): string {
  const candidates = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/mp4",
  ];
  for (const mime of candidates) {
    if (typeof MediaRecorder !== "undefined" && MediaRecorder.isTypeSupported(mime)) {
      return mime;
    }
  }
  return "";
}

function computeAnalyserLevel(analyser: AnalyserNode, buf: Uint8Array<ArrayBuffer>): number {
  analyser.getByteTimeDomainData(buf);
  let sum = 0;
  for (let i = 0; i < buf.length; i += 1) {
    const centered = (buf[i] - 128) / 128;
    sum += centered * centered;
  }
  const rms = Math.sqrt(sum / buf.length);
  return Math.min(1, rms * 3.5);
}

export class DualTrackRecorder {
  private mode: CaptureMode;
  private callbacks: RecorderCallbacks;

  private micStream: MediaStream | null = null;
  private displayStream: MediaStream | null = null;
  private audioCtx: AudioContext | null = null;
  private micRecorder: MediaRecorder | null = null;
  private remoteRecorder: MediaRecorder | null = null;
  private mixedRecorder: MediaRecorder | null = null;

  private micChunks: Blob[] = [];
  private remoteChunks: Blob[] = [];
  private mixedChunks: Blob[] = [];

  private startEpochMs = 0;
  private pausedAccumMs = 0;
  private pauseStartedMs: number | null = null;
  private isPaused = false;
  private isStopping = false;

  private levelTimer: number | null = null;
  private liveTimer: number | null = null;
  private micAnalyser: AnalyserNode | null = null;
  private remoteAnalyser: AnalyserNode | null = null;

  private lastLiveMicIndex = 0;
  private lastLiveRemoteIndex = 0;
  private liveHeaderMic: Blob | null = null;
  private liveHeaderRemote: Blob | null = null;

  constructor(mode: CaptureMode, callbacks: RecorderCallbacks = {}) {
    this.mode = mode;
    this.callbacks = callbacks;
  }

  async start(): Promise<void> {
    if (this.mode === "dual" || this.mode === "mic_only") {
      this.micStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        },
        video: false,
      });
    }

    if (this.mode === "dual" || this.mode === "system_only") {
      try {
        const displayConstraints = {
          video: {
            width: { ideal: 320, max: 640 },
            height: { ideal: 180, max: 360 },
            frameRate: { ideal: 1, max: 2 },
          },
          audio: {
            echoCancellation: false,
            noiseSuppression: false,
            autoGainControl: false,
          },
          systemAudio: "include",
        } as DisplayMediaStreamOptions;

        this.displayStream = await navigator.mediaDevices.getDisplayMedia(displayConstraints);
      } catch (err) {
        this.cleanupStreams();
        throw err;
      }

      const audioTracks = this.displayStream.getAudioTracks();
      if (audioTracks.length === 0) {
        this.cleanupStreams();
        throw new MissingSystemAudioError();
      }

      // If user clicks Chrome's native "Stop sharing" button, gracefully stop and save recording
      const primaryTrack = audioTracks[0];
      primaryTrack.addEventListener("ended", () => {
        if (!this.isStopping) {
          this.callbacks.onUnexpectedStop?.("系统音频共享已停止，正在保存并分析已录内容...");
        }
      });
    }

    const AudioCtx =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    this.audioCtx = new AudioCtx();
    if (this.audioCtx.state === "suspended") {
      await this.audioCtx.resume();
    }

    const merger = this.audioCtx.createChannelMerger(2);
    const mixedDest = this.audioCtx.createMediaStreamDestination();
    merger.connect(mixedDest);

    if (this.micStream && this.micStream.getAudioTracks().length > 0) {
      const micSource = this.audioCtx.createMediaStreamSource(this.micStream);
      this.micAnalyser = this.audioCtx.createAnalyser();
      this.micAnalyser.fftSize = 256;
      micSource.connect(this.micAnalyser);
      // Left channel (0) = My Microphone
      micSource.connect(merger, 0, 0);
    }

    let remoteAudioOnlyStream: MediaStream | null = null;
    if (this.displayStream && this.displayStream.getAudioTracks().length > 0) {
      remoteAudioOnlyStream = new MediaStream(this.displayStream.getAudioTracks());
      const remoteSource = this.audioCtx.createMediaStreamSource(remoteAudioOnlyStream);
      this.remoteAnalyser = this.audioCtx.createAnalyser();
      this.remoteAnalyser.fftSize = 256;
      remoteSource.connect(this.remoteAnalyser);
      // Right channel (1) = Tencent Meeting / System Audio
      remoteSource.connect(merger, 0, 1);
    }

    const mime = pickSupportedAudioMime();
    const recOpts: MediaRecorderOptions = mime
      ? { mimeType: mime, audioBitsPerSecond: 64000 }
      : { audioBitsPerSecond: 64000 };

    if (this.micStream) {
      this.micRecorder = new MediaRecorder(this.micStream, recOpts);
      this.micRecorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) {
          if (!this.liveHeaderMic) this.liveHeaderMic = e.data;
          this.micChunks.push(e.data);
        }
      };
      this.micRecorder.start(3000);
    }

    if (remoteAudioOnlyStream) {
      this.remoteRecorder = new MediaRecorder(remoteAudioOnlyStream, recOpts);
      this.remoteRecorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) {
          if (!this.liveHeaderRemote) this.liveHeaderRemote = e.data;
          this.remoteChunks.push(e.data);
        }
      };
      this.remoteRecorder.start(3000);
    }

    this.mixedRecorder = new MediaRecorder(mixedDest.stream, recOpts);
    this.mixedRecorder.ondataavailable = (e) => {
      if (e.data && e.data.size > 0) {
        this.mixedChunks.push(e.data);
        this.callbacks.onChunksSaved?.({
          micChunks: [...this.micChunks],
          remoteChunks: [...this.remoteChunks],
          mixedChunks: [...this.mixedChunks],
        });
      }
    };
    this.mixedRecorder.start(3000);

    this.startEpochMs = Date.now();
    this.startMonitoring();
  }

  private startMonitoring(): void {
    const micBuf = new Uint8Array(128);
    const remBuf = new Uint8Array(128);

    this.levelTimer = window.setInterval(() => {
      const micLv = this.micAnalyser && !this.isPaused ? computeAnalyserLevel(this.micAnalyser, micBuf) : 0;
      const remLv =
        this.remoteAnalyser && !this.isPaused ? computeAnalyserLevel(this.remoteAnalyser, remBuf) : 0;
      this.callbacks.onLevels?.(micLv, remLv);
      this.callbacks.onTick?.(this.getElapsedSec());
    }, 100);

    // Every 12 seconds, emit new live chunks (prepended with webm header) for live rolling preview
    this.liveTimer = window.setInterval(() => {
      if (this.isPaused || this.isStopping) return;
      const offsetSec = Math.max(0, this.getElapsedSec() - 12);

      if (this.remoteChunks.length > this.lastLiveRemoteIndex && this.liveHeaderRemote) {
        const slice = this.remoteChunks.slice(this.lastLiveRemoteIndex);
        this.lastLiveRemoteIndex = this.remoteChunks.length;
        const parts = slice[0] === this.liveHeaderRemote ? slice : [this.liveHeaderRemote, ...slice];
        const blob = new Blob(parts, { type: this.liveHeaderRemote.type || "audio/webm" });
        this.callbacks.onLiveChunk?.("remote", blob, offsetSec);
      }

      if (this.micChunks.length > this.lastLiveMicIndex && this.liveHeaderMic) {
        const slice = this.micChunks.slice(this.lastLiveMicIndex);
        this.lastLiveMicIndex = this.micChunks.length;
        const parts = slice[0] === this.liveHeaderMic ? slice : [this.liveHeaderMic, ...slice];
        const blob = new Blob(parts, { type: this.liveHeaderMic.type || "audio/webm" });
        this.callbacks.onLiveChunk?.("mic", blob, offsetSec);
      }
    }, 12000);
  }

  getElapsedSec(): number {
    if (!this.startEpochMs) return 0;
    const now = this.pauseStartedMs ?? Date.now();
    return Math.max(0, (now - this.startEpochMs - this.pausedAccumMs) / 1000);
  }

  pause(): void {
    if (this.isPaused) return;
    this.isPaused = true;
    this.pauseStartedMs = Date.now();
    if (this.micRecorder?.state === "recording") this.micRecorder.pause();
    if (this.remoteRecorder?.state === "recording") this.remoteRecorder.pause();
    if (this.mixedRecorder?.state === "recording") this.mixedRecorder.pause();
  }

  resume(): void {
    if (!this.isPaused) return;
    if (this.pauseStartedMs !== null) {
      this.pausedAccumMs += Date.now() - this.pauseStartedMs;
    }
    this.pauseStartedMs = null;
    this.isPaused = false;
    if (this.micRecorder?.state === "paused") this.micRecorder.resume();
    if (this.remoteRecorder?.state === "paused") this.remoteRecorder.resume();
    if (this.mixedRecorder?.state === "paused") this.mixedRecorder.resume();
  }

  private stopOneRecorder(rec: MediaRecorder | null): Promise<void> {
    if (!rec || rec.state === "inactive") return Promise.resolve();
    return new Promise((resolve) => {
      rec.addEventListener("stop", () => resolve(), { once: true });
      try {
        rec.stop();
      } catch {
        resolve();
      }
    });
  }

  private cleanupStreams(): void {
    if (this.levelTimer !== null) {
      clearInterval(this.levelTimer);
      this.levelTimer = null;
    }
    if (this.liveTimer !== null) {
      clearInterval(this.liveTimer);
      this.liveTimer = null;
    }
    this.micStream?.getTracks().forEach((t) => t.stop());
    this.displayStream?.getTracks().forEach((t) => t.stop());
    this.micStream = null;
    this.displayStream = null;
    if (this.audioCtx) {
      this.audioCtx.close().catch(() => {});
      this.audioCtx = null;
    }
  }

  async stop(): Promise<RecorderResult> {
    this.isStopping = true;
    const finalElapsed = this.getElapsedSec();

    await Promise.all([
      this.stopOneRecorder(this.micRecorder),
      this.stopOneRecorder(this.remoteRecorder),
      this.stopOneRecorder(this.mixedRecorder),
    ]);

    this.cleanupStreams();

    const mime = this.mixedRecorder?.mimeType || "audio/webm";
    const micBlob = this.micChunks.length ? new Blob(this.micChunks, { type: mime }) : undefined;
    const remoteBlob = this.remoteChunks.length
      ? new Blob(this.remoteChunks, { type: mime })
      : undefined;
    const mixedBlob = new Blob(this.mixedChunks, { type: mime });

    return {
      micBlob,
      remoteBlob,
      mixedBlob,
      durationSec: Math.round(finalElapsed * 10) / 10,
    };
  }
}
