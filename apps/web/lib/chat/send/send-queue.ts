"use client";

/**
 * Messages on their way to the Worker.
 *
 * Everything the composer sends takes a row here first: it is stored
 * (queue-storage.ts; its files in queued-attachment-store.ts), then written to
 * the socket under its request id, one message per conversation at a time, and
 * it leaves with the Worker's answer. The Worker starts the message or keeps it
 * until its branch is free (waiting-messages.ts), so nothing here follows the
 * end of a run. A row stays while there is no connection. One that was
 * refused, or that a Stop named, waits for the person; one that got no answer
 * is sent again under the same id once the Worker is back.
 *
 * A paired computer with an earlier version refuses a message during a run
 * (`run_active`): its row stays and goes when that conversation's run ends.
 */

import { awaitingAdmission, whenAdmissionFinished } from "./chat-admission";
import { projectRunTask } from "@/lib/chat/decisions/running-task-clear";
import { bindPendingStop, endPendingStop } from "@/lib/chat/run/pending-stop";
import { create } from "zustand";
import { adoptOrphanedQueues, saveQueues, STOPPED, UNCONFIRMED } from "./queue-storage";
import {
  clearPendingFirstAck, getPendingUserRequestId, hasPendingFirstAck, hasPendingUserText,
  rejectPendingUserText, type RejectCallback, type SendRejection,
} from "./pending-user-text";
import { newSendRequest, type SendRequest } from "./send-request";
import type { ChatAttachment } from "@/components/chat/composer/submit/send-chat-message";
import type { CompareRequest } from "@/lib/chat/compare/comparison-facts";
import type { PastedTextElement } from "./paste-elements";
import { queuedAttachmentIds, queuedFilesReady, queuedMessagePayload, snapshotQueuedAttachments, type QueuedAttachments, type QueuedRecording } from "./queued-attachments";
import { restoreQueuedAttachments, syncQueuedAttachments } from "./queued-attachment-store";
import { REPEAT_SEND, WAITING_MESSAGES, whenWorkerKnown, workerSupports } from "@/lib/net/ws/worker-capabilities";

// ponytail: `send-chat-message` imports back into this module (it records the
// per-session turn settings), so the send function is reached through a
// registered callback rather than a static import. One indirection beats
// an import cycle between a store and the socket writer.
import { settleAgentInvocation } from "@/lib/agents/settle-agent-invocation";
import { useSessionStore } from "@/lib/session-store";
import type { ComposerSettings } from "@/lib/session-store/types";

export interface SendArgs {
  /** The branch the message goes to; null for the one the server selects. */
  branchId: string | null;
  recording?: string;
  text: string;
  textElements?: PastedTextElement[];
  sessionId: string;
  thinking: string;
  webSearchEnabled: boolean;
  serviceTier?: string;
  background?: boolean;
  attachments?: ChatAttachment[];
  /** A slash command the Worker runs: no bubble before it says it is a message. */
  command?: boolean;
  compare?: CompareRequest;
  /** Into the running turn at its next step. */
  now?: boolean;
  requestId: string;
  /** An earlier write of the message got no answer. */
  repeated: boolean;
  /** The settings the earlier write went with. The Worker recognises a repeat
   *  only when it is the same message in every field. */
  sentWith?: Record<string, unknown>;
  /** Told the settings before a first write. */
  onSettings?: (settings: Record<string, unknown>) => void;
  onAck: () => void;
  onReject: RejectCallback;
}

/** False when nothing was written to the socket. */
type SendFn = (args: SendArgs) => boolean;

let sendImpl: SendFn | null = null;

/** Wired once by `send-chat-message` on module load. */
export function registerChatSender(fn: SendFn): void {
  sendImpl = fn;
}

export interface QueuedMessage extends QueuedAttachments {
  id: string;
  text: string;
  /** null names an uncreated branch. Missing provenance can never auto-send. */
  branchId?: string | null;
  /** A slash command the Worker runs. It never goes out twice by itself. */
  command?: boolean;
  /** A demonstration keeps its Worker reference and optimistic marker. */
  recording?: QueuedRecording;
  /** Pasted spans of `text` to show collapsed once it is sent. */
  textElements?: PastedTextElement[];
  /** Turn settings captured at type-time, replayed verbatim on send. */
  thinking: string;
  webSearchEnabled: boolean;
  serviceTier?: string;
  /** The models the message goes to, when it goes to several. */
  compare?: CompareRequest;
  background: boolean;
  queuedAt: number;
  /** Meant for the running turn. Not stored: that turn is over after a restart. */
  now?: boolean;
  /** The request id this message keeps until it is edited or refused. */
  request: SendRequest;
  /** The settings of the write no answer came for. A repeat has the same. */
  sentWith?: Record<string, unknown>;
  /** Written to the socket, no answer yet. */
  sending?: boolean;
  /** The Worker does not keep messages and a turn is running there. */
  busy?: boolean;
  /** Prevent automatic dispatch while the user edits this draft. */
  editing?: boolean;
  /** Not sent: waits for a retry, an edit or its removal. */
  deliveryError?: boolean;
  /** `unconfirmed`, `stopped` or the Worker's refusal code. */
  deliveryReason?: string;
  /** The Worker's words for a refusal. */
  note?: string;
  /** An unresolved IndexedDB reference. Keep it across failed reads and
   * reloads until all files are available, replaced or explicitly removed. */
  storedAttachmentIds?: string[];
  /** A read of this row's stored files is in progress. */
  attachmentsPending?: boolean;
  /** Handed to a running turn by an earlier version; what became of it is
   *  asked before the message is sent. */
  steerCommand?: { command_id: string; execution_id?: string };
}

/** What the composer hands over; the store stamps the rest. */
export type QueueDraft = Omit<QueuedMessage, "id" | "queuedAt" | "request">;

interface SendQueueState {
  /** sessionId → entries, in send order. */
  queues: Record<string, QueuedMessage[]>;
  enqueue: (sessionId: string, draft: QueueDraft) => string;
  remove: (sessionId: string, id: string) => void;
  beginEdit: (sessionId: string, id: string) => boolean;
  endEdit: (sessionId: string, id: string) => void;
  updateDraft: (sessionId: string, id: string, draft: QueuedAttachments & { text: string; assignBranch?: string }) => boolean;
  retryDraft: (sessionId: string, id: string) => void;
  removeDraft: (sessionId: string, id: string) => boolean;
  /** Remove every row the user can remove in one write, so clearing never
   *  sends a row that was about to be removed. */
  clearDrafts: (sessionId: string) => void;
  /** Send the first row that can go. No-op otherwise. */
  drain: (sessionId: string) => void;
}

const EMPTY: QueuedMessage[] = [];

/** Checkout updates the selection immediately for transcript filtering. Its
 * controls, including the branch-local permission version, arrive on load. */
export function sendBranch(settings?: Partial<ComposerSettings>): string | null | undefined {
  return settings?.branchSettingsPending ? undefined : settings?.active_branch_id ?? null;
}

export function selectedSendBranch(sessionId: string | null): string | null | undefined {
  return sessionId ? sendBranch(useSessionStore.getState().composerSettingsBySession?.[sessionId]) : null;
}

/** Whether nobody can say where `row` goes: it was written before the page
 *  knew its branch, and another one was chosen since. */
export function branchUnknown(row: QueuedMessage, selected: string | null | undefined): boolean {
  return row.branchId === undefined || (row.branchId === null && !!selected && row.request.outcome === "unsent");
}

let seq = 0;

/** Unique across windows and reloads too: the id keys the row's stored files. */
function newRowId(): string {
  return `q${++seq}_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

/** Whether `draft` is not what `row` holds: another message, under its own id. */
function edited(row: QueuedMessage, draft: QueuedAttachments & { text: string }): boolean {
  return row.text !== draft.text || queuedAttachmentIds(row).join("\n") !== queuedAttachmentIds(draft).join("\n");
}

/** A row that is being sent, asked about or edited is not changed elsewhere. */
export function lockedRow(row: QueuedMessage): boolean {
  return Boolean(row.sending || row.steerCommand || row.editing);
}

function withRows(queues: Record<string, QueuedMessage[]>, sessionId: string, rows: QueuedMessage[]): Record<string, QueuedMessage[]> {
  const next = { ...queues };
  if (rows.length) next[sessionId] = rows;
  else delete next[sessionId];
  return next;
}

function patchRow(sessionId: string, id: string, patch: Partial<QueuedMessage>): void {
  useSendQueue.setState((s) => {
    const rows = s.queues[sessionId];
    if (!rows?.some((row) => row.id === id)) return s;
    return { queues: { ...s.queues, [sessionId]: rows.map((row) => row.id === id ? { ...row, ...patch } : row) } };
  });
}

export const useSendQueue = create<SendQueueState>((set, get) => ({
  queues: {},

  enqueue: (sessionId, draft) => {
    const id = newRowId();
    set((s) => ({
      queues: {
        ...s.queues,
        [sessionId]: [
          ...(s.queues[sessionId] ?? EMPTY),
          { branchId: selectedSendBranch(sessionId), ...draft, ...snapshotQueuedAttachments(draft),
            id, queuedAt: Date.now(), request: newSendRequest() },
        ],
      },
    }));
    return id;
  },

  remove: (sessionId, id) => set((s) => {
    const rows = s.queues[sessionId];
    return rows ? { queues: withRows(s.queues, sessionId, rows.filter((row) => row.id !== id)) } : {};
  }),

  beginEdit: (sessionId, id) => {
    const row = queueFor(sessionId).find(item => item.id === id);
    if (!row || lockedRow(row) || row.attachmentsPending) return false;
    patchRow(sessionId, id, { editing: true });
    return true;
  },
  endEdit: (sessionId, id) => {
    if (queueFor(sessionId).some(item => item.id === id && item.editing)) patchRow(sessionId, id, { editing: false });
  },
  updateDraft: (sessionId, id, draft) => {
    const row = queueFor(sessionId).find(item => item.id === id);
    if (!row?.editing) return false;
    if (row.storedAttachmentIds && !queuedFilesReady(draft)) return false;
    if (!draft.text.trim() && !draft.images?.length && !draft.docs?.length && !row.recording) return false;
    // Only a reviewed, unowned draft can be explicitly queued on this
    // branch. Saving a draft for another branch never retargets it.
    const changed = edited(row, draft);
    if (row.deliveryReason === "request_conflict" && !changed) return false;
    const assign = draft.assignBranch;
    if (assign !== undefined && (!assign || row.branchId != null || selectedSendBranch(sessionId) !== assign)) return false;
    const settings = useSessionStore.getState().composerSettingsBySession?.[sessionId];
    patchRow(sessionId, id, {
      ...(assign ? {
        branchId: assign, thinking: settings?.thinking ?? "", webSearchEnabled: settings?.webSearch ?? false,
        serviceTier: settings?.fast ? "priority" : "default",
      } : {}),
      text: draft.text, ...snapshotQueuedAttachments(draft), editing: false,
      storedAttachmentIds: undefined, deliveryError: false, deliveryReason: undefined, note: undefined,
      ...(assign || changed || row.request.outcome === "refused" ? { request: newSendRequest() } : {}),
      // Edited text no longer has the pasted spans where they were recorded.
      textElements: draft.text === row.text ? row.textElements : undefined,
    });
    return true;
  },
  retryDraft: (sessionId, id) => {
    const row = queueFor(sessionId).find(item => item.id === id);
    if (!row || lockedRow(row) || row.attachmentsPending || row.deliveryReason === "request_conflict"
      || branchUnknown(row, selectedSendBranch(sessionId))) return;
    if (row.storedAttachmentIds) {
      patchRow(sessionId, id, { attachmentsPending: true, deliveryError: false });
      void restorePendingAttachments(sessionId, id);
      return;
    }
    const repeats = row.request.outcome === "unanswered" && workerSupports(REPEAT_SEND) !== false;
    patchRow(sessionId, id, {
      deliveryError: false, deliveryReason: undefined, note: undefined,
      ...(row.request.outcome === "unsent" || repeats ? {} : { request: newSendRequest() }),
    });
    get().drain(sessionId);
  },
  removeDraft: (sessionId, id) => {
    const row = queueFor(sessionId).find(item => item.id === id);
    if (!row || lockedRow(row)) return false;
    get().remove(sessionId, id);
    get().drain(sessionId);
    return true;
  },
  clearDrafts: (sessionId) => {
    const rows = queueFor(sessionId);
    const kept = rows.filter(lockedRow);
    if (kept.length < rows.length) set((s) => ({ queues: withRows(s.queues, sessionId, kept) }));
  },

  drain: (sessionId) => {
    const waits = workerSupports(WAITING_MESSAGES);
    // The Worker's announcement and the answer to the message before each
    // drain again.
    if (!sendImpl || waits === undefined || hasPendingFirstAck(sessionId) || awaitingAdmission(sessionId)) return;
    if (waits) for (const row of queueFor(sessionId)) if (row.steerCommand) void askEarlierSteer(sessionId, row);
    const selected = selectedSendBranch(sessionId);
    const row = queueFor(sessionId).find((item) => {
      if (item.deliveryError || item.steerCommand || branchUnknown(item, selected)) return false;
      if (item.branchId === null) return selected === null || item.request.outcome === "unanswered";
      // A Worker that keeps no messages takes one only for the branch selected there.
      return (waits && !item.busy) || item.branchId === selected;
    });
    // The rows go in order: one being edited, sent or read back holds the rest.
    if (!row || row.editing || row.sending || row.attachmentsPending) return;
    if ((row.busy || !waits) && !row.command && useSessionStore.getState().runningTasks[sessionId]) return;
    const { request, branchId = null } = row;
    // Stored before the write: whatever happens now, the id is known.
    patchRow(sessionId, row.id, { sending: true, busy: false, request: { ...request, branchId, outcome: "unanswered" } });
    const { attachments, ...payload } = queuedMessagePayload(row);
    const written = sendImpl({
      ...payload, ...(attachments.length ? { attachments } : {}),
      branchId, sessionId, requestId: request.requestId, repeated: request.outcome === "unanswered",
      ...(request.outcome === "unanswered" && row.sentWith ? { sentWith: row.sentWith } : {}),
      onSettings: (sentWith) => patchRow(sessionId, row.id, { sentWith }),
      thinking: row.thinking, webSearchEnabled: row.webSearchEnabled, serviceTier: row.serviceTier, background: row.background,
      ...(row.textElements?.length ? { textElements: row.textElements } : {}),
      ...(row.command ? { command: true } : {}),
      ...(row.compare ? { compare: row.compare } : {}),
      ...(row.now ? { now: true } : {}),
      onAck: () => get().remove(sessionId, row.id),
      onReject: (rejection) => rejectRow(sessionId, row.id, rejection),
    });
    if (!written) patchRow(sessionId, row.id, { sending: false, request });
  },
}));

/** The message was not taken. */
function rejectRow(sessionId: string, id: string, { code, detail, request }: SendRejection): void {
  if (code === "session_deleted") {
    useSendQueue.getState().remove(sessionId, id);
  } else if (code === "run_active") {
    patchRow(sessionId, id, { sending: false, busy: true, ...(request ? { request: { ...request, outcome: "unsent" } } : {}) });
  } else {
    patchRow(sessionId, id, {
      sending: false, deliveryError: true, note: detail, ...(request ? { request } : {}),
      deliveryReason: request?.outcome === "unanswered" ? UNCONFIRMED : code,
    });
  }
}

// Every write, the store's own actions and the helpers below alike, is saved.
useSendQueue.subscribe((state, previous) => {
  if (state.queues === previous.queues) return;
  saveQueues(state.queues);
  void syncQueuedAttachments(previous.queues, state.queues);
});

whenAdmissionFinished((sessionId) => queueMicrotask(() => useSendQueue.getState().drain(sessionId)));

/** The Worker is known: what waited for it goes. */
function resendUnconfirmed(): void {
  for (const [sessionId, rows] of Object.entries(useSendQueue.getState().queues)) {
    // Sent again unchanged, the Worker recognises the message it has. What a
    // command did cannot be told that way, so it waits for the person.
    const again = (row: QueuedMessage) => row.deliveryError && row.deliveryReason === UNCONFIRMED
      && row.request.outcome === "unanswered" && !row.command && !lockedRow(row) && !(row.storedAttachmentIds && !row.attachmentsPending);
    if (workerSupports(REPEAT_SEND)) {
      for (const row of rows.filter(again)) patchRow(sessionId, row.id, { deliveryError: false, deliveryReason: undefined });
    }
    useSendQueue.getState().drain(sessionId);
  }
}
whenWorkerKnown(resendUnconfirmed);

// A conversation opened before the page could read it has no branch yet. What
// was queued for it then goes to the first branch the Worker names. A switch
// made meanwhile leaves the choice to the user: `sendBranch` is undefined
// until the branch switched to is read, and then it is not the first.
useSessionStore.subscribe((state, previous) => {
  if (state.composerSettingsBySession === previous.composerSettingsBySession) return;
  for (const sessionId of Object.keys(useSendQueue.getState().queues)) {
    const branch = sendBranch(state.composerSettingsBySession[sessionId]);
    const before = sendBranch(previous.composerSettingsBySession[sessionId]);
    if (branch === before) continue;
    // The receipt of a first send on its way says where that one went.
    const first = lastSend.get(sessionId);
    const awaited = first?.branchId === null && first.requestId === getPendingUserRequestId(sessionId);
    if (branch && before === null && !awaited) assignQueuedBranch(sessionId, branch);
    queueMicrotask(() => useSendQueue.getState().drain(sessionId));
  }
});

/** Give restored rows their files back, then let the session drain. A row
 *  whose files are gone keeps its text and waits for an explicit retry. */
export async function restorePendingAttachments(sessionId: string, onlyId?: string): Promise<void> {
  const pending = queueFor(sessionId).filter(row => row.attachmentsPending && (onlyId === undefined || row.id === onlyId));
  for (const row of pending) {
    const files = await restoreQueuedAttachments(row.id, row.storedAttachmentIds);
    const current = queueFor(sessionId).find(item => item.id === row.id);
    if (!current?.attachmentsPending || current.storedAttachmentIds !== row.storedAttachmentIds) continue;
    patchRow(sessionId, row.id, files
      ? { ...files, attachmentsPending: false, storedAttachmentIds: undefined }
      : { attachmentsPending: false, storedAttachmentIds: current.storedAttachmentIds ?? [], deliveryError: true });
    if (files && onlyId) useSendQueue.getState().retryDraft(sessionId, row.id);
  }
  if (pending.length) useSendQueue.getState().drain(sessionId);
}

// Rows a reload or restart left behind join this window's queues.
if (typeof window !== "undefined") {
  void adoptOrphanedQueues().then((adopted) => {
    const sessions = Object.keys(adopted);
    if (!sessions.length) return;
    useSendQueue.setState((s) => {
      const queues = { ...s.queues };
      for (const sid of sessions) {
        const ids = new Set((queues[sid] ?? EMPTY).map((row) => row.id));
        queues[sid] = [...adopted[sid].filter((row) => !ids.has(row.id)), ...(queues[sid] ?? EMPTY)];
      }
      return { queues };
    });
    for (const sid of sessions) void restorePendingAttachments(sid);
    if (workerSupports(WAITING_MESSAGES) !== undefined) resendUnconfirmed();
  });
}

const STEER_ASK_MS = 15_000;
/** Commands asked about now, or to be asked about again. */
const askedSteers = new Set<string>();

/** A message an earlier version gave to a running turn: take it back, so that
 *  it can be sent as any other, or learn that the turn has it. */
async function askEarlierSteer(sessionId: string, row: QueuedMessage): Promise<void> {
  const commandId = row.steerCommand!.command_id;
  if (askedSteers.has(commandId)) return;
  askedSteers.add(commandId);
  type Answer = { withdrawn: boolean; status?: string; rejection?: string | null };
  const answer: Answer | null = await import("@/lib/net/execution/execution-client").then(
    ({ withdrawExecutionCommand }) => withdrawExecutionCommand(commandId, undefined, sessionId).then(
      ({ withdrawn, command }) => ({ withdrawn, status: command.status, rejection: command.rejection_code }),
      (error: { status?: number }) => error?.status === 404 ? { withdrawn: false, status: "unknown" } : null,
    ));
  if (!answer || answer.status === "applying") {
    setTimeout(() => {
      askedSteers.delete(commandId);
      useSendQueue.getState().drain(sessionId);
    }, STEER_ASK_MS);
    return;
  }
  askedSteers.delete(commandId);
  if (!answer.withdrawn && (answer.status === "applied" || answer.status === "accepted")) {
    useSendQueue.getState().remove(sessionId, row.id);
    return;
  }
  const stopped = row.deliveryReason === STOPPED || answer.rejection === "superseded_by_cancel";
  patchRow(sessionId, row.id, {
    steerCommand: undefined, deliveryReason: stopped ? STOPPED : undefined,
    deliveryError: stopped || answer.status === "unknown" || (!answer.withdrawn && answer.rejection === "withdrawn"),
  });
  useSendQueue.getState().drain(sessionId);
}

/** Put a message in the queue and send it if it can go now. Callers must
 *  supply the attachment snapshots when files are present. */
export function enqueueMessage(
  sessionId: string,
  draft: QueueDraft,
  attachmentCount = 0,
): string | null {
  if (attachmentCount > (draft.images?.length ?? 0) + (draft.docs?.length ?? 0)) return null;
  const id = useSendQueue.getState().enqueue(sessionId, draft);
  useSendQueue.getState().drain(sessionId);
  return id;
}

/** The Worker has the message `requestId` names, in the transcript or on its
 *  list: its row goes. One being edited is another message by now. */
export function settleDelivered(sessionId: string, requestId: string): void {
  const row = queueFor(sessionId).find((item) =>
    !item.editing && (item.request.requestId === requestId || item.steerCommand?.command_id === requestId));
  if (!row) return;
  useSendQueue.getState().remove(sessionId, row.id);
  // Accepted without its answer, which would have bound the draft's Agent.
  if (row.request.outcome === "unanswered") settleAgentInvocation(sessionId);
}

/** Whether a message of the conversation may have been accepted unanswered. */
export function hasUnansweredSend(sessionId: string): boolean {
  return queueFor(sessionId).some((row) => row.request.outcome === "unanswered");
}

/** Deleted conversations take their queued rows, stored files and sends in
 *  flight with them. */
export function forgetQueuedSends(sessionIds: readonly string[]): void {
  useSendQueue.setState((s) => {
    if (!sessionIds.some((id) => s.queues[id])) return s;
    const queues = { ...s.queues };
    for (const id of sessionIds) delete queues[id];
    return { queues };
  });
  for (const id of sessionIds) {
    clearPendingFirstAck(id);
    rejectPendingUserText(id, { code: "session_deleted" });
    endPendingStop(id);
    runStateAsked.delete(id);
    lastSend.delete(id);
  }
}

/** The server does not know the conversation now: one of another computer
 *  that is not connected yet, or one deleted while this window was offline.
 *  Its rows keep their text and files, and only an explicit retry sends one. */
export function parkQueuedSends(sessionId: string): void {
  for (const row of queueFor(sessionId)) {
    if (!row.deliveryError && !lockedRow(row)) patchRow(sessionId, row.id, { deliveryError: true });
  }
}

/** Non-reactive read for imperative call sites. */
export function queueFor(sessionId: string): QueuedMessage[] {
  return useSendQueue.getState().queues[sessionId] ?? EMPTY;
}

/** Take the run state a load or a `run_state` frame carries: an active turn
 *  gives the running slot the ids of the turn the server named (a clear only
 *  idles a slot it names), an idle conversation frees it. */
export function reconcileAfterSessionLoad(
  sessionId: string,
  runActive: boolean,
  runTask?: { msg_id?: string; execution_id?: string; status_version?: number; op_kind?: string; op_id?: string } | null,
): void {
  const sessions = useSessionStore.getState();
  const pending = sessions.runningTasks[sessionId];
  // A delayed load cannot speak for a send whose ACK is still on its way.
  if (pending?.client_request_id && !pending.msg_id && !pending.execution_id && awaitingAck(sessionId)) return;
  if (!runActive) {
    endPendingStop(sessionId);
    sessions.setRunningTaskFor(sessionId, null);
    return;
  }
  if (!runTask) {
    if (!pending) sessions.setRunningTaskFor(sessionId, projectRunTask(sessionId, pending, {}));
    return;
  }
  // The stopped turn is still unwinding: the composer stays released.
  if (bindPendingStop(sessionId, runTask, "run") === "stopping") return;
  sessions.setRunningTaskFor(sessionId, projectRunTask(sessionId, pending, runTask));
}

/** Sessions whose id-less running slot was asked about; they are asked
 *  again only when something says the run may have changed. */
const runStateAsked = new Set<string>();
let runStateAskedFollowsStore = false;

/** run_active identifies a different running turn but omits its IDs.
 * Use the same unnamed slot as an active snapshot: the refused row then
 * waits for the end of that turn, even if Stop removed the rejected send's
 * placeholder. Never let that slot retain the refused request ID. */
export function observeBusyRefusal(sessionId: string, requestId?: string): void {
  if (awaitingAck(sessionId)) return;
  const store = useSessionStore.getState();
  const current = store.runningTasks[sessionId];
  if (current?.msg_id || current?.execution_id || current?.op_id) return;
  if (current?.client_request_id && current.client_request_id !== requestId) return;
  if (!current && !queueFor(sessionId).some((row) => row.busy)) return;
  store.setRunningTaskFor(sessionId, projectRunTask(sessionId, undefined, {}));
}

/** A running slot with neither id (an active run reported without them, a
 *  legacy setRunning(true)) matches no running_task_clear, so the session
 *  would look busy for good. The session store calls this for every such
 *  write: once the writes of this turn of the event loop are in, ask the
 *  server, whose reply names the turn or reports the session idle. A
 *  just-sent message holds the same slot until its ack and is left alone.
 *  A reply that is itself an id-less slot is not asked about again: the
 *  next ask comes when the session's run may have changed
 *  (`runStateMayHaveChanged`: a running_task_clear the slot could not
 *  match) or after a reconnect, which asks every session shown running
 *  (lib/chat/run/running-sessions.ts). With the socket down nothing is
 *  asked. Nothing asks on a timer. */
export function recheckRunState(sessionId: string): void {
  if (runStateAsked.has(sessionId)) return;
  runStateAsked.add(sessionId);
  followRunStateAsks();
  queueMicrotask(() => {
    const task = useSessionStore.getState().runningTasks[sessionId];
    if (!task || task.msg_id || task.execution_id || awaitingAck(sessionId)) {
      runStateAsked.delete(sessionId);
      return;
    }
    void import("@/lib/net/ws/socket").then(({ getSocket }) => {
      const socket = getSocket();
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ action: "get_run_state", session_id: sessionId }));
      } else {
        runStateAsked.delete(sessionId);
      }
    });
  });
}

/** A sent message holds the id-less slot until its ack, which writes the
 *  slot again (and asks then, if it is still id-less). */
function awaitingAck(sessionId: string): boolean {
  return hasPendingFirstAck(sessionId) || hasPendingUserText(sessionId);
}

/** The session's run may have changed (a running_task_clear its id-less
 *  slot could not match): ask about the slot once more. */
export function runStateMayHaveChanged(sessionId: string): void {
  if (!runStateAsked.delete(sessionId)) return;
  const task = useSessionStore.getState().runningTasks[sessionId];
  if (task && !task.msg_id && !task.execution_id) recheckRunState(sessionId);
}

/** A slot that cleared or now names its turn, or a socket that came back
 *  (whose own asks cover every running session), ends the wait. */
function followRunStateAsks(): void {
  if (runStateAskedFollowsStore) return;
  runStateAskedFollowsStore = true;
  useSessionStore.subscribe((state, previous) => {
    if (!runStateAsked.size) return;
    if (state.wsStatus === "open" && previous.wsStatus !== "open") {
      runStateAsked.clear();
      return;
    }
    if (state.runningTasks === previous.runningTasks) return;
    for (const sessionId of [...runStateAsked]) {
      const task = state.runningTasks[sessionId];
      if (!task || task.msg_id || task.execution_id) runStateAsked.delete(sessionId);
    }
  });
}

/** Branch and turn settings of the last outgoing send per session. */
type SendSettings = Pick<QueueDraft, "thinking" | "webSearchEnabled" | "serviceTier" | "background">;
const defaults: SendSettings = { thinking: "medium", webSearchEnabled: false, background: false };
const lastSend = new Map<string, { requestId: string; branchId: string | null; settings: SendSettings }>();

export function rememberSendSettings(
  sessionId: string, requestId: string, branchId: string | null, settings: SendSettings,
): void {
  lastSend.set(sessionId, { requestId, branchId, settings });
}

/** Capture before resolving mentions. While a first send is on its way, only
 * its receipt may turn a provisional destination into a branch. */
export function captureSendBranch(sessionId: string | null): () => string | null | undefined {
  const branchId = selectedSendBranch(sessionId);
  const first = branchId === null && sessionId ? lastSend.get(sessionId) : undefined;
  if (first && sessionId && first.branchId === null && first.requestId === getPendingUserRequestId(sessionId)) {
    return () => first.branchId;
  }
  return () => branchId;
}

export function admitSendBranch(sessionId: string, requestId: string | undefined, branchId: unknown): void {
  if (typeof branchId !== "string" || !branchId.trim() || !requestId || requestId !== getPendingUserRequestId(sessionId)) return;
  const first = lastSend.get(sessionId);
  if (!first || first.requestId !== requestId || first.branchId !== null) return;
  first.branchId = branchId;
  if (selectedSendBranch(sessionId) === null) {
    useSessionStore.getState().setComposerSettings({ active_branch_id: branchId }, sessionId);
  }
  assignQueuedBranch(sessionId, branchId);
}

/** Put what was queued before the conversation had a known branch on `branchId`. */
function assignQueuedBranch(sessionId: string, branchId: string): void {
  useSendQueue.setState(s => {
    const rows = s.queues[sessionId];
    const provisional = (row: QueuedMessage) => row.branchId === null && row.request?.outcome === "unsent";
    if (!rows?.some(provisional)) return s;
    return { queues: { ...s.queues, [sessionId]: rows.map(row =>
      provisional(row) ? { ...row, branchId } : row) } };
  });
}

/** Send `text` as the user's next message in `sessionId` from something
 *  shown in the transcript (a button in a reply's visual): it takes the
 *  queue, so the Worker starts it now when the conversation is idle and at
 *  its turn otherwise, with the settings of this window's last send there. */
export function sendFromTranscript(sessionId: string, text: string): string | null {
  return sendFromOutside(sessionId, text);
}

/** Send `text`, with any attachments, as the user's next message in
 *  `sessionId` from outside its composer (a web tab's annotate notes),
 *  the same way as sendFromTranscript. */
export function sendFromOutside(sessionId: string, text: string, attachments: QueuedAttachments = {}): string | null {
  const previous = lastSend.get(sessionId);
  const branchId = selectedSendBranch(sessionId);
  if (branchId === undefined) return null;
  const settings = previous?.branchId === branchId ? previous.settings : defaults;
  return enqueueMessage(sessionId, { ...settings, text, ...attachments, branchId });
}
