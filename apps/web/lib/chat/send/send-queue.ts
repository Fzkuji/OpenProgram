"use client";

/**
 * Client-side send queue — "type while it runs".
 *
 * A message typed while the session's turn is still running is parked
 * here instead of being dropped (the backend rejects a concurrent
 * `chat` with `code:"run_active"`). The entries render as dimmed
 * "queued" bubbles above the composer and drain one at a time: when
 * a session's running task clears, the head entry is sent as an
 * ordinary turn.
 *
 * Rows survive a reload, a closed window and an App restart until they are
 * sent (queue-storage.ts); their files are kept in IndexedDB
 * (queued-attachment-store.ts) and read back before the row can send.
 * Each row stays on its original branch within the conversation queue.
 */

import { awaitingAdmission } from "./chat-admission";
import { projectRunTask } from "@/lib/chat/decisions/running-task-clear";
import { bindPendingStop, finishStopHold, startStopHold, stopHolds, type StopHold } from "@/lib/chat/run/pending-stop";
import { create } from "zustand";
import { adoptOrphanedQueues, saveQueues } from "./queue-storage";
import {
  clearPendingFirstAck, getPendingUserRequestId, hasPendingFirstAck, hasPendingUserText,
  rejectPendingUserText, type RejectCallback,
} from "./pending-user-text";
import {
  awaitsRepeatSupport, deliveredDrafts, forgetReturnedSends, newSendRequest, settleReturnedSend, takeReturnedSend,
  type DraftTexts, type SendRequest,
} from "./returned-sends";
import type { ChatAttachment } from "@/components/chat/composer/submit/send-chat-message";
import type { CompareRequest } from "@/lib/chat/compare/comparison-facts";
import type { PastedTextElement } from "./paste-elements";
import { queuedAttachmentIds, queuedFilesReady, queuedHasAttachments, queuedMessagePayload, snapshotQueuedAttachments, type QueuedAttachments, type QueuedRecording } from "./queued-attachments";
import {
  holdQueuedAttachments, releaseQueuedAttachments, releaseSessionAttachments, restoreQueuedAttachments, syncQueuedAttachments,
} from "./queued-attachment-store";
import type { ExecutionCommand } from "@/lib/execution/execution-debugger";

// ponytail: `send-chat-message` imports back into this module (it records the
// per-session turn settings), so the send function is reached through a
// registered callback rather than a static import. One indirection beats
// an import cycle between a store and the socket writer.
import { settleAgentInvocation } from "@/lib/agents/settle-agent-invocation";
import { useSessionStore } from "@/lib/session-store";
import type { ComposerSettings, RunningTask } from "@/lib/session-store/types";

type SendFn = (args: {
  branchId?: string | null;
  recording?: string;
  text: string;
  textElements?: PastedTextElement[];
  sessionId: string | null;
  thinking: string;
  webSearchEnabled: boolean;
  serviceTier?: string;
  background?: boolean;
  attachments?: ChatAttachment[];
  hasAttachments?: boolean;
  onAck?: () => void;
  onReject?: RejectCallback;
  request?: SendRequest;
  compare?: CompareRequest;
}) => boolean;

let sendImpl: SendFn | null = null;

/** Wired once by `send-chat-message` on module load. */
export function registerChatSender(fn: SendFn): void {
  sendImpl = fn;
}

export interface QueuedMessage extends QueuedAttachments {
  /** null names an uncreated branch. Missing provenance can never auto-send. */
  branchId?: string | null;
  /** A refused demonstration keeps its Worker reference and optimistic marker. */
  recording?: QueuedRecording;
  /** Prevent automatic dispatch while the user edits this draft. */
  editing?: boolean;
  deliveryError?: boolean;
  /** A conflict needs an edit. An uncertain delivery can only retry its original ID. */
  deliveryReason?: "unconfirmed" | "request_conflict";
  /** The request id this message keeps until it is edited or refused. */
  request?: SendRequest;

  id: string;
  text: string;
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
  /** An unresolved IndexedDB reference. Keep it across failed reads and
   * reloads until all files are available, replaced or explicitly removed. */
  storedAttachmentIds?: string[];
  /** A read of this row's stored files is in progress. */
  attachmentsPending?: boolean;
  /** A steer request is in flight; drain must wait for its acknowledgement. */
  injecting?: boolean;
  /** Immutable receipt identity. Attachment bytes stay in IndexedDB. */
  steerCommand?: Omit<ExecutionCommand, "payload">;
  /** Another turn was observed before this command's receipt arrived. */
  steerReplaced?: boolean;
  steerError?: "unconfirmed" | "unavailable" | "too_long" | "retry" | "cancelled" | "ended" | "withdrawn";
}

/** What the composer hands over; the store stamps id + queuedAt. */
export type QueueDraft = Omit<QueuedMessage, "id" | "queuedAt">;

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
  /** Remove every row the user can remove (not one being edited or whose
   *  steer delivery is in flight) in one write, so clearing never drains a
   *  row that was about to be removed. Returns how many were removed. */
  clearDrafts: (sessionId: string) => number;
  /** Put rows in the order of `ids` (a drag in the queue card). Rows that
   *  left the queue meanwhile are skipped; rows not named keep their place
   *  after the named ones. Rows being delivered or edited never move. */
  reorder: (sessionId: string, ids: readonly string[]) => void;
  setInjecting: (sessionId: string, id: string, injecting: boolean) => void;
  setSteering: (sessionId: string, id: string, patch: Partial<Pick<QueuedMessage, "injecting" | "steerCommand" | "steerError" | "steerReplaced">>) => void;
  /** Send the first sendable entry if the session is idle. No-op otherwise. */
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

/** A recovered row with no known destination is never a new-chat draft. */
export function ownsSendBranch(row: Pick<QueuedMessage, "branchId">, branch: string | null | undefined): boolean {
  return branch !== undefined && row.branchId === branch;
}

// A queued message outranks an automatic Goal continuation, but the server
// cannot see this queue. Tell it when a conversation's queue fills or is
// emptied without sending; a drain's send is the server's own signal.
const draining = new Set<string>();
function hintGoalQueue(before: Record<string, QueuedMessage[]>, after: Record<string, QueuedMessage[]>): void {
  for (const sessionId of new Set([...Object.keys(before), ...Object.keys(after)])) {
    const waiting = Boolean(after[sessionId]?.length);
    if (waiting === Boolean(before[sessionId]?.length) || (!waiting && draining.has(sessionId))) continue;
    void import("@/lib/net/api")
      .then(({ api }) => api.setGoalQueueWaiting(sessionId, waiting))
      .catch(() => {});
  }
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

/** A row that waits for the user (retry or edit) before it can go out. */
function parkedRow(row: QueuedMessage): boolean {
  // An uncertain delivery stays locked, but must not block a separate
  // queued request once the server has released the turn.
  if (row.editing) return false;
  if (row.steerError === "cancelled" || (row.steerCommand && row.steerError === "unconfirmed")) return true;
  return Boolean(!row.injecting && !row.steerCommand && (
    row.deliveryError || (row.storedAttachmentIds && !row.attachmentsPending)
    || row.steerError === "ended" || row.steerError === "withdrawn"
  ));
}

/** Sessions whose interrupted turn a restarted Worker may still continue, or
 *  whose rows were restored and nothing is known of their run yet. */
type RestartHold = { ask: ReturnType<typeof setTimeout>; limit: ReturnType<typeof setTimeout> };
const restartHolds = new Map<string, RestartHold>();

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
            id, queuedAt: Date.now(), request: draft.request ?? newSendRequest() },
        ],
      },
    }));
    return id;
  },

  reorder: (sessionId, ids) =>
    set((s) => {
      const cur = s.queues[sessionId];
      if (!cur) return {};
      const pinned = (row: QueuedMessage) => Boolean(row.injecting || row.steerCommand || row.editing);
      const byId = new Map(cur.map((row) => [row.id, row]));
      const moved = ids.map((id) => byId.get(id)).filter((row): row is QueuedMessage => !!row && !pinned(row));
      const movedIds = new Set(moved.map((row) => row.id));
      // Pinned rows hold their index; the movable rows fill the other slots.
      const rest = cur.filter((row) => !pinned(row) && !movedIds.has(row.id));
      const order = [...moved, ...rest];
      const next = cur.map((row) => (pinned(row) ? row : order.shift()!));
      if (next.every((row, i) => row === cur[i])) return {};
      return { queues: { ...s.queues, [sessionId]: next } };
    }),

  remove: (sessionId, id) =>
    set((s) => {
      const cur = s.queues[sessionId];
      if (!cur) return {};
      const next = cur.filter((q) => q.id !== id);
      const queues = { ...s.queues };
      if (next.length > 0) queues[sessionId] = next;
      else delete queues[sessionId];
      return { queues };
    }),

  beginEdit: (sessionId, id) => {
    const row = get().queues[sessionId]?.find(item => item.id === id);
    if (!row || row.editing || row.injecting || row.steerCommand || row.attachmentsPending) return false;
    set(s => ({ queues: { ...s.queues, [sessionId]: s.queues[sessionId].map(item => item.id === id ? {...item, editing:true} : item) } }));
    return true;
  },
  endEdit: (sessionId, id) => {
    const rows = get().queues[sessionId];
    if (!rows?.some(item => item.id === id && item.editing)) return;
    set(s => ({ queues: { ...s.queues, [sessionId]: rows.map(item => item.id === id ? {...item, editing:false} : item) } }));
  },
  updateDraft: (sessionId, id, draft) => {
    const rows = get().queues[sessionId];
    const row = rows?.find(item => item.id === id);
    if (!row || !row.editing || row.injecting || row.steerCommand || row.attachmentsPending) return false;
    if (row.storedAttachmentIds && !queuedFilesReady(draft)) return false;
    if (!draft.text.trim() && !draft.images?.length && !draft.docs?.length && !row.recording) return false;
    // Only a reviewed, unowned draft can be explicitly queued on this
    // branch. Saving a draft for another branch never retargets it.
    const changed = edited(row, draft);
    if (row.deliveryReason === "request_conflict" && !changed) return false;
    const assign = draft.assignBranch;
    if (assign !== undefined && (!assign || row.branchId != null || selectedSendBranch(sessionId) !== assign)) return false;
    const settings = useSessionStore.getState().composerSettingsBySession?.[sessionId];
    const destination = assign ? {
      branchId: assign, thinking: settings?.thinking ?? "", webSearchEnabled: settings?.webSearch ?? false,
      serviceTier: settings?.fast ? "priority" : "default",
    } : {};
    set(s => ({ queues: { ...s.queues, [sessionId]: rows.map(item => item.id === id
      ? {...item, ...destination, text:draft.text, ...snapshotQueuedAttachments(draft), editing:false,
        storedAttachmentIds:undefined, deliveryError:false, deliveryReason:undefined, steerError:undefined,
        ...(assign || changed ? {request:newSendRequest()} : {}),
        // Edited text no longer has the pasted spans where they were recorded.
        textElements: draft.text === item.text ? item.textElements : undefined} : item) } }));
    return true;
  },
  retryDraft: (sessionId, id) => {
    const rows = get().queues[sessionId];
    const row = rows?.find(item => item.id === id);
    if (!row || !ownsSendBranch(row, selectedSendBranch(sessionId)) || row.deliveryReason === "request_conflict"
      || row.editing || row.injecting || row.steerCommand || row.attachmentsPending) return;
    const reload = Boolean(row.storedAttachmentIds);
    set(s => ({ queues: { ...s.queues, [sessionId]: rows.map(item => item.id === id
      ? { ...item, attachmentsPending: reload, deliveryError: false,
          deliveryReason: reload ? item.deliveryReason : undefined, steerError: undefined }
      : item) } }));
    if (reload) void restorePendingAttachments(sessionId, id);
    else get().drain(sessionId);
  },
  removeDraft: (sessionId, id) => {
    const row = get().queues[sessionId]?.find(item => item.id === id);
    if (!row || row.injecting || row.steerCommand || row.editing) return false;
    get().remove(sessionId, id);
    get().drain(sessionId);
    return true;
  },

  clearDrafts: (sessionId) => {
    const rows = get().queues[sessionId] ?? EMPTY;
    const kept = rows.filter(row => row.injecting || row.steerCommand || row.editing);
    const removed = rows.length - kept.length;
    if (!removed) return 0;
    set(s => {
      const queues = { ...s.queues };
      if (kept.length) queues[sessionId] = kept;
      else delete queues[sessionId];
      return { queues };
    });
    return removed;
  },

  setInjecting: (sessionId, id, injecting) =>
    set((s) => {
      const cur = s.queues[sessionId];
      if (!cur?.some((message) => message.id === id)) return {};
      return {
        queues: {
          ...s.queues,
          [sessionId]: cur.map((message) =>
            message.id === id ? { ...message, injecting } : message
          ),
        },
      };
    }),

  setSteering: (sessionId, id, patch) => set((s) => {
    const entries = s.queues[sessionId];
    if (!entries?.some(item => item.id === id)) return {};
    return { queues: { ...s.queues, [sessionId]: entries.map(item => item.id === id ? { ...item, ...patch } : item) } };
  }),

  drain: (sessionId) => {
    // A row parked until the user retries or edits it does not hold back
    // the rows behind it. A row being edited or delivered into the current
    // turn does: where it ends up decides what goes first.
    const branch = selectedSendBranch(sessionId);
    const eligible = (row: QueuedMessage) => ownsSendBranch(row, branch) && !parkedRow(row);
    const head = (get().queues[sessionId] ?? EMPTY).find(eligible);
    if (!head || !sendImpl) return;
    if (head.editing || head.injecting || head.steerCommand) return;
    // A restored row sends with its files or not at all; their read drains.
    if (head.attachmentsPending) return;
    // Still busy — the next running-task clear will call us again.
    if (useSessionStore.getState().runningTasks[sessionId]) return;
    // The Worker's announcement comes before its answer, which drains again.
    if (awaitsRepeatSupport(head.request)) {
      askRunState(sessionId);
      return;
    }
    // Stopped, but the server has not released the turn yet.
    if (stopHolds.has(sessionId)) return;
    // A message sent now would replace the interrupted turn.
    if (restartHolds.has(sessionId)) return;
    // The previous send has not been acknowledged yet. sendChatMessage would
    // treat this one as a repeat of it and drop it, so wait: the ACK starts
    // that turn, and its clear drains again.
    if (hasPendingFirstAck(sessionId) || awaitingAdmission(sessionId)) return;
    // The server clears its waiting hint when this turn is admitted.
    draining.add(sessionId);
    // Pop BEFORE sending: sendChatMessage re-enters the store (running
    // task, pending text) and a failed write re-queues at the head
    // below, so there is no window where the entry is both queued and
    // in flight.
    if (queuedHasAttachments(head)) holdQueuedAttachments(sessionId, head.id);
    get().remove(sessionId, head.id);
    draining.delete(sessionId);
    const payload = queuedMessagePayload(head);
    const restore = (deliveryError = false, request = head.request, code?: string) => set((s) => {
      const rows = s.queues[sessionId] ?? EMPTY;
      if (rows.some(item => item.id === head.id)) return {};
      // Back in front of the rows that were behind it; parked rows ahead of
      // it keep their place.
      const at = rows.findIndex(eligible);
      const index = at < 0 ? rows.length : at;
      const restored: QueuedMessage = {
        ...head, deliveryError, request,
        deliveryReason: code === "request_conflict" ? code : request?.outcome === "unanswered" ? "unconfirmed" : undefined,
      };
      return { queues: { ...s.queues, [sessionId]: [...rows.slice(0, index), restored, ...rows.slice(index)] } };
    });
    const ok = sendImpl({
      ...payload, branchId: head.branchId,
      ...(head.textElements?.length ? { textElements: head.textElements } : {}),
      // Text-only run_active uses requeueRejected; other pre-ACK failures
      // invoke this callback and require an explicit retry. A deleted
      // conversation takes no message again.
      onReject: ({ code, request } = {}) => {
        if (code !== "session_deleted") restore(true, request, code);
        else releaseQueuedAttachments(head.id);
      },
      onAck: () => releaseQueuedAttachments(head.id),
      ...(head.request ? { request: head.request } : {}),
      sessionId,
      thinking: head.thinking,
      webSearchEnabled: head.webSearchEnabled,
      serviceTier: head.serviceTier,
      background: head.background,
      ...(head.compare ? { compare: head.compare } : {}),
    });
    if (ok) return;
    // Socket closed mid-drain: retain the complete payload at the head.
    restore();
  },
}));

// Every write, the store's own actions and the helpers below alike, is saved
// and tells the server whether a queue waits.
useSendQueue.subscribe((state, previous) => {
  if (state.queues === previous.queues) return;
  for (const [sid, hold] of stopHolds) {
    if (state.queues[sid] !== previous.queues[sid]) checkWaitingQueue(sid, hold);
  }
  saveQueues(state.queues);
  void syncQueuedAttachments(previous.queues, state.queues);
  hintGoalQueue(previous.queues, state.queues);
});

// A conversation opened before the page could read it has no branch yet. What
// was queued for it then goes to the first branch the Worker names. A switch
// made meanwhile leaves the choice to the user: `sendBranch` is undefined
// until the branch switched to is read, and then it is not the first.
useSessionStore.subscribe((state, previous) => {
  if (state.composerSettingsBySession === previous.composerSettingsBySession) return;
  for (const sessionId of Object.keys(useSendQueue.getState().queues)) {
    const branch = sendBranch(state.composerSettingsBySession[sessionId]);
    if (!branch || sendBranch(previous.composerSettingsBySession[sessionId]) !== null) continue;
    // The receipt of a first send on its way says where that one went.
    const first = lastSend.get(sessionId);
    if (first?.branchId === null && first.requestId === getPendingUserRequestId(sessionId)) continue;
    assignQueuedBranch(sessionId, branch);
  }
});

/** Give restored rows their files back, then let the session drain. A row
 *  whose files are gone keeps its text and waits for an explicit retry. */
export async function restorePendingAttachments(sessionId: string, onlyId?: string): Promise<void> {
  const pending = queueFor(sessionId).filter(row => row.attachmentsPending && (onlyId === undefined || row.id === onlyId));
  for (const row of pending) {
    const files = await restoreQueuedAttachments(row.id, row.storedAttachmentIds);
    useSendQueue.setState((s) => {
      const rows = s.queues[sessionId];
      const current = rows?.find(item => item.id === row.id);
      if (!current?.attachmentsPending || current.storedAttachmentIds !== row.storedAttachmentIds) return s;
      const restored = files
        ? { ...current, ...files, attachmentsPending: false, storedAttachmentIds: undefined,
            deliveryReason: current.deliveryError ? current.deliveryReason : undefined }
        : { ...current, attachmentsPending: false, storedAttachmentIds: current.storedAttachmentIds ?? [], deliveryError: true };
      return { queues: { ...s.queues, [sessionId]: rows.map(item => item === current ? restored : item) } };
    });
  }
  if (pending.length) useSendQueue.getState().drain(sessionId);
}

// Rows a reload or restart left behind join this window's queues, and their
// sessions are asked for their run state: the reply confirms restored steering
// receipts and drains an idle session. Before the socket opens, its open
// handler asks for every session with a queue.
if (typeof window !== "undefined") {
  void adoptOrphanedQueues().then((adopted) => {
    const sessions = Object.keys(adopted);
    if (!sessions.length) return;
    useSendQueue.setState((s) => {
      const queues = { ...s.queues };
      for (const sid of sessions) {
        const ids = new Set((queues[sid] ?? EMPTY).map((row) => row.id));
        queues[sid] = [...(queues[sid] ?? EMPTY), ...adopted[sid].filter((row) => !ids.has(row.id))];
      }
      return { queues };
    });
    for (const sid of sessions) {
      // Files read before the answer must not send into a restart either.
      holdDrainForRestart(sid);
      void restorePendingAttachments(sid);
    }
    void import("@/lib/net/ws/socket").then(({ getSocket }) => {
      const socket = getSocket();
      if (socket?.readyState !== WebSocket.OPEN) return;
      for (const sid of sessions) socket.send(JSON.stringify({ action: "get_run_state", session_id: sid }));
    });
  });
}

/** Move one entry to the front without cancelling an execution. */
export function promoteToHead(sessionId: string, id: string): void {
  useSendQueue.setState((s) => {
    const cur = s.queues[sessionId];
    if (!cur) return {};
    const target = cur.find((q) => q.id === id);
    if (!target || cur[0]?.id === id) return {};
    return {
      queues: {
        ...s.queues,
        [sessionId]: [target, ...cur.filter((q) => q.id !== id)],
      },
    };
  });
}

/** Imperative enqueue for the composer (which is not a store consumer).
 *  Callers must supply the attachment snapshots when files are present. */
export function enqueueMessage(
  sessionId: string,
  draft: QueueDraft,
  attachmentCount = 0,
): string | null {
  if (attachmentCount > (draft.images?.length ?? 0) + (draft.docs?.length ?? 0)) return null;
  return useSendQueue.getState().enqueue(sessionId, draft);
}

/** A message on its way into the running turn: its steer request or the
 *  receipt it waits on is in flight and nothing has failed. The transcript
 *  shows it at the end of the running reply, not the queue card. */
export function steeringIntoTurn(row: QueuedMessage): boolean {
  return Boolean((row.injecting || row.steerCommand) && !row.steerError && !row.deliveryError && !row.editing);
}

/** The turn has written the steer this row was waiting on: the row is done. */
export function settleDeliveredSteer(sessionId: string, commandId: string): void {
  const row = queueFor(sessionId).find(item => item.steerCommand?.command_id === commandId);
  if (!row) return;
  useSendQueue.getState().remove(sessionId, row.id);
  // The last clear may already have tried to drain while this receipt
  // still blocked the head. Recheck after the transcript update.
  queueMicrotask(() => useSendQueue.getState().drain(sessionId));
}

const composerDrafts: DraftTexts = {
  read: (sessionId) => useSessionStore.getState().composerDrafts[sessionId] ?? "",
  clear: (sessionId) => useSessionStore.getState().setComposerInputFor(sessionId, ""),
};

/** The server's row for `requestId` arrived, or the server says it has that
 *  send: what waited for it, or came back when its connection was lost, goes. */
export function settleDelivered(sessionId: string, requestId: string): void {
  settleDeliveredSteer(sessionId, requestId);
  // The first message of a conversation named no branch: the turn it began
  // made one, and the read that brings its row back selects that branch.
  const selected = selectedSendBranch(sessionId);
  const branches = selected ? [selected, null] : [null];
  const row = queueFor(sessionId).find(item =>
    branches.some(branch => ownsSendBranch(item, branch)) && item.request?.requestId === requestId && !item.editing);
  if (row) useSendQueue.getState().remove(sessionId, row.id);
  // Accepted without its ACK, which would have bound the draft's Agent.
  if (branches.some(branch => settleReturnedSend(sessionId, branch, requestId, composerDrafts))) settleAgentInvocation(sessionId);
}

/** The composer of `sessionId` holds other files than before, or has read
 *  its own back: a returned draft the server already has can leave it. */
export function settleDeliveredDrafts(sessionId: string): void {
  for (const branch of new Set([selectedSendBranch(sessionId) ?? null, null])) {
    for (const requestId of deliveredDrafts(sessionId, branch)) settleDelivered(sessionId, requestId);
  }
}

/** Deleted conversations take their queued rows, stored files, Stop holds
 *  and sends in flight with them. One write, before anything reads their run
 *  state: a clear would send the next row to a conversation that is gone. */
export function forgetQueuedSends(sessionIds: readonly string[]): void {
  for (const id of sessionIds) {
    clearPendingFirstAck(id);
    // A direct send may still own detached previews. Its rejection
    // callback releases them and must never restore a deleted draft.
    rejectPendingUserText(id, { code: "session_deleted" });
    finishStopHold(id);
    releaseRestartHold(id);
    runStateAsked.delete(id);
    lastSend.delete(id);
    releaseSessionAttachments(id);
  }
  forgetReturnedSends(sessionIds);
  const queued = sessionIds.filter((id) => useSendQueue.getState().queues[id]);
  if (!queued.length) return;
  // No waiting hint for a conversation the server no longer has.
  for (const id of queued) draining.add(id);
  useSendQueue.setState((s) => {
    const queues = { ...s.queues };
    for (const id of queued) delete queues[id];
    return { queues };
  });
  for (const id of queued) draining.delete(id);
}

/** The server does not know the conversation now: one of another computer
 *  that is not connected yet, or one deleted while this window was offline.
 *  Its rows keep their text and files, and only an explicit retry sends one. */
export function parkQueuedSends(sessionId: string): void {
  // Nothing more will be said about its run.
  releaseRestartHold(sessionId);
  const parks = (row: QueuedMessage) => !row.deliveryError && !row.injecting && !row.steerCommand;
  if (!queueFor(sessionId).some(parks)) return;
  useSendQueue.setState((s) => ({ queues: { ...s.queues,
    [sessionId]: s.queues[sessionId].map((row) => parks(row) ? { ...row, deliveryError: true } : row) } }));
}

/** Non-reactive read for imperative call sites. */
export function queueFor(sessionId: string): QueuedMessage[] {
  return useSendQueue.getState().queues[sessionId] ?? EMPTY;
}

/** Reconcile one retained queue after a WebSocket reconnect has loaded the
 *  server's authoritative session state. Active sessions wait for their real
 *  running_task_clear, so the slot takes the ids of the turn the server named:
 *  a clear only idles a slot it names. Idle sessions may retry the head
 *  immediately. A load whose run state is older than a frame already
 *  applied (`runFresh` false) still confirms steer receipts but leaves the
 *  running slot and the queue alone. `restartUndecided` keeps the queue until
 *  a run state comes without it. */
export function reconcileAfterSessionLoad(
  sessionId: string,
  runActive: boolean,
  runTask?: { msg_id?: string; execution_id?: string; status_version?: number; op_kind?: string; op_id?: string } | null,
  runFresh = true,
  restartUndecided = false,
): void {
  // Confirm restored receipts only after authoritative session hydration.
  if (queueFor(sessionId).some(row => row.steerCommand)) {
    void import("./steer-message").then(({steerQueuedMessage}) => {
      for (const row of queueFor(sessionId)) {
        if (row.steerCommand) void steerQueuedMessage(sessionId, row.id);
      }
    });
  }
  if (!runFresh) return;
  if (restartUndecided) holdDrainForRestart(sessionId);
  else releaseRestartHold(sessionId);
  const sessions = useSessionStore.getState();
  const pending = sessions.runningTasks[sessionId];
  // A delayed load cannot speak for a send whose ACK is still on its way.
  if (pending?.client_request_id && !pending.msg_id && !pending.execution_id && awaitingAck(sessionId)) return;
  const hold = stopHolds.get(sessionId);
  const stop = runActive && runTask ? bindPendingStop(sessionId, runTask, "run") : "unrelated";
  if (stop === "stopping") return;
  if (hold && stop !== "failed" && runActive && (!hold.executionId || !runTask?.execution_id || runTask.execution_id === hold.executionId)) {
    // The stopped turn is still unwinding: keep the composer released and
    // ask again until the server reports the session idle.
    return;
  }
  if (hold) releaseStopHold(sessionId, false);
  if (runActive) {
    if (!runTask && pending) return;
    const next = projectRunTask(sessionId, pending, runTask ?? {});
    sessions.setRunningTaskFor(sessionId, next, "never");
    return;
  }
  const wasRunning = Boolean(sessions.runningTasks[sessionId]);
  sessions.setRunningTaskFor(sessionId, null);
  if (!wasRunning) {
    queueMicrotask(() => useSendQueue.getState().drain(sessionId));
  }
}

const RESTART_ASK_MS = 15_000;
const RESTART_HOLD_MAX_MS = 60_000;

/** The Worker sends the run state again when it has decided. A lost one is
 *  asked for, and without any answer the queue goes on. Every run state that
 *  still says undecided starts the wait again. */
function holdDrainForRestart(sessionId: string): void {
  releaseRestartHold(sessionId);
  restartHolds.set(sessionId, {
    ask: setTimeout(() => askRunState(sessionId), RESTART_ASK_MS),
    limit: setTimeout(() => {
      releaseRestartHold(sessionId);
      useSendQueue.getState().drain(sessionId);
    }, RESTART_HOLD_MAX_MS),
  });
}

function releaseRestartHold(sessionId: string): void {
  const hold = restartHolds.get(sessionId);
  if (!hold) return;
  clearTimeout(hold.ask);
  clearTimeout(hold.limit);
  restartHolds.delete(sessionId);
}

/** The longest a Stop holds the queue: a server that never says the turn
 *  ended does not hold it for good; a text row refused with run_active is
 *  re-queued by the stream. */
const STOP_HOLD_MAX_MS = 35_000;
let holdsFollowReconnect = false;

/** A socket that came back may have missed the running_task_clear: ask
 *  each held session's run state once. */
function askHeldRunStates(only?: { sessionId: string; hold: StopHold }): void {
  if (!stopHolds.size) return;
  void import("@/lib/net/ws/socket").then(({ getSocket }) => {
    const socket = getSocket();
    if (socket?.readyState !== WebSocket.OPEN) return;
    for (const [sessionId, hold] of stopHolds) {
      if (only && (only.sessionId !== sessionId || only.hold !== hold)) continue;
      socket.send(JSON.stringify({ action: "get_run_state", session_id: sessionId }));
    }
  }).catch(() => { /* the deadline still lets the queue go */ });
}

/** The final snapshot can arrive before the socket's clear, or in its
 *  place. The selected branch may already have started something else. */
export function requestTerminalRunState(sessionId: string, executionId: string): void {
  askRunState(sessionId, executionId);
}

function askRunState(sessionId: string, executionId?: string): void {
  void import("@/lib/net/ws/socket").then(({ getSocket }) => {
    if (executionId && useSessionStore.getState().runningTasks[sessionId]?.execution_id !== executionId) return;
    const socket = getSocket();
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ action: "get_run_state", session_id: sessionId }));
    }
  }).catch(() => { /* reconnect asks again */ });
}

function waitsToSend(sessionId: string): boolean {
  const branch = selectedSendBranch(sessionId);
  return queueFor(sessionId).some(row => ownsSendBranch(row, branch) && !parkedRow(row));
}

function checkWaitingQueue(sessionId: string, hold: StopHold): void {
  if (hold.asked || hold.check !== undefined || !waitsToSend(sessionId)) return;
  hold.check = setTimeout(() => {
    hold.check = undefined;
    if (stopHolds.get(sessionId) === hold && waitsToSend(sessionId)) {
      hold.asked = true;
      askHeldRunStates({ sessionId, hold });
    }
  }, 1500);
}

/** Stop releases the composer at once, but the server keeps the turn until
 *  its run unwinds; a queued message sent before then is refused with
 *  `run_active`. Hold the drain for `sessionId` until the server says the
 *  session is idle: it broadcasts running_task_clear when the turn lets go
 *  (releaseStopHold), and a session load or run state answers through
 *  reconcileAfterSessionLoad. A waiting queue checks once for a lost clear.
 *  Reconnection and the final deadline still cover a missing response. */
export function holdDrainAfterStop(sessionId: string, executionId?: string): void {
  const hold = startStopHold(sessionId, executionId);
  checkWaitingQueue(sessionId, hold);
  hold.timer = setTimeout(() => {
    if (stopHolds.get(sessionId) === hold) releaseStopHold(sessionId);
  }, STOP_HOLD_MAX_MS);
  if (!holdsFollowReconnect) {
    holdsFollowReconnect = true;
    useSessionStore.subscribe((state, previous) => {
      if (state.wsStatus === "open" && previous.wsStatus !== "open") askHeldRunStates();
    });
  }
}

/** The server released the stopped turn: let the queue go. */
export function releaseStopHold(sessionId: string, drain = true, executionId?: string): void {
  if (!stopHolds.has(sessionId) || !finishStopHold(sessionId, executionId ? { execution_id: executionId } : undefined)) return;
  if (drain) queueMicrotask(() => useSendQueue.getState().drain(sessionId));
}

/** Whether a Stop in this window still waits for the server to release
 *  the session's turn. */
export function stopPending(sessionId: string): boolean {
  return stopHolds.has(sessionId);
}

/** Sessions whose id-less running slot was asked about; they are asked
 *  again only when something says the run may have changed. */
const runStateAsked = new Set<string>();
let runStateAskedFollowsStore = false;

/** run_active identifies a different running turn but omits its IDs.
 * Use the same unnamed slot as an active snapshot. Every queue operation
 * then waits for the Worker, even if Stop removed the rejected send's
 * placeholder. Never let that slot retain the refused request ID. */
export function observeBusyRefusal(sessionId: string, requestId?: string): void {
  if (awaitingAck(sessionId) || stopHolds.has(sessionId)) return;
  const store = useSessionStore.getState();
  const current = store.runningTasks[sessionId];
  if (current?.msg_id || current?.execution_id || current?.op_id) return;
  if (current?.client_request_id && current.client_request_id !== requestId) return;
  if (!current && !waitsToSend(sessionId)) return;
  store.setRunningTaskFor(sessionId, projectRunTask(sessionId, undefined, {}), "never");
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

/** Turn settings of the last outgoing send per session, so a rejected
 *  frame can be re-queued with the settings it was sent under — the
 *  WS error frame only echoes `retry_query`, not the knobs. */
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
 *  queue, so it goes out now when the conversation is idle and waits its
 *  turn otherwise, with the settings of this window's last send there. */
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
  const id = enqueueMessage(sessionId, { ...settings, text, ...attachments, branchId });
  if (id) useSendQueue.getState().drain(sessionId);
  return id;
}

/** Re-queue a message the backend rejected with `run_active`, at the
 *  FRONT (it was typed before everything still waiting). The race this
 *  covers: the client believed the session was idle, the backend knew
 *  better. Silent recovery — no error bubble, no lost text. */
export function requeueRejected(sessionId: string, text: string, request?: SendRequest): void {
  const previous = lastSend.get(sessionId);
  const source = request?.requestId ?? getPendingUserRequestId(sessionId);
  const original = previous && previous.requestId === source ? previous : undefined;
  const settings = original?.settings ?? defaults;
  // A returned row without a recorded branch stays unowned. Only a live
  // matching reservation may name a provisional (null) branch.
  const branchId = original ? original.branchId : source ? request?.branchId ?? undefined : selectedSendBranch(sessionId);
  useSendQueue.setState((s) => ({
    queues: {
      ...s.queues,
      [sessionId]: [
        { ...settings, branchId, id: newRowId(), text, queuedAt: Date.now(), request: request ?? newSendRequest() },
        ...(s.queues[sessionId] ?? EMPTY),
      ],
    },
  }));
}

/** Send a message again whose row says "Not sent". The copy that came back
 *  goes with it: its queue row is the one sent, an unedited draft leaves the
 *  composer. */
export function resendReturned(sessionId: string, text: string, requestId: string | undefined): void {
  const queue = useSendQueue.getState();
  const branch = selectedSendBranch(sessionId);
  const row = requestId
    ? queueFor(sessionId).find(item => item.request?.requestId === requestId && ownsSendBranch(item, branch)) : undefined;
  if (row) return queue.retryDraft(sessionId, row.id);
  if (requestId && queueFor(sessionId).some(item => item.request?.requestId === requestId)) return;
  const returned = requestId && branch !== undefined
    ? takeReturnedSend(sessionId, branch, requestId, composerDrafts) : undefined;
  const previous = lastSend.get(sessionId);
  const original = previous?.requestId === requestId ? previous : undefined;
  requeueRejected(sessionId, text, returned ?? (requestId
    ? { requestId, branchId: original?.branchId ?? null, outcome: "unanswered" }
    : newSendRequest()));
  queue.drain(sessionId);
}

/** Stop holds this branch’s steering attempts, including snapshot reads.
 * Posted commands remain intact until their receipt establishes delivery. */
export function holdSteeringForStop(sessionId: string): void {
  const queue = useSendQueue.getState();
  const branch = selectedSendBranch(sessionId);
  for (const row of queueFor(sessionId)) {
    if (!ownsSendBranch(row, branch)) continue;
    if (row.injecting || row.steerCommand || row.steerError === "retry") {
      queue.setSteering(sessionId, row.id, { steerError: "cancelled" });
    }
  }
}
