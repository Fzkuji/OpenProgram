import { canProjectForegroundTask } from "@/lib/chat/decisions/running-task-clear";
import { setRunActive, setRunning } from "@/lib/chat/run/run-slot";
import { executionStops } from "@/lib/chat/run/stop-records";
import { observeAdmission } from "@/lib/chat/send/chat-admission";
import { showToast } from "@/lib/format-utils/toast";
import { recordExecutionCursor } from "@/lib/net/execution/execution-cursor";
import { executionMessageIds } from "@/lib/net/execution/execution-message-recovery";
import { shouldReleaseAfterExecution } from "@/lib/net/execution/execution-recovery";
import { handleRunningTaskClear, restoreForegroundExecutionTask } from "@/lib/net/ws/frames/runs";
import { useSessionStore } from "@/lib/session-store";
import type { Frame, FrameHandlers } from "./frame";
import { translateText } from "@/lib/i18n";

const TERMINAL = new Set(["cancelled", "completed", "failed", "interrupted", "error", "done"]);

/** `recovered`: read back after a lost connection, not told as it happened. */
function updateExecution(msg: Frame, recovered: boolean): void {
  const d = msg.data;
  const execution = (msg as { execution?: {
    execution_id?: string;
    session_id?: string;
    status?: string;
    status_version?: number;
    reason_code?: string;
    event_sequence?: number;
    foreground_task?: unknown;
    display?: { user_message_id?: unknown; assistant_message_id?: unknown };
  } }).execution || d;
  if (!execution?.execution_id) return;
  const eventCursor = (msg as { event_cursor?: unknown }).event_cursor
    ?? (d as { event_cursor?: unknown } | undefined)?.event_cursor;
  window.dispatchEvent(new CustomEvent("op:execution-update", {
    detail: {
      execution, event_cursor: eventCursor,
      event_sequence: d?.event_sequence, conversations: d?.conversations, open_calls: d?.open_calls,
    },
  }));
  const eid = String(execution.execution_id);
  const eventSequence = (d as { event_sequence?: number } | undefined)?.event_sequence
    ?? execution.event_sequence;
  const input = (d as { input?: {
    user_message_id?: unknown;
    assistant_message_id?: unknown;
  } } | undefined)?.input;
  const messageIds = executionMessageIds(execution, input);
  if (!useSessionStore.getState().acceptExecutionUpdate(
    eid,
    eventSequence,
    execution.status,
    execution.session_id,
    messageIds,
  )) return;
  const observedRunningExecution = useSessionStore.getState().runningTasks[String(execution.session_id || "")]?.execution_id === eid;
  if (execution.session_id) {
    const attentionSessionId = String(execution.session_id);
    const attentionStatus = execution.status;
    void import("@/lib/desktop/attention").then(({ reportExecutionStatus }) =>
      reportExecutionStatus(eid, attentionSessionId, attentionStatus));
  }
  restoreForegroundExecutionTask(d?.foreground_task ?? execution.foreground_task, execution);
  const store = useSessionStore.getState();
  const sid = String(execution.session_id || "");
  if (typeof execution.status_version === "number") {
    observeAdmission(sid, { execution_id: eid, status_version: execution.status_version });
  }
  const terminal = TERMINAL.has(String(execution.status));
  if (terminal) {
    for (const decision of store.pendingDecisions) {
      if (decision.executionId === eid) store.dequeueDecision(decision.id);
    }
  }
  // restoreForegroundExecutionTask is the single owner of
  // reservation binding. A display anchor can be shared across
  // branches and is never evidence of foreground ownership.
  const task = sid ? store.runningTasks[sid] : undefined;
  if (
    task
    && task.execution_id === eid
    && typeof execution.status_version === "number"
    && (task.status_version === undefined || execution.status_version > task.status_version)
  ) {
    store.setRunningTaskFor(sid, {
      ...task,
      status_version: execution.status_version,
    }, "never");
  }
  const matches = task?.execution_id === eid;
  // cancelling 中间态不写回 runningTask（不许留 cancelling:true，
  // 那会把停止/发送一起禁用并卡住队列）；只在终态收尾。
  if (matches && terminal) {
    handleRunningTaskClear(sid, {
      execution_id: eid,
      ...(task?.msg_id ? { msg_id: task.msg_id } : {}),
    });
  }
  if (terminal) {
    // The page's own stop of this turn is answered here, once the
    // execution reports it ended; a command's answer only says the
    // stop is in force.
    let stopped = false;
    for (const [commandId, pendingCancel] of Object.entries(
      executionStops,
    )) {
      if (
        pendingCancel.sessionId === sid
        && pendingCancel.task.execution_id === eid
      ) {
        stopped = true;
        delete executionStops[commandId];
      }
    }
    if (stopped && execution.status === "cancelled") showToast(translateText("Stopped.", "已停止。"));
  }
  // The terminal execution frame releases the composer; the reply's
  // own terminal row reaches the chat as a transcript update. An old
  // execution must not clear a newer task occupying this session.
  const fresh = useSessionStore.getState();
  if (
    sid === useSessionStore.getState().currentSessionId
    && shouldReleaseAfterExecution(recovered, observedRunningExecution)
    && terminal
    && (!fresh.runningTasks[sid]
      || fresh.runningTasks[sid]?.execution_id === eid)
  ) {
    setRunning(false);
  }
}

type ExecutionCommandFrame = {
  command?: {
    command_id?: unknown;
    execution_id?: unknown;
    status?: unknown;
    result_version?: unknown;
    rejection_code?: unknown;
    latest_snapshot?: {
      execution_id?: unknown;
      session_id?: unknown;
      status?: unknown;
      status_version?: unknown;
      current_attempt_id?: unknown;
    };
  };
};

/** Apply the canonical exact-command acknowledgement before its paired
 * `execution.updated` frame. A stale rejection carries the authoritative
 * execution snapshot and must undo the local stop for that exact command. */
export function handleExecutionCommandUpdated(frame: unknown): void {
  const command = (frame as ExecutionCommandFrame | null)?.command;
  if (!command || typeof command !== "object") return;
  const commandId = typeof command.command_id === "string"
    ? command.command_id : "";
  const executionId = typeof command.execution_id === "string"
    ? command.execution_id : "";
  const status = String(command.status || "").toLowerCase();
  if (!commandId || !executionId) return;
  const pending = executionStops[commandId];
  // A stop of an execution that had already ended: nothing was left to
  // stop, and nothing failed. The execution's own frame settles the view.
  if (status === "already_terminal") {
    delete executionStops[commandId];
    return;
  }
  if (status !== "accepted" && status !== "applied" && status !== "rejected") {
    return;
  }
  if (status !== "rejected") {
    const resultVersion = typeof command.result_version === "number"
      ? command.result_version
      : command.latest_snapshot?.status_version;
    const store = useSessionStore.getState();
    const sessionId = pending?.sessionId
      || (typeof command.latest_snapshot?.session_id === "string"
        ? command.latest_snapshot.session_id
        : undefined)
      || Object.entries(store.runningTasks)
      .find(([, task]) => task.execution_id === executionId)?.[0];
    if (sessionId && typeof resultVersion === "number") {
      const current = store.runningTasks[sessionId];
      if (
        current
        && current.execution_id === executionId
        && !(current && typeof current.status_version === "number"
          && current.status_version > resultVersion)
      ) {
        store.setRunningTaskFor(sessionId, {
          ...current,
          execution_id: executionId,
          status_version: resultVersion,
        }, "never");
      }
    }
    // A stop's command answers that the stop is in force, not that the
    // turn has ended (a repeated stop is accepted while the turn still
    // runs): the execution's cancelled frame says "Stopped." and closes
    // the optimistic entry (use-ws).
    return;
  }

  // Rejections are broadcast to every tab; only the tab that sent the
  // command reports it (a steer's own row shows its outcome).
  if (pending) showToast(command.rejection_code
    ? translateText(`Execution request failed: ${command.rejection_code}`, `执行请求失败：${command.rejection_code}`)
    : translateText("Execution request failed.", "执行请求失败。"), { tone: "error" });
  const snapshot = command.latest_snapshot;
  const snapshotExecutionId = typeof snapshot?.execution_id === "string"
    ? snapshot.execution_id : "";
  const snapshotSessionId = typeof snapshot?.session_id === "string"
    ? snapshot.session_id : "";
  const snapshotVersion = snapshot?.status_version;
  // `latest_snapshot` is the canonical recovery payload. Without it a
  // rejection cannot prove that the execution still exists, so preserve the
  // optimistic stop and let the normal transcript/run-state reload settle it.
  if (
    !pending
    || snapshotExecutionId !== executionId
    || !snapshotSessionId
    || snapshotSessionId !== pending.sessionId
    || typeof snapshotVersion !== "number"
  ) {
    delete executionStops[commandId];
    return;
  }
  const store = useSessionStore.getState();
  const current = store.runningTasks[snapshotSessionId];
  // A queued follow-up may already own the session. An old rejection must
  // never replace that newer execution with the cancelled command's task.
  if ((current && !canProjectForegroundTask(current, pending.task))
    || store.executionUpdateOrders[executionId]?.terminal) {
    store.applyLocalChange(snapshotSessionId, { kind: "overlay_command_rejected", commandId });
    delete executionStops[commandId];
    return;
  }
  if (
    current
    && typeof current.status_version === "number"
    && current.status_version > snapshotVersion
  ) {
    // The slot already holds this turn at a newer version: it runs, so
    // the stop drawn over its reply goes, as for any other refusal.
    store.applyLocalChange(snapshotSessionId, { kind: "overlay_command_rejected", commandId });
    delete executionStops[commandId];
    return;
  }
  const ownsForeground = snapshot?.status !== "paused"
    && !(snapshot?.status === "reconciliation_required" && !snapshot?.current_attempt_id);
  const restoredTask = {
    ...pending.task,
    session_id: snapshotSessionId,
    execution_id: executionId,
    status_version: snapshotVersion,
    cancelling: false,
  };
  store.setRunningTaskFor(snapshotSessionId, ownsForeground ? restoredTask : null, "never");
  // The row keeps its server status; only what was drawn over it goes.
  store.applyLocalChange(snapshotSessionId, { kind: "overlay_command_rejected", commandId });
  if (snapshotSessionId === useSessionStore.getState().currentSessionId) {
    setRunning(ownsForeground);
    setRunActive(ownsForeground);
  }
  delete executionStops[commandId];
}

export const executionFrames: FrameHandlers = {
  "execution.updated": (msg) => updateExecution(msg, false),
  "execution.replay": (msg, connection) => {
    const d = msg.data;
    const replay = d as { snapshot?: Record<string, unknown>; event_cursor?: unknown; recovery?: string } | undefined;
    const snapshot = replay?.snapshot;
    const replayId = (msg as { execution_id?: string }).execution_id ?? snapshot?.execution_id;
    if (typeof replayId === "string") {
      connection.recovery.complete(replayId, TERMINAL.has(String(snapshot?.status)));
    }
    if (snapshot && typeof snapshot.execution_id === "string") {
      recordExecutionCursor(replay?.event_cursor, snapshot, true);
      updateExecution({ type: "execution.updated", execution: snapshot, data: snapshot, event_cursor: replay?.event_cursor } as never, true);
    }
  },
  "execution.command.updated": (msg) => {
    // Canonical command frames carry `command` at the envelope root.
    // Do not fall back to the removed legacy nested payload.
    handleExecutionCommandUpdated(msg);
  },
};
