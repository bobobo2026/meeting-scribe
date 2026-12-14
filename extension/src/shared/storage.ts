import { DEFAULT_SETTINGS, type AppSettings, type DetectedParticipantsSnapshot } from "./types";

const SETTINGS_KEY = "meeting_scribe_settings";
const PARTICIPANTS_KEY = "meeting_scribe_participants";

function hasChromeStorage(): boolean {
  return typeof chrome !== "undefined" && Boolean(chrome.storage?.local);
}

type StoredSettings = Partial<AppSettings> & {
  _liveTranscribePowerOptV1?: boolean;
  _liveTranscribePipelineV2?: boolean;
};

function mergeStoredSettings(saved?: StoredSettings): AppSettings {
  if (!saved) return DEFAULT_SETTINGS;
  const migratedLive = saved._liveTranscribePipelineV2
    ? saved.liveTranscribeEnabled ?? DEFAULT_SETTINGS.liveTranscribeEnabled
    : DEFAULT_SETTINGS.liveTranscribeEnabled;
  return {
    ...DEFAULT_SETTINGS,
    ...saved,
    liveTranscribeEnabled: migratedLive,
    cloudAsr: { ...DEFAULT_SETTINGS.cloudAsr, ...(saved.cloudAsr ?? {}) },
    llm: { ...DEFAULT_SETTINGS.llm, ...(saved.llm ?? {}) },
  };
}

export async function loadSettings(): Promise<AppSettings> {
  if (hasChromeStorage()) {
    const res = await chrome.storage.local.get(SETTINGS_KEY);
    const saved = res[SETTINGS_KEY] as StoredSettings | undefined;
    return mergeStoredSettings(saved);
  }
  try {
    const raw = localStorage.getItem(SETTINGS_KEY);
    if (!raw) return DEFAULT_SETTINGS;
    const saved = JSON.parse(raw) as StoredSettings;
    return mergeStoredSettings(saved);
  } catch {
    return DEFAULT_SETTINGS;
  }
}

export async function saveSettings(settings: AppSettings): Promise<void> {
  const payload: StoredSettings = {
    ...settings,
    _liveTranscribePowerOptV1: true,
    _liveTranscribePipelineV2: true,
  };
  if (hasChromeStorage()) {
    await chrome.storage.local.set({ [SETTINGS_KEY]: payload });
    return;
  }
  localStorage.setItem(SETTINGS_KEY, JSON.stringify(payload));
}

export async function loadDetectedParticipants(): Promise<DetectedParticipantsSnapshot | null> {
  if (hasChromeStorage()) {
    const res = await chrome.storage.local.get(PARTICIPANTS_KEY);
    return (res[PARTICIPANTS_KEY] as DetectedParticipantsSnapshot | undefined) ?? null;
  }
  return null;
}

export async function saveDetectedParticipants(
  snapshot: DetectedParticipantsSnapshot
): Promise<void> {
  if (hasChromeStorage()) {
    await chrome.storage.local.set({ [PARTICIPANTS_KEY]: snapshot });
  }
}
