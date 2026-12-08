import { DEFAULT_SETTINGS, type AppSettings, type DetectedParticipantsSnapshot } from "./types";

const SETTINGS_KEY = "meeting_scribe_settings";
const PARTICIPANTS_KEY = "meeting_scribe_participants";

function hasChromeStorage(): boolean {
  return typeof chrome !== "undefined" && Boolean(chrome.storage?.local);
}

export async function loadSettings(): Promise<AppSettings> {
  if (hasChromeStorage()) {
    const res = await chrome.storage.local.get(SETTINGS_KEY);
    const saved = res[SETTINGS_KEY] as Partial<AppSettings> | undefined;
    if (saved) {
      return {
        ...DEFAULT_SETTINGS,
        ...saved,
        cloudAsr: { ...DEFAULT_SETTINGS.cloudAsr, ...(saved.cloudAsr ?? {}) },
        llm: { ...DEFAULT_SETTINGS.llm, ...(saved.llm ?? {}) },
      };
    }
    return DEFAULT_SETTINGS;
  }
  try {
    const raw = localStorage.getItem(SETTINGS_KEY);
    if (!raw) return DEFAULT_SETTINGS;
    const saved = JSON.parse(raw) as Partial<AppSettings>;
    return {
      ...DEFAULT_SETTINGS,
      ...saved,
      cloudAsr: { ...DEFAULT_SETTINGS.cloudAsr, ...(saved.cloudAsr ?? {}) },
      llm: { ...DEFAULT_SETTINGS.llm, ...(saved.llm ?? {}) },
    };
  } catch {
    return DEFAULT_SETTINGS;
  }
}

export async function saveSettings(settings: AppSettings): Promise<void> {
  if (hasChromeStorage()) {
    await chrome.storage.local.set({ [SETTINGS_KEY]: settings });
    return;
  }
  localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings));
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
