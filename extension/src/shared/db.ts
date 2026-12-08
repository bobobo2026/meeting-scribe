import type { CaptureMode, MeetingRecord } from "./types";

const DB_NAME = "meeting_scribe_db";
const DB_VERSION = 1;
const STORE_MEETINGS = "meetings";
const STORE_DRAFTS = "recording_drafts";

export interface RecordingDraft {
  id: string;
  title: string;
  mode: CaptureMode;
  createdAt: string;
  micChunks: Blob[];
  remoteChunks: Blob[];
  mixedChunks: Blob[];
}

function openDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_MEETINGS)) {
        const store = db.createObjectStore(STORE_MEETINGS, { keyPath: "id" });
        store.createIndex("updatedAt", "updatedAt", { unique: false });
      }
      if (!db.objectStoreNames.contains(STORE_DRAFTS)) {
        db.createObjectStore(STORE_DRAFTS, { keyPath: "id" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

function txPromise<T>(req: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function saveMeeting(record: MeetingRecord): Promise<void> {
  const db = await openDb();
  const tx = db.transaction(STORE_MEETINGS, "readwrite");
  await txPromise(tx.objectStore(STORE_MEETINGS).put(record));
  db.close();
}

export async function listMeetings(): Promise<MeetingRecord[]> {
  const db = await openDb();
  const tx = db.transaction(STORE_MEETINGS, "readonly");
  const all = await txPromise(tx.objectStore(STORE_MEETINGS).getAll());
  db.close();
  return (all as MeetingRecord[]).sort((a, b) =>
    (b.createdAt || "").localeCompare(a.createdAt || "")
  );
}

export async function getMeeting(id: string): Promise<MeetingRecord | undefined> {
  const db = await openDb();
  const tx = db.transaction(STORE_MEETINGS, "readonly");
  const item = await txPromise(tx.objectStore(STORE_MEETINGS).get(id));
  db.close();
  return item as MeetingRecord | undefined;
}

export async function deleteMeeting(id: string): Promise<void> {
  const db = await openDb();
  const tx = db.transaction(STORE_MEETINGS, "readwrite");
  await txPromise(tx.objectStore(STORE_MEETINGS).delete(id));
  db.close();
}

export async function saveRecordingDraft(draft: RecordingDraft): Promise<void> {
  const db = await openDb();
  const tx = db.transaction(STORE_DRAFTS, "readwrite");
  await txPromise(tx.objectStore(STORE_DRAFTS).put(draft));
  db.close();
}

export async function getLatestRecordingDraft(): Promise<RecordingDraft | undefined> {
  const db = await openDb();
  const tx = db.transaction(STORE_DRAFTS, "readonly");
  const all = (await txPromise(tx.objectStore(STORE_DRAFTS).getAll())) as RecordingDraft[];
  db.close();
  all.sort((a, b) => b.createdAt.localeCompare(a.createdAt));
  return all[0];
}

export async function deleteRecordingDraft(id: string): Promise<void> {
  const db = await openDb();
  const tx = db.transaction(STORE_DRAFTS, "readwrite");
  await txPromise(tx.objectStore(STORE_DRAFTS).delete(id));
  db.close();
}
