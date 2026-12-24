/**
 * The request id of a message from its first submit to a definite answer.
 *
 * A send that ends without its ACK gives its content back: to the composer's
 * draft (recorded here) or to its queue row (`QueuedMessage.request`). A
 * refused send did not run. One whose connection closed may have been
 * accepted all the same: the server's row for its id takes the returned
 * content away again, and sending that content unchanged repeats the id, so
 * the Worker recognises the send it already has (`turn_repeat.py`).
 *
 * Records of drafts are kept in localStorage, as the drafts themselves are,
 * so a reload does not turn an unanswered send into a new one.
 */
import { REPEAT_SEND, workerSupports } from "../../net/ws/worker-capabilities.ts";
import { readLocal, removeLocal, writeLocal } from "../../storage/local-storage.ts";
import { isPrivateChat } from "../private-chats.ts";

export interface SendRequest {
  requestId: string;
  /** The branch the send named; null when the client did not know it. */
  branchId: string | null;
  /** `unsent`: no frame carried the id yet. `unanswered`: one did and no
   *  answer came. `refused`: the message did not run, or a Stop named it, so
   *  sending it again is a new request. */
  outcome: "unsent" | "unanswered" | "refused";
}

/** The controls a composer's send carries. */
export interface SendSettings {
  thinking: string;
  webSearch: boolean;
  serviceTier: string;
  /** Null until the conversation's stored value was read. */
  permission: string | null;
  sandbox: boolean | null;
  agent: string | null;
  /** The models of a comparison, as JSON; null for a message to one. */
  compare?: string | null;
}

/** What a rejected send put back into a composer. */
export interface ReturnedDraft {
  text: string;
  fileIds: string[];
  recording: string | null;
  settings: SendSettings;
}

/** What a mounted composer holds beside the draft text. */
export interface ComposerContents {
  /** Null while the chat's stored files are still being read. */
  fileIds: (sessionId: string) => string[] | null;
  recording: () => string | null;
  /** Take the draft's files and recording out of the composer. */
  clear: (sessionId: string, draft: ReturnedDraft) => void;
}

/** The composer drafts of the session store, which this module cannot
 *  import: the store imports the pending sends. */
export interface DraftTexts {
  read: (sessionId: string) => string;
  clear: (sessionId: string) => void;
}

interface ReturnedRecord extends SendRequest {
  sessionId: string;
  draft?: ReturnedDraft;
  /** The server has it, but the composer's files were still being read. */
  delivered?: boolean;
}

const STORAGE_KEY = "openprogram.returned-sends.v1";
/** Beyond this the oldest lose only the match with their send. */
const MAX_RECORDS = 50;

export function newSendRequest(): SendRequest {
  return { requestId: crypto.randomUUID(), branchId: null, outcome: "unsent" };
}

/** A retry can name only the branch of the original send. An unanswered
 *  send also waits for the current socket's repeat capability. */
export function requestIdFor(request: SendRequest | undefined, branchId: string | null): string | undefined {
  if (!request) return crypto.randomUUID();
  if (request.outcome === "unsent") return request.requestId;
  if (request.branchId !== branchId || awaitsRepeatSupport(request)) return undefined;
  return request.outcome === "unanswered" && workerSupports(REPEAT_SEND) ? request.requestId : crypto.randomUUID();
}

/** Whether sending has to wait for the Worker's announcement: until then
 *  nobody can say if repeating the id is understood. */
export function awaitsRepeatSupport(request: SendRequest | undefined): boolean {
  return request?.outcome === "unanswered" && workerSupports(REPEAT_SEND) === undefined;
}

/** The original turn may already be running. Worker capabilities govern
 *  request ID reuse, but cannot establish whether the first attempt ran. */
export function mayBeRunning(request: SendRequest | undefined): boolean {
  return request?.outcome === "unanswered";
}

export function readSendRequest(value: unknown): SendRequest | undefined {
  const request = value as SendRequest | null | undefined;
  if (!request || typeof request.requestId !== "string" || !request.requestId || request.requestId.length > 128
    || (request.branchId !== null && (typeof request.branchId !== "string" || !request.branchId.trim()))
    || !["unsent", "unanswered", "refused"].includes(request.outcome)) return undefined;
  return { requestId: request.requestId, branchId: request.branchId, outcome: request.outcome };
}

/** A request id alone must never clear another conversation's draft or
 *  the same conversation's draft on a different branch. */
function keyFor(sessionId: string, branchId: string | null, requestId: string): string {
  return JSON.stringify([sessionId, branchId, requestId]);
}

function recordKey(record: ReturnedRecord): string {
  return keyFor(record.sessionId, record.branchId, record.requestId);
}

function readStored(): Map<string, ReturnedRecord> {
  const records = new Map<string, ReturnedRecord>();
  try {
    const stored: unknown = JSON.parse(readLocal(STORAGE_KEY) ?? "{}");
    if (!stored || typeof stored !== "object" || Array.isArray(stored)) return records;
    for (const value of Object.values(stored) as ReturnedRecord[]) {
      const request = readSendRequest(value);
      const draft = value?.draft;
      if (request?.outcome !== "unanswered" || typeof value.sessionId !== "string" || !value.sessionId
        || typeof draft?.text !== "string" || !Array.isArray(draft.fileIds) || !draft.settings) continue;
      const record = { ...request, sessionId: value.sessionId, draft };
      records.set(recordKey(record), record);
    }
  } catch { /* Storage can be disabled. Keep the records held in this window. */ }
  return records;
}

let held: Map<string, ReturnedRecord> | null = null;

function records(): Map<string, ReturnedRecord> {
  return held ??= readStored();
}

/** A chat may have moved here from another window. */
function adoptStored(): void {
  const all = records();
  for (const [key, value] of readStored()) if (!all.has(key)) all.set(key, value);
}

/** Store the updated records, retaining those of other windows. */
function store(keys: Iterable<string>): void {
  const stored = readStored();
  for (const key of keys) {
    const record = records().get(key);
    if (record?.draft && record.outcome === "unanswered" && !isPrivateChat(record.sessionId)) stored.set(key, record);
    else stored.delete(key);
  }
  const kept = [...stored].slice(-MAX_RECORDS);
  if (kept.length) writeLocal(STORAGE_KEY, JSON.stringify(Object.fromEntries(kept)));
  else removeLocal(STORAGE_KEY);
}

const composers = new Map<string, ComposerContents>();

/** A mounted composer shows `sessionId`. Returns its release. */
export function holdComposer(sessionId: string, contents: ComposerContents): () => void {
  composers.set(sessionId, contents);
  return () => {
    if (composers.get(sessionId) === contents) composers.delete(sessionId);
  };
}

function sameIds(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((id) => right.includes(id));
}

/** Another value the user chose. A stored value read since the send is the
 *  one it already ran under. */
function sameSettings(left: SendSettings, right: SendSettings): boolean {
  const known = <T>(a: T | null, b: T | null) => a === null || b === null || a === b;
  return left.thinking === right.thinking && left.webSearch === right.webSearch
    && left.serviceTier === right.serviceTier && left.agent === right.agent
    && (left.compare ?? null) === (right.compare ?? null)
    && known(left.permission, right.permission) && known(left.sandbox, right.sandbox);
}

/** Whether the composer still holds exactly the returned draft. Undefined
 *  when its files cannot be told yet. */
function unedited(record: ReturnedRecord, drafts: DraftTexts): boolean | undefined {
  const { draft, sessionId } = record;
  if (!draft || drafts.read(sessionId) !== draft.text) return false;
  const composer = composers.get(sessionId);
  const fileIds = composer?.fileIds(sessionId);
  if (!composer || !fileIds) return draft.fileIds.length || draft.recording ? undefined : true;
  return sameIds(fileIds, draft.fileIds) && composer.recording() === draft.recording;
}

function withdraw(record: ReturnedRecord, drafts: DraftTexts): void {
  drafts.clear(record.sessionId);
  composers.get(record.sessionId)?.clear(record.sessionId, record.draft!);
}

export function noteReturnedSend(record: ReturnedRecord): void {
  const all = records();
  const key = recordKey(record);
  all.delete(key);
  all.set(key, record);
  const dropped = [...all.keys()].slice(0, Math.max(0, all.size - MAX_RECORDS));
  for (const id of dropped) all.delete(id);
  store([key, ...dropped]);
}

/** Match an unchanged draft on the selected branch first. A match on a
 *  different branch lets the composer block an unedited cross-branch send. */
export function unansweredDraft(
  sessionId: string | null, branchId: string | null | undefined, now: ReturnedDraft,
): SendRequest | undefined {
  if (!sessionId) return undefined;
  adoptStored();
  let other: SendRequest | undefined;
  for (const record of [...records().values()].reverse()) {
    const { draft } = record;
    if (record.sessionId !== sessionId || record.outcome !== "unanswered" || !draft) continue;
    if (draft.text !== now.text || draft.recording !== now.recording || !sameIds(draft.fileIds, now.fileIds)) continue;
    // Checkout also loads the destination's controls. Those differences
    // alone are not an edit of the original branch's message.
    if (record.branchId !== branchId) other ??= readSendRequest(record);
    else if (sameSettings(draft.settings, now.settings)) return readSendRequest(record);
  }
  return other;
}

/** Whether a send of the conversation may have been accepted unanswered. */
export function hasUnansweredSend(sessionId: string): boolean {
  return [...records().values()].some((record) => record.sessionId === sessionId && record.outcome === "unanswered");
}

/** The server has the send: its unedited copy leaves the composer. False
 *  when no returned send has the id. */
export function settleReturnedSend(
  sessionId: string, branchId: string | null, requestId: string, drafts: DraftTexts,
): boolean {
  const key = keyFor(sessionId, branchId, requestId);
  const record = records().get(key);
  if (!record) return false;
  const same = unedited(record, drafts);
  if (same === undefined) {
    // Told once the files are read back (`deliveredDrafts`); until then a
    // resend still finds its id.
    record.delivered = true;
    return true;
  }
  if (same) withdraw(record, drafts);
  records().delete(key);
  store([key]);
  return true;
}

/** The ids of the conversation's delivered sends whose returned draft could
 *  not be compared yet. */
export function deliveredDrafts(sessionId: string, branchId: string | null): string[] {
  return [...records().values()]
    .filter((record) => record.sessionId === sessionId && record.branchId === branchId && record.delivered)
    .map(({ requestId }) => requestId);
}

/** The Retry button takes only the returned draft owned by this exact
 *  request. Without a record the queue must verify its original target. */
export function takeReturnedSend(
  sessionId: string, branchId: string | null, requestId: string, drafts: DraftTexts,
): SendRequest | undefined {
  const key = keyFor(sessionId, branchId, requestId);
  const record = records().get(key);
  if (!record) return undefined;
  if (unedited(record, drafts)) withdraw(record, drafts);
  records().delete(key);
  store([key]);
  return readSendRequest(record);
}

/** A composer sent its draft. The "Not sent" row of an earlier send can
 *  still repeat that one. Other branches keep their returned drafts. */
export function forgetReturnedDrafts(sessionId: string | null, branchId: string | null | undefined): void {
  const own = [...records().values()].filter((record) =>
    record.sessionId === sessionId && record.branchId === branchId && record.draft);
  for (const record of own) delete record.draft;
  if (own.length) store(own.map(recordKey));
}

/** The conversation is gone. */
export function forgetReturnedSends(sessionIds: readonly string[]): void {
  if (!sessionIds.length) return;
  adoptStored();
  const sessions = new Set(sessionIds);
  const keys = [...records().values()].filter((record) => sessions.has(record.sessionId)).map(recordKey);
  for (const key of keys) records().delete(key);
  if (keys.length) store(keys);
}
