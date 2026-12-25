/**
 * The recordings on the disk of the execution computer (/api/storage/recordings,
 * openprogram/operations/storage/recordings.py): one is put into a new chat, or
 * deleted. One no chat shows was never sent: its App ended, or its chat was closed.
 */
import { desktopBridge, type RecordingSummary } from "@/lib/desktop/bridge/bridge-api";
import { translateText } from "@/lib/i18n";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { STORAGE_URL } from "@/lib/settings/settings-urls";
import { openNewChat } from "@/lib/tabs/navigation/open-session";

import { useRecordingStore } from "./recording-store";

export interface SavedRecording {
  id: string;
  purpose: string;
  source: string;
  /** Unix seconds. */
  started_at: number;
  duration_ms: number;
  steps: number;
  images: number;
  bytes: number;
  /** It goes on. */
  recording: boolean;
  /** How many conversations show it, and the first of them that are not private. */
  shown: number;
  conversations: { id: string; title: string }[];
}

export interface SavedRecordings { rows: SavedRecording[]; bytes: number; usable: boolean }

const URL = `${STORAGE_URL}/recordings`;

/** The recordings, newest first; with `unused` those that no conversation shows. */
export async function readRecordings(unused: boolean): Promise<SavedRecordings> {
  const reply = await jsonFetch<Partial<SavedRecordings>>(unused ? `${URL}?unused=true` : URL);
  const rows = Array.isArray(reply.rows) ? reply.rows : [];
  // One without its bar goes on although the App that recorded it ended.
  if (rows.some((row) => row.recording) && !useRecordingStore.getState().active
      && await desktopBridge()?.recording?.barOpen?.().catch(() => true) === false) {
    for (const row of rows) row.recording = false;
  }
  return { rows, bytes: reply.bytes ?? 0, usable: reply.usable === true };
}

/** Put a recording into a new chat, to be sent from there. */
export async function putInNewChat(row: SavedRecording): Promise<void> {
  // Stops one that an ended App left behind; another computer than the one that recorded is refused and need not ask.
  await fetch(`/api/recordings/${encodeURIComponent(row.id)}/stop`, { method: "POST" }).catch(() => null);
  const { id, purpose, steps, duration_ms, images } = row;
  const summary: RecordingSummary = { id, purpose, steps, duration_ms, images, saved: true };
  openNewChat({ fresh: true });
  useRecordingStore.getState().setPending("focused", summary);
}

/** Delete a recording with its pictures: the bytes freed, and whether files in use are left. An error says why. */
export async function deleteRecording(id: string): Promise<{ freed: number; left: boolean }> {
  const { pending, setPending } = useRecordingStore.getState();
  try {
    const done = await jsonFetch<{ freed: number; left: boolean }>(`${URL}/${encodeURIComponent(id)}/delete`, { method: "POST", body: "{}" });
    for (const [composer, waiting] of Object.entries(pending)) if (waiting.id === id) setPending(composer, null);
    return done;
  } catch (error) {
    if (error instanceof HttpError && error.code === "not_found") return { freed: 0, left: false };
    if (error instanceof HttpError && error.code === "recording") {
      throw new Error(translateText("This recording goes on. Stop it first.", "这次录制正在进行，请先停止。"));
    }
    throw error;
  }
}
