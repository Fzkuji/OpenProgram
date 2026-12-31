/** Pure helpers for structured audio attachments on transcript user rows. */
import type { AudioAttachment } from "./model/wire-types.generated.ts";

const NON_TERMINAL_STATUSES = new Set(["pending", "transcribing"]);

function isTerminalStatus(status?: string): boolean {
  return Boolean(status) && !NON_TERMINAL_STATUSES.has(status!);
}

/** Monotonic freshness check: never let an older snapshot regress a newer
 *  transcription state, while allowing a newer retry (`updatedAt` greater)
 *  to advance an older terminal failure/cancellation. */
export function isFresherAudioAttachment(
  current: AudioAttachment | undefined,
  incoming: AudioAttachment,
): boolean {
  if (!current) return true;
  const curTs = current.transcription?.updatedAt;
  const nextTs = incoming.transcription?.updatedAt;
  const hasCurTs = typeof curTs === "number" && Number.isFinite(curTs) && curTs > 0;
  const hasNextTs = typeof nextTs === "number" && Number.isFinite(nextTs) && nextTs > 0;
  if (hasCurTs && hasNextTs) {
    if (nextTs < curTs) return false;
    if (nextTs > curTs) return true;
  }
  const curTerminal = isTerminalStatus(current.transcription?.status);
  const nextTerminal = isTerminalStatus(incoming.transcription?.status);
  if (curTerminal && !nextTerminal) return false;
  return true;
}

function mergeOneAudioAttachment(
  prev: AudioAttachment,
  incoming: AudioAttachment,
): AudioAttachment {
  if (!isFresherAudioAttachment(prev, incoming)) return prev;
  return {
    ...prev,
    ...incoming,
    transcription: {
      ...(prev.transcription ?? {}),
      ...(incoming.transcription ?? {}),
    },
  };
}

/** Upsert one ``AudioAttachment`` update into a row's list by ``attachmentId``. */
export function mergeAudioAttachmentList(
  existing: readonly AudioAttachment[] | undefined,
  incoming: AudioAttachment,
): AudioAttachment[] {
  const id = incoming.attachmentId;
  if (!id) return existing ? [...existing] : [];
  const list = existing ? [...existing] : [];
  const index = list.findIndex((item) => item.attachmentId === id);
  if (index >= 0) {
    list[index] = mergeOneAudioAttachment(list[index], incoming);
  } else {
    list.push(incoming);
  }
  return list;
}

/** Merge two ``AudioAttachment`` lists per ``attachmentId``, keeping the
 *  fresher transcription state for every entry so stale ``row_upsert`` /
 *  ``turn_upsert`` snapshots cannot overwrite newer live WS updates. */
export function mergeAudioAttachmentLists(
  heldList: readonly AudioAttachment[] | undefined,
  nextList: readonly AudioAttachment[] | undefined,
): AudioAttachment[] | undefined {
  if (!nextList?.length) return heldList ? [...heldList] : undefined;
  if (!heldList?.length) return [...nextList];
  const heldById = new Map<string, AudioAttachment>();
  for (const item of heldList) {
    if (item.attachmentId) heldById.set(item.attachmentId, item);
  }
  const seen = new Set<string>();
  const merged = nextList.map((item) => {
    const id = item.attachmentId;
    if (!id) return item;
    seen.add(id);
    const held = heldById.get(id);
    return held ? mergeOneAudioAttachment(held, item) : item;
  });
  for (const item of heldList) {
    if (item.attachmentId && !seen.has(item.attachmentId)) {
      merged.push(item);
    }
  }
  return merged;
}

/** Format milliseconds as ``m:ss`` (or ``h:mm:ss`` when >= 1 hour). */
export function formatAudioDuration(durationMs?: number | null): string {
  if (typeof durationMs !== "number" || !Number.isFinite(durationMs) || durationMs < 0) {
    return "";
  }
  const totalSeconds = Math.max(0, Math.round(durationMs / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return hours > 0 ? `${hours}:${pad(minutes)}:${pad(seconds)}` : `${minutes}:${pad(seconds)}`;
}
