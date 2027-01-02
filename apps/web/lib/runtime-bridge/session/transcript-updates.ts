/** Numbered transcript updates and what happens to a view's window around them.
 *
 *  A view's cursor is the revision of its last full read, advanced by each
 *  update applied here. An update that does not follow the cursor means the
 *  view missed something, and it reads once at the anchor. */
import { applyTranscriptChanges, viewHoldsTurn, type UpdateEffect } from "@/lib/chat/transcript/model/apply-transcript-update";
import { isSettled } from "@/lib/chat/transcript/model/row-status";
import {
  clearToolPreparingForRow,
  clearToolPreparingForSession,
  reconcileToolPreparing,
} from "@/lib/chat/tool-preparing";
import { isSubAgentChatKey } from "@/lib/chat/transcript/sub-agent-keys";
import { reloadSubAgentTranscript, subAgentCursor, advanceSubAgentCursor, forgetSubAgentCursor, subAgentViews } from "@/lib/chat/transcript/sub-agent-transcripts";
import type { TranscriptChange } from "@/lib/chat/transcript/model/wire-types.generated";
import {
  isHistoryConnectionReset,
  noteBehind,
  resetSessionHistoryConnection,
  staleHistoryRead,
  useSessionHistory,
  updateSessionHistory,
} from "@/lib/chat/history/session-history";
import { resetRunSeqForSession } from "@/lib/chat/decisions/run-seq";
import { flushTextFrames, onTextFrameGap } from "@/lib/net/ws/text-frames";
import { applyReadToView } from "@/lib/chat/transcript/apply-read";
import { selectedSendBranch, settleDelivered } from "@/lib/chat/send/send-queue";
import type { TurnWindow, WireTurn } from "@/lib/chat/transcript/model/history-window";
import { selectServerRows, useSessionStore } from "@/lib/session-store";
import { dropHistoryWindow, historyWindowOf, isViewShown, retrySessionHistory, seedWholeRead, trimGrownWindow } from "./session-history-loader";
import { exclusiveSessionRead, requestSessionLoad, sessionReadBusy } from "./session-load";

interface UpdateFrame {
  session_id: string;
  view: string;
  previous: number;
  revision: number;
  stamp: string;
  changes: TranscriptChange[];
}

const lastTranscriptUpdateAt = new Map<string, number>();

/** Epoch ms when the last numbered `transcript_update` was applied for `sessionId` (0 if none). */
export function lastTranscriptUpdateTime(sessionId: string): number {
  return lastTranscriptUpdateAt.get(sessionId) ?? 0;
}

function readAtAnchor(view: string): void {
  if (sessionReadBusy(view)) return;
  if (isSubAgentChatKey(view)) void exclusiveSessionRead(view, () => reloadSubAgentTranscript(view), undefined);
  else void retrySessionHistory(view);
}

function readLatest(view: string): void {
  if (isSubAgentChatKey(view) && sessionReadBusy(view)) return;
  if (isSubAgentChatKey(view)) void exclusiveSessionRead(view, () => reloadSubAgentTranscript(view), undefined);
  else requestSessionLoad({ action: "load_session", session_id: view }, true);
}

function runEffect(view: string, effect: UpdateEffect): void {
  if (effect.kind === "settle_steer") {
    if (!isSubAgentChatKey(view)) settleDelivered(view, effect.commandId);
  } else if (effect.kind === "read_latest") readLatest(view);
  else readAtAnchor(view);
}

onTextFrameGap(readAtAnchor);

function reconcilePreparingRow(
  sessionId: string,
  row: { id?: unknown; status?: unknown; blocks?: unknown },
): void {
  const rowId = typeof row.id === "string" ? row.id : "";
  if (!rowId) return;
  if (typeof row.status === "string" && isSettled(row.status)) {
    clearToolPreparingForRow(sessionId, rowId);
    return;
  }
  if (!Array.isArray(row.blocks) || row.blocks.length === 0) return;
  const ids: string[] = [];
  for (const raw of row.blocks) {
    if (raw && typeof raw === "object") {
      const block = raw as { type?: unknown; tool_call_id?: unknown };
      if (block.type === "tool" && typeof block.tool_call_id === "string" && block.tool_call_id) {
        ids.push(block.tool_call_id);
      }
    }
  }
  if (ids.length > 0) reconcileToolPreparing(sessionId, rowId, ids);
}

function reconcilePreparingChanges(sessionId: string, changes: readonly TranscriptChange[]): void {
  for (const change of changes) {
    if (change.kind === "item_upsert") {
      if (change.list === "blocks" && change.item?.type === "tool"
          && typeof change.item.tool_call_id === "string" && change.item.tool_call_id) {
        reconcileToolPreparing(sessionId, change.rowId, [change.item.tool_call_id]);
      }
    } else if (change.kind === "row_upsert") {
      reconcilePreparingRow(sessionId, change.row);
    } else if (change.kind === "turn_upsert") {
      for (const row of change.turn.rows) reconcilePreparingRow(sessionId, row);
    } else if (change.kind === "row_patch") {
      if (typeof change.fields.status === "string" && isSettled(change.fields.status)) {
        clearToolPreparingForRow(sessionId, change.rowId);
      }
    }
  }
}

/** A chat ack told a socket with no view of its session what the view holds. */
export function applyFirstRead(sessionId: string, read: { turns: WireTurn[]; window: TurnWindow }): void {
  if (staleHistoryRead(sessionId, read.window)) return;
  applyReadToView(sessionId, seedWholeRead(sessionId, read.turns, read.window));
  for (const turn of read.turns) {
    for (const row of turn.rows) reconcilePreparingRow(sessionId, row);
  }
}

/** Apply one update, or send the view for one read when it has fallen behind. */
export function applyTranscriptUpdate(frame: UpdateFrame): void {
  const view = frame.view;
  // The read under way brings the branch this conversation switched to;
  // what is told before its answer is about rows of the branch left.
  if (selectedSendBranch(view) === undefined) return;
  const isSubAgent = isSubAgentChatKey(view);
  const page = isSubAgent ? undefined : useSessionHistory.getState().pages[view];
  const cursor = isSubAgent ? subAgentCursor(view) : page?.revision;
  if (!isSubAgent && isHistoryConnectionReset(view)) {
    noteBehind(view);
    if (page?.after) readAtAnchor(view);
    else readLatest(view);
    return;
  }
  // A frame for a view with no window names nothing this client can place.
  if (cursor === undefined || frame.revision <= cursor) return;
  const stale = frame.changes.find((change) => change.kind === "window_stale");
  if (stale) {
    noteBehind(view);
    runEffect(view, { kind: stale.reason === "branch" ? "read_latest" : "read_anchor" });
    return;
  }
  if (frame.previous !== cursor) { noteBehind(view); readAtAnchor(view); return; }
  flushTextFrames();
  const store = useSessionStore.getState();
  const historyWindow = isSubAgent ? undefined : historyWindowOf(view);
  const atLatest = isSubAgent ? true : !page?.after;
  const rows = selectServerRows(view)(store);
  const result = applyTranscriptChanges(
    { order: store.messageOrder[view] ?? [], rows, overlays: store.overlaysByView[view], heldFrames: store.heldFramesByView[view] },
    frame.changes,
    { holdsTurn: viewHoldsTurn(historyWindow, rows), atLatest, windowListsTurn: historyWindow ? (turnId) => historyWindow.knowsTurn(turnId) : undefined },
  );
  store.writeView(view, result);
  lastTranscriptUpdateAt.set(frame.session_id, Date.now());
  reconcilePreparingChanges(frame.session_id, frame.changes);
  if (isSubAgent) advanceSubAgentCursor(view, frame.revision);
  else if (page) {
    if (historyWindow) {
      historyWindow.noteRows(result.addedRows);
      historyWindow.noteSizes(frame.changes);
      historyWindow.noteTurns(result.addedTurns, result.turnsPastWindow);
      trimGrownWindow(view);
    }
    // What is still to be read counts as not received, also when later changes are.
    const isBehind = page.isBehind || result.effects.some((effect) => effect.kind === "read_turn");
    updateSessionHistory(view, page.generation, {
      ...historyWindow?.history, revision: frame.revision, stamp: isBehind ? page.stamp : frame.stamp, isBehind,
    });
  }
  for (const effect of result.effects) runEffect(view, effect);
}

/** The socket lost updates for this session: every view of it reads once.
 *  When `options.reset` is set (a remote Worker dropped or restarted), reset
 *  that session's revision and `run_seq` cursors and read latest with `since`. */
export function repairSessionViews(sessionId: string, options?: { reset?: boolean }): void {
  clearToolPreparingForSession(sessionId);
  lastTranscriptUpdateAt.delete(sessionId);
  if (options?.reset) {
    resetSessionHistoryConnection(sessionId);
    resetRunSeqForSession(sessionId);
  }
  const page = useSessionHistory.getState().pages[sessionId];
  if (page) {
    noteBehind(sessionId);
    if (options?.reset && !page.after) readLatest(sessionId);
    else readAtAnchor(sessionId);
  } else if (isViewShown(sessionId) && useSessionStore.getState().transcriptReadStatus[sessionId] === "error") {
    readLatest(sessionId);
  }
  for (const view of subAgentViews(sessionId)) readAtAnchor(view);
}

/** The server stopped keeping this view for the socket. */
export function handleViewClosed(view: string): void {
  if (isSubAgentChatKey(view)) { forgetSubAgentCursor(view); return; }
  lastTranscriptUpdateAt.delete(view);
  dropHistoryWindow(view);
  if (isViewShown(view)) requestSessionLoad({ action: "load_session", session_id: view }, true);
}
