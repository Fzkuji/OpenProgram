import type { QueuedMessage } from "./send-queue";
import { withoutPrivateChats } from "../private-chats.ts";
import { readPastedElements } from "./paste-elements.ts";
import { newSendRequest, readSendRequest } from "./send-request.ts";
import { queuedAttachmentIds, queuedHasAttachments } from "./queued-attachments.ts";

/**
 * Persistence for the send queue, so a message the Worker has not taken yet
 * survives a reload, a closed window and an App restart.
 *
 * Each window writes its own entry in localStorage and holds a Web Lock named
 * after it for as long as it lives. A window that starts adopts the entries
 * whose lock nobody holds (its own earlier incarnation after a reload, every
 * window after a restart) under one exclusive lock, so two windows never take
 * the same row. A row is stored with its request id before its first write to
 * the socket and leaves the store with the Worker's answer, so a crash in
 * between sends it again under the same id, which the Worker recognises.
 *
 * Attachment bytes never enter localStorage: a row with files is saved with
 * `attachmentsStored` and its bytes go to IndexedDB (queued-attachment-store).
 */

const KEY = "openprogram.send-queue.v2";
/** Where earlier versions kept messages on their way into a running turn. */
const LEGACY_KEY = "openprogram.pending-steers.v1";
/** `deliveryReason` of a row no answer came for. The Worker may have it. */
export const UNCONFIRMED = "unconfirmed";
/** `deliveryReason` of a row a Stop named before it was sent. */
export const STOPPED = "stopped";
const WINDOW_LOCK = "openprogram.send-queue.window:";
const ADOPT_LOCK = "openprogram.send-queue.adopt";

type Queues = Record<string, QueuedMessage[]>;
type Saved = Record<string, Queues>;

const windowId = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
  ? crypto.randomUUID()
  : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;

function webLocks(): LockManager | null {
  try {
    return typeof navigator !== "undefined" && navigator.locks ? navigator.locks : null;
  } catch { return null; }
}

// Until this window holds its lock another window could take its entry for
// an orphan, so writes wait for the grant and then store the latest queues.
let lockHeld = false;
let unsaved: Queues | null = null;
const lockGranted = new Promise<void>((resolve) => {
  const locks = webLocks();
  if (!locks) { lockHeld = true; resolve(); return; }
  void locks.request(WINDOW_LOCK + windowId, () => {
    lockHeld = true;
    resolve();
    if (unsaved) saveQueues(unsaved);
    unsaved = null;
    // Held until the window goes away.
    return new Promise<never>(() => {});
  }).catch(() => { lockHeld = true; resolve(); });
});

function readSaved(): Saved {
  const saved: unknown = JSON.parse(localStorage.getItem(KEY) ?? "{}");
  return saved && typeof saved === "object" && !Array.isArray(saved) ? saved as Saved : {};
}

function writeSaved(saved: Saved): void {
  if (Object.keys(saved).length) localStorage.setItem(KEY, JSON.stringify(saved));
  else localStorage.removeItem(KEY);
}

/** What a steer command of an earlier version is asked about by. */
function steerIdentity(command: QueuedMessage["steerCommand"]): QueuedMessage["steerCommand"] {
  return command && { command_id: command.command_id, execution_id: command.execution_id };
}

/** The fields a row needs to be sent later, for the rows that can be stored. */
export function storableQueues(queues: Queues): Queues {
  return Object.fromEntries(Object.entries(queues).map(([sid, rows]) => [sid,
    rows.map(row => ({id:row.id,text:row.text,queuedAt:row.queuedAt,
        ...(row.branchId !== undefined ? { branchId: row.branchId } : {}),
        ...(row.command ? { command: true } : {}),
        ...(row.recording ? { recording: { id: row.recording.id, placeholder: row.recording.placeholder } } : {}),
        ...(row.textElements?.length ? {textElements:row.textElements} : {}),
        ...(queuedHasAttachments(row) || row.attachmentsPending || row.storedAttachmentIds ? {
          attachmentsStored: true, storedAttachmentIds: row.storedAttachmentIds ?? queuedAttachmentIds(row),
        } : {}),
        thinking:row.thinking,
        webSearchEnabled:row.webSearchEnabled,serviceTier:row.serviceTier,background:row.background,
        ...(row.compare ? { compare: row.compare } : {}),
        request:row.request,
        ...(row.request?.outcome === "unanswered" && row.sentWith ? { sentWith: row.sentWith } : {}),
        deliveryError:row.deliveryError,deliveryReason:row.deliveryReason,note:row.note,
        steerCommand:steerIdentity(row.steerCommand)})),
  ]).filter(([, rows]) => (rows as QueuedMessage[]).length));
}

export function saveQueues(queues: Queues): void {
  if (!lockHeld) { unsaved = queues; return; }
  try {
    const saved = readSaved();
    const own = storableQueues(withoutPrivateChats(queues));
    if (Object.keys(own).length) saved[windowId] = own;
    else delete saved[windowId];
    writeSaved(saved);
  } catch {
    // Storage can be disabled or full: the rows of this window stay in memory.
  }
}

const STEER_STOPPED = "cancelled";
const STEER_FAILED = ["ended", "withdrawn"];

/** Validate stored rows. A row without a request id gets one here, so that it
 *  is stored with it before its first write to the socket. */
export function parseQueues(saved: unknown): Queues {
  if (!saved || typeof saved !== "object" || Array.isArray(saved)) return {};
  const queues: Queues = {};
  for (const [sid, rows] of Object.entries(saved)) {
    if (!Array.isArray(rows)) continue;
    const valid: QueuedMessage[] = [];
    for (const row of rows) {
      if (!row || typeof row.id !== "string" || typeof row.text !== "string"
        || !Number.isFinite(row.queuedAt) || typeof row.thinking !== "string"
        || typeof row.webSearchEnabled !== "boolean"
        || typeof row.background !== "boolean" || row.images?.length || row.docs?.length) continue;
      // Losing the recording reference must never turn its caption into a
      // plain chat.
      if (row.recording !== undefined && (!row.recording || typeof row.recording.id !== "string"
        || !row.recording.id.trim() || typeof row.recording.placeholder !== "string"
        || !row.recording.placeholder.trim())) continue;
      const command = row.steerCommand;
      if (command && (typeof command.command_id !== "string" || !command.command_id.trim())) continue;
      const textElements = readPastedElements(row.textElements);
      const { attachmentsStored, storedAttachmentIds, request: storedRequest, steerError, ...stored } = row;
      delete stored.steerReplaced;
      if (!stored.sentWith || typeof stored.sentWith !== "object" || Array.isArray(stored.sentWith)) delete stored.sentWith;
      const request = readSendRequest(storedRequest);
      const validBranch = row.branchId === null || (typeof row.branchId === "string" && row.branchId.trim());
      const owned = validBranch && (storedRequest === undefined || (request
        && (request.outcome === "unsent" || request.branchId === row.branchId)));
      const unanswered = request?.outcome === "unanswered" && row.deliveryReason !== "request_conflict";
      const reason = unanswered ? UNCONFIRMED
        : steerError === STEER_STOPPED ? STOPPED
        : typeof row.deliveryReason === "string" ? row.deliveryReason : undefined;
      valid.push({...stored, request: request ?? newSendRequest(),
        branchId: owned ? row.branchId : undefined,
        textElements: textElements.length ? textElements : undefined,
        deliveryError: !command && (row.deliveryError === true || unanswered || (storedRequest !== undefined && !request)
          || steerError === STEER_STOPPED || STEER_FAILED.includes(steerError)),
        deliveryReason: reason,
        note: typeof row.note === "string" ? row.note : undefined,
        steerCommand: steerIdentity(command),
        ...(attachmentsStored === true || Array.isArray(storedAttachmentIds) ? {
          attachmentsPending: true,
          storedAttachmentIds: Array.isArray(storedAttachmentIds) ? storedAttachmentIds : [],
        } : {})});
    }
    if (valid.length) Object.defineProperty(queues, sid, {value:valid,enumerable:true,writable:true,configurable:true});
  }
  return queues;
}

function mergeInto(target: Queues, source: Queues): void {
  for (const [sid, rows] of Object.entries(source)) {
    const seen = new Set((target[sid] ?? []).map(row => row.id));
    const fresh = rows.filter(row => !seen.has(row.id));
    if (fresh.length) {
      Object.defineProperty(target, sid, {value:[...(target[sid] ?? []), ...fresh],
        enumerable:true,writable:true,configurable:true});
    }
  }
}

/** Take over the rows of windows that are gone, oldest first. Without Web
 *  Locks no window can tell a live one from a gone one, so nothing is taken. */
export async function adoptOrphanedQueues(): Promise<Queues> {
  const locks = webLocks();
  if (!locks) return {};
  await lockGranted;
  try {
    return await locks.request(ADOPT_LOCK, async () => {
      const alive = new Set(((await locks.query()).held ?? []).map(lock => lock.name));
      const adopted: Queues = {};
      try {
        const legacy = sessionStorage.getItem(LEGACY_KEY);
        if (legacy) mergeInto(adopted, parseQueues(JSON.parse(legacy)));
      } catch { /* unreadable: nothing to take over */ }
      try {
        const saved = readSaved();
        const orphans = Object.keys(saved)
          .filter(id => id !== windowId && !alive.has(WINDOW_LOCK + id))
          .map(id => ({ id, queues: parseQueues(saved[id]) }))
          .sort((a, b) => firstQueuedAt(a.queues) - firstQueuedAt(b.queues));
        for (const orphan of orphans) {
          mergeInto(adopted, orphan.queues);
          delete saved[orphan.id];
        }
        if (orphans.length || Object.keys(adopted).length) {
          // Adopted rows become this window's before the lock is released.
          const own = parseQueues(saved[windowId]);
          mergeInto(own, adopted);
          if (Object.keys(own).length) saved[windowId] = storableQueues(own);
          writeSaved(saved);
          sessionStorage.removeItem(LEGACY_KEY);
        }
      } catch { /* disabled storage: nothing to adopt */ }
      return adopted;
    });
  } catch { return {}; }
}

function firstQueuedAt(queues: Queues): number {
  let first = Infinity;
  for (const rows of Object.values(queues)) for (const row of rows) first = Math.min(first, row.queuedAt);
  return first;
}
