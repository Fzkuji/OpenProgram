import { acceptRunFrame, runFrameStillCurrent } from "@/lib/chat/decisions/run-seq";
import { staleHistoryRead, useSessionHistory } from "@/lib/chat/history/session-history";
import { observeAdmission } from "@/lib/chat/send/chat-admission";
import { reconcileAfterSessionLoad } from "@/lib/chat/send/send-queue";
import { emitRunDagUpdate } from "@/lib/execution/run-dag-events";
import { loadSessionData } from "@/lib/runtime-bridge/session/conversations";
import { acceptSessionLoad, requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import {
  applyTranscriptUpdate,
  handleViewClosed,
  lastTranscriptUpdateTime,
  repairSessionViews,
} from "@/lib/runtime-bridge/session/transcript-updates";
import { asOneWrite, useSessionStore } from "@/lib/session-store";
import { takeWaitingMessages } from "./chat";
import { sameFor, type Frame, type FrameConnection, type FrameHandlers } from "./frame";
import { readOpenQuestions } from "./questions";

let externalRefresh: { id: string; connection: FrameConnection; timer: ReturnType<typeof setTimeout> } | undefined;

const EXTERNAL_UPDATE_SKIP_MS = 1500;

/** Read the conversation again soon: several changes in a row are one read,
 *  a running native turn is left alone until it ends, and a view that just
 *  received a numbered `transcript_update` skips the redundant reload. */
function refreshExternalTranscript(id: string, connection: FrameConnection): void {
  if (externalRefresh?.connection === connection && externalRefresh.id === id) return;
  clearTimeout(externalRefresh?.timer);
  const refresh = () => {
    externalRefresh = undefined;
    if (!connection.current() || connection.socket.readyState !== WebSocket.OPEN
      || useSessionStore.getState().currentSessionId !== id) return;
    if (useSessionStore.getState().runningTasks[id]) {
      externalRefresh = { id, connection, timer: setTimeout(refresh, 500) };
      return;
    }
    if (useSessionHistory.getState().pages[id]
      && Date.now() - lastTranscriptUpdateTime(id) < EXTERNAL_UPDATE_SKIP_MS) return;
    requestSessionLoad({ action: "load_session", session_id: id, external_refresh: true }, true);
  };
  externalRefresh = { id, connection, timer: setTimeout(refresh, 100) };
}

/** A read of a conversation: its rows, settings, branches and run together.
 *  True when it is the conversation's newest. */
function applySessionLoad(d: NonNullable<Frame["data"]>, connection: FrameConnection): boolean {
  const stale = staleHistoryRead(d.id, d.window);
  // Retire even obsolete reads through the owner so a queued refresh can run.
  if (!acceptSessionLoad(connection.socket, d, stale ? () => {} : loadSessionData)) return false;
  connection.conversationAnswered();
  if (stale) return false;
  const sid = d.id;
  if (typeof sid !== "string" || !sid) return false;
  const runTask = d.run_task as { msg_id?: string; execution_id?: string; status_version?: number; op_kind?: string; op_id?: string } | null | undefined;
  const runFresh = acceptRunFrame(sid, d.run_seq);
  if (runFresh && d.run_active === true && runTask) observeAdmission(sid, runTask);
  // In the same step as the rows: a later switch of branch must
  // not find this answer still to be applied.
  if (runFresh && runFrameStillCurrent(sid, d.run_seq)) reconcileAfterSessionLoad(sid, d.run_active === true, runTask);
  takeWaitingMessages(sid, d.waiting_messages);
  // Its permission and sandbox came with the rows (loadSessionData).
  const dirs = (d.settings as Record<string, unknown> | undefined)?.additional_working_dirs;
  if (Array.isArray(dirs)) useSessionStore.getState().setAdditionalWorkingDirs(sid, dirs as string[]);
  return true;
}

export const transcriptFrames: FrameHandlers = {
  transcript_update: ({ data: d }) => {
    if (!d) return;
    applyTranscriptUpdate(d as never);
    if (typeof d.session_id === "string") emitRunDagUpdate(d.session_id);
  },
  transcript_gap: ({ data: d }) => {
    if (typeof d?.session_id === "string") repairSessionViews(d.session_id, { reset: d.reset === true });
  },
  view_closed: ({ data: d }) => {
    if (typeof d?.view === "string") handleViewClosed(d.view);
  },
  session_loaded: ({ data }, connection) => {
    if (!data) return;
    if (asOneWrite(() => applySessionLoad(data, connection))) readOpenQuestions(data.id as string, connection);
  },
  external_transcript_changed: ({ data: d }, connection) => {
    const id = useSessionStore.getState().currentSessionId;
    if (id && (d?.session_id === id || (Array.isArray(d?.session_ids) && d.session_ids.includes(id)))) {
      refreshExternalTranscript(id, connection);
    }
  },
  todos_update: ({ data: d }, connection) => {
    // A task changed; `changed` holds its segment under the reply
    // that changed it (lib/chat/transcript/task-blocks.ts).
    const sid = d?.session_id;
    if (typeof sid === "string" && sid) {
      const changed = d?.changed;
      void import("@/lib/chat/transcript/task-blocks").then(({ useTaskStore }) => {
        if (!connection.current()) return;
        useTaskStore.getState().upsert(sid, changed);
      });
    }
  },
  ...sameFor(["nodes_deleted", "nodes_restored"], (msg) => {
    const d = msg.data;
    // Replies to the DAG canvas's delete / undo
    // (dag/interaction/selection/node-delete.ts owns the undo stack and the
    // action bar). The transcript learns of the change as a
    // transcript update.
    window.dispatchEvent(new CustomEvent("op:dag-nodes", {
      detail: { type: msg.type, data: d || {} },
    }));
  }),
};
