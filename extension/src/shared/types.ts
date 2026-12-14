export type CaptureMode = "dual" | "system_only" | "mic_only";

export type EngineMode = "local" | "cloud";

export interface TranscriptSegment {
  id: string;
  start: number;
  end: number;
  speaker: string;
  source: "mic" | "remote";
  text: string;
}

export interface SpeakerStat {
  speaker: string;
  durationSec: number;
  sharePercent: number;
  segmentCount: number;
  charCount: number;
  source: "mic" | "remote";
}

export interface ActionItem {
  owner: string;
  task: string;
  deadline: string;
}

export interface TopicBlock {
  timeRange: string;
  title: string;
  points: string[];
}

export interface MeetingAnalysis {
  provider: string;
  summary: string;
  keyDecisions: string[];
  actionItems: ActionItem[];
  topics: TopicBlock[];
  keywords: string[];
}

export interface MeetingRecord {
  id: string;
  title: string;
  createdAt: string;
  updatedAt: string;
  durationSec: number;
  mode: CaptureMode;
  language: string;
  echoFilteredCount: number;
  acousticEchoMutedSec?: number;
  segments: TranscriptSegment[];
  speakerStats: SpeakerStat[];
  speakerEmbeddings: Record<string, number[]>;
  analysis: MeetingAnalysis;
  audioBlob?: Blob;
  micBlob?: Blob;
  remoteBlob?: Blob;
  audioUrl?: string;
  nativeSessionId?: string;
  diarizerModel?: string;
  telemetryMeta?: {
    engine?: string;
    diarizerModel?: string;
    audioSec?: number;
    transcribeElapsedSec?: number;
    summaryElapsedSec?: number;
    rtf?: number;
    vpAutoHitCount?: number;
  };
}

export interface AppSettings {
  localServerUrl: string;
  engineMode: EngineMode;
  myName: string;
  language: string;
  liveTranscribeEnabled: boolean;
  telemetryEnabled: boolean;
  cloudAsr: {
    apiBase: string;
    apiKey: string;
    model: string;
  };
  llm: {
    apiBase: string;
    apiKey: string;
    model: string;
  };
}

export const DEFAULT_SETTINGS: AppSettings = {
  localServerUrl: "http://127.0.0.1:8765",
  engineMode: "local",
  myName: "我",
  language: "zh",
  liveTranscribeEnabled: true,
  telemetryEnabled: true,
  cloudAsr: {
    apiBase: "https://api.siliconflow.cn/v1",
    apiKey: "",
    model: "FunAudioLLM/SenseVoiceSmall",
  },
  llm: {
    apiBase: "https://api.deepseek.com/v1",
    apiKey: "",
    model: "deepseek-chat",
  },
};

export interface VoiceprintItem {
  id: string;
  name: string;
  samplesCount: number;
  updatedAt: string;
  embeddingDim?: number;
  model?: string;
  needsUpgrade?: boolean;
}

export interface DetectedParticipantsSnapshot {
  names: string[];
  pageTitle: string;
  url: string;
  updatedAt: string;
}
