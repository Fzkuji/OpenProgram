import { warmContextBreakdown } from "@/lib/chat/context-breakdown-cache";
import { acceptRunFrame } from "@/lib/chat/decisions/run-seq";
import {
  canProjectForegroundTask,
  projectRunTask,
  shouldHonorRunningTaskClear,
  type ClearedTaskIdentity,
} from "@/lib/chat/decisions/running-task-clear";
import { bindPendingStop, finishStopHold } from "@/lib/chat/run/pending-stop";
import { setRunActive, setRunning } from "@/lib/chat/run/run-slot";
import { applyRunState, listedRunStates, unlistedRunning, type RunStateData } from "@/lib/chat/run/running-sessions";
import { observeAdmission } from "@/lib/chat/send/chat-admission";
import { hasPendingUserText } from "@/lib/chat/send/pending-user-text";
import { isBeingStopped } from "@/lib/chat/transcript/model/row-status";
import { noteJobStatus } from "@/lib/chat/transcript/sub-agent-transcripts";
import type { JobStatusDetail } from "@/lib/net/ws/ws-events";
import { selectRow, useSessionStore } from "@/lib/session-store";
import { sameFor, type FrameHandlers } from "./frame";

/** Whether a durable turn runs on the branch this page shows for its
 *  conversation: its `branch_id` against the selection when both are
 *  known, else the `side_branch` flag frozen when it was admitted. */
export function onSelectedBranch(task: { session_id?: string; branch_id?: string; side_branch?: boolean }): boolean {
  const selected = task.session_id
    ? useSessionStore.getState().composerSettingsBySession[task.session_id]?.active_branch_id
    : undefined;
  if (typeof task.branch_id === "string" && task.branch_id && typeof selected === "string" && selected) {
    return task.branch_id === selected;
  }
  return task.side_branch !== true;
}

/** Restore a durable continuation after its initial transport task ended.
 * Called only after the canonical execution update passes ordering checks. */
export function restoreForegroundExecutionTask(value: unknown, execution?: unknown): void {
  const canonical = execution as { session_id?: string; execution_id?: string; status?: string; reason_code?: string | null; current_attempt_id?: string | null } | undefined;
  // A turn paused on a question or approval is still the foreground turn
  // (the server keeps its run slot), so its task stays; any other pause
  // and an attempt-less reconciliation release the slot.
  const pausedOnUser = canonical?.status === "paused"
    && (canonical.reason_code === "wait_open" || canonical.reason_code === "system_access_required");
  if ((canonical?.status === "paused" && !pausedOnUser)
    || (canonical?.status === "reconciliation_required" && !canonical.current_attempt_id)) {
    const sid = canonical.session_id;
    const eid = canonical.execution_id;
    if (sid && eid && useSessionStore.getState().runningTasks[sid]?.execution_id === eid) {
      handleRunningTaskClear(sid, { execution_id: eid });
    }
    return;
  }
  if (!value || typeof value !== "object") return;
  const task = value as { session_id?: string; execution_id?: string; msg_id?: string; status_version?: number; side_branch?: boolean; branch_id?: string };
  // A turn on a branch that is not selected is not this conversation's
  // foreground turn: the pane shows the selected branch, so its Stop and
  // its steers must not reach that turn. Which branch is selected is
  // read now, the way the server's own run state reads it (a load, a
  // `run_state`); the flag frozen at admission answers only while this
  // page does not know the selection or the turn names no branch.
  if (!onSelectedBranch(task)) return;
  const sid = task.session_id;
  const eid = task.execution_id;
  if (!sid || !eid || typeof task.status_version !== "number") return;
  const msgId = typeof task.msg_id === "string" && task.msg_id ? task.msg_id : eid;
  const store = useSessionStore.getState();
  const current = store.runningTasks[sid];
  if ((canonical?.execution_id && canonical.execution_id !== eid)
    || (canonical?.session_id && canonical.session_id !== sid)
    || store.executionUpdateOrders[eid]?.terminal
    || (current && !(current.execution_id && store.executionUpdateOrders[current.execution_id]?.terminal)
      && !canProjectForegroundTask(current, task))) return;
  handleRunningTask({ ...task, msg_id: msgId });
}

export function handleRunningTask(rt: unknown): void {
  if (!rt) return;
  const t = rt as {
    session_id?: string;
    msg_id?: string;
    client_request_id?: string;
    reply_id?: string;
    func_name?: string;
    started_at?: number;
    display_params?: string;
    stream_events?: unknown[];
    execution_id?: string;
    status_version?: number;
    op_kind?: string;
    op_id?: string;
  };

  const sid = t.session_id;
  if (!sid || !onSelectedBranch(t)) return;
  observeAdmission(sid, t);
  const store = useSessionStore.getState();
  const prior = store.runningTasks[sid];
  if (prior?.client_request_id && !prior.msg_id && !prior.execution_id
    && hasPendingUserText(sid) && t.client_request_id !== prior.client_request_id) return;
  const task = projectRunTask(sid, prior, t);
  const { execution_id: executionId, reply_id: replyId } = task;
  if (executionId && store.executionUpdateOrders[executionId]?.terminal) return;
  const stop = bindPendingStop(sid, task, "run");
  if (stop === "stopping") return;
  const current = (executionId ? selectRow(sid, executionId)(store) : undefined)
    ?? (replyId ? selectRow(sid, replyId)(store) : undefined);
  if (stop !== "failed" && isBeingStopped(current?.status)) return;
  if (task.msg_id || task.execution_id || task.op_id) store.setRunningTaskFor(sid, task);

  // Flip the composer's send/stop button immediately — but only
  //    if this event targets the currently-active session.
  const activeKey = store.activeChatKey ?? store.currentSessionId ?? useSessionStore.getState().currentSessionId;
  if (sid === useSessionStore.getState().currentSessionId || sid === activeKey) {
    setRunning(true);
  }
}

export function handleRunningTaskClear(
  sessionId: string | undefined,
  cleared?: ClearedTaskIdentity & { force?: boolean },
): boolean {
  if (!sessionId) return false;
  const store = useSessionStore.getState();
  const current = store.runningTasks[sessionId];
  if (!cleared?.force && !shouldHonorRunningTaskClear(current, cleared)) {
    // A slot without ids cannot tell whether this clear is its turn's:
    // the session is asked once more.
    if (current && !(current.msg_id || "").trim() && !(current.execution_id || "").trim()) {
      void import("@/lib/chat/send/send-queue")
        .then(({ runStateMayHaveChanged }) => runStateMayHaveChanged(sessionId))
        .catch(() => { /* queue module unavailable: a reconnect asks */ });
    }
    return false;
  }
  if (!finishStopHold(sessionId, cleared?.force ? undefined : cleared) && !current) return false;
  store.setRunningTaskFor(sessionId, null, "always");
  // Nothing of the finished turn stays on the user's screen: the control
  // overlay over an app it operated closes with the turn.
  void import("@/lib/browser/control/native-window-store")
    .then(({ endNativeControl }) => endNativeControl(sessionId))
    .catch(() => { /* not a desktop shell */ });
  warmContextBreakdown(sessionId, store.heads[sessionId] ?? null);
  // If the clear is for the currently-active session, also drop the
  // legacy single-task / button state so the composer un-locks.
  if ((store.activeChatKey ?? store.currentSessionId) === sessionId) {
    setRunning(false);
  }
  return true;
}

/** Release the running slot a send reserved before its acknowledgement
 *  (no msg_id, no execution_id yet). A slot that names a real turn stays:
 *  only that turn's own end clears it. */
export function clearSendPlaceholder(sessionId: string): boolean {
  const store = useSessionStore.getState();
  const current = store.runningTasks[sessionId];
  if (!current || (current.msg_id || "").trim() || (current.execution_id || "").trim()) {
    return false;
  }
  handleRunningTaskClear(sessionId, { force: true });
  if ((store.activeChatKey ?? store.currentSessionId) === sessionId) setRunActive(false);
  return true;
}

export const runFrames: FrameHandlers = {
  running_task: ({ data: d }) => {
    const rd = d as { session_id?: string; run_seq?: unknown } | undefined;
    if (acceptRunFrame(rd?.session_id, rd?.run_seq)) handleRunningTask(d);
  },
  running_task_clear: ({ data: d }) => {
    {
      const rd = d as { session_id?: string; run_seq?: unknown } | undefined;
      if (!acceptRunFrame(rd?.session_id, rd?.run_seq)) return;
    }
    handleRunningTaskClear(
      (d as { session_id?: string } | undefined)?.session_id,
      {
        execution_id: (d as { execution_id?: string } | undefined)?.execution_id,
        msg_id: (d as { msg_id?: string } | undefined)?.msg_id,
      },
    );
  },
  run_state: ({ data: d }) => {
    applyRunState(d as RunStateData | undefined);
  },
  running_sessions: ({ data: d }, connection) => {
    // The answer to this connection's `get_running_sessions`
    // (lib/chat/run/running-sessions.ts).
    const listed = listedRunStates(d);
    for (const state of listed) applyRunState(state);
    void import("@/lib/chat/run/other-branch-runs").then(({ useOtherBranchRuns, sessionsWithBranchRun }) => {
      if (!connection.current()) return;
      const shown = [
        ...Object.keys(useSessionStore.getState().runningTasks),
        ...Object.keys(sessionsWithBranchRun(useOtherBranchRuns.getState().runs)),
      ];
      for (const sid of unlistedRunning(listed, shown, useSessionStore.getState().currentSessionId)) {
        connection.send({ action: "get_run_state", session_id: sid });
      }
    });
  },
  job_status: ({ data: d }) => {
    noteJobStatus((d ?? {}) as JobStatusDetail);
    // Async job lifecycle broadcast. Dispatch a
    // window event so any panel listening (BranchesPanel,
    // JobsPanel) can update without prop-drilling. Transcript
    // updates carry the attach changes; this event is purely for
    // the in-flight badge.
    try {
      window.dispatchEvent(
        new CustomEvent("op:job-status", {
          detail: (d ?? {}) as JobStatusDetail,
        }),
      );
    } catch {
      /* defensive: dispatchEvent should not throw */
    }
  },
  ...sameFor(["spawn_job_result", "jobs_list", "job"], (msg) => {
    const d = msg.data;
    // Replies to resource actions. We let the
    // requester correlate via the original send/await pattern
    // (no global handler needed). Surface as a window event
    // so a panel that did issue the request can match by
    // job_id if it wants to.
    try {
      window.dispatchEvent(
        new CustomEvent("op:job-message", {
          detail: { type: msg.type, data: d },
        }),
      );
    } catch {
      /* defensive */
    }
  }),
};
