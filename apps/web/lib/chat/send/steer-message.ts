"use client";

import { ExecutionApiError, getExecutionCommandReceipt, getExecutionSnapshot, postExecutionCommand, withdrawExecutionCommand } from "@/lib/net/execution/execution-client";
import type { RunningTask } from "@/lib/session-store/types";
import { useSessionStore } from "@/lib/session-store";
import { queuedMessagePayload } from "@/lib/chat/send/queued-attachments";
import { ownsSendBranch, queueFor, requestTerminalRunState, selectedSendBranch, useSendQueue } from "@/lib/chat/send/send-queue";
import { mayBeRunning } from "@/lib/chat/send/returned-sends";
import type { CommandResult, ExecutionCommand } from "@/lib/execution/execution-debugger";
import { onReconnected } from "@/lib/net/ws/change-bus";

/** A steer waiting to be confirmed: after a lost request, a backoff timer;
 *  while the server holds the command, the events that can change it. */
type Confirmation = { timer?: ReturnType<typeof setTimeout>; delay: number; stop?: () => void };
const confirmations = new Map<string, Confirmation>();
const confirmationKey = (sessionId: string, messageId: string) => `${sessionId}\0${messageId}`;

function clearConfirmation(key: string): void {
  const pending = confirmations.get(key);
  if (pending?.timer !== undefined) clearTimeout(pending.timer);
  pending?.stop?.();
  confirmations.delete(key);
}

// Steers typed before the turn had an execution id, waiting for one.
type SteerTarget = Pick<RunningTask, "execution_id" | "msg_id" | "client_request_id">;
function matchesTarget(target: SteerTarget | null | undefined, task: SteerTarget): boolean {
  if (!target) return false;
  if (target.execution_id) return target.execution_id === task.execution_id;
  if (target.msg_id && target.msg_id !== task.msg_id) return false;
  return !target.client_request_id || !task.client_request_id || target.client_request_id === task.client_request_id;
}

/** A replacement can start and finish during a single await. Bind a
 *  provisional target once when its actual execution becomes known. */
export function observeSteerTarget(
  sessionId: string, original: SteerTarget | null, onReplace?: () => void,
) {
  let target = original;
  let replaced = false;
  const observe = (task?: SteerTarget) => {
    if (!task || replaced) return;
    if (!matchesTarget(target, task)) {
      replaced = true;
      onReplace?.();
    } else if (!target?.execution_id && task.execution_id) target = task;
  };
  observe(useSessionStore.getState().runningTasks[sessionId]);
  const close = useSessionStore.subscribe?.((state, previous) => {
    if (state.runningTasks !== previous.runningTasks) observe(state.runningTasks[sessionId]);
  });
  return {
    get target() { return target; },
    get replaced() {
      observe(useSessionStore.getState().runningTasks[sessionId]);
      return replaced;
    },
    close: () => close?.(),
  };
}

const awaitingExecution = new Map<string, SteerTarget>();
let unsubscribeExecutionWatch: (() => void) | null = null;

function retryWhenExecutionKnown(sessionId: string, messageId: string, target: SteerTarget): void {
  awaitingExecution.set(confirmationKey(sessionId, messageId), target);
  if (unsubscribeExecutionWatch || typeof useSessionStore.subscribe !== "function") return;
  unsubscribeExecutionWatch = useSessionStore.subscribe((state, previous) => {
    if (state.runningTasks === previous.runningTasks) return;
    for (const [key, target] of Array.from(awaitingExecution)) {
      const [sid, id] = key.split("\0");
      const task = state.runningTasks[sid];
      if (task && !task.execution_id && matchesTarget(target, task)) continue;
      awaitingExecution.delete(key);
      // With the id the steer goes to that execution; without a task the
      // turn ended and the row drains as the next turn.
      const row = queueFor(sid).find(item => item.id === id);
      if (task && row?.steerError === "retry") void steerQueuedMessage(sid, id, target);
    }
    if (!awaitingExecution.size) {
      unsubscribeExecutionWatch?.();
      unsubscribeExecutionWatch = null;
    }
  });
}

/** The turn this steer was meant for is gone. A different task,
 *  including one still awaiting its ID, keeps the instruction as a draft.
 *  Only an empty slot lets the queue deliver it as the next turn. */
function targetGone(sessionId: string): "ended" | "unavailable" {
  return useSessionStore.getState().runningTasks[sessionId] ? "ended" : "unavailable";
}

/** Ask about the steer's command again. A request that got no answer is
 *  tried again after a growing pause. A command the server holds (accepted,
 *  applying, or unknown after a take-back) is asked about when something
 *  can have changed it: its execution moved, the conversation's run
 *  changed, or the socket came back. After the turn leaves, use backoff. */
function confirmLater(sessionId: string, messageId: string, transportFailed: boolean): void {
  const key = confirmationKey(sessionId, messageId);
  const command = queueFor(sessionId).find(row => row.id === messageId)?.steerCommand;
  if (!command) { clearConfirmation(key); return; }
  const executionId = command.execution_id;
  const prior = confirmations.get(key);
  if (prior?.timer !== undefined) clearTimeout(prior.timer);
  prior?.stop?.();
  // A transcript read may settle the delivery independently of the
  // command endpoint. Retire the observer or backoff timer in either case.
  const offQueue = useSendQueue.subscribe((state, previous) => {
    if (state.queues[sessionId] !== previous.queues[sessionId]
        && !holdsCommand(sessionId, messageId, command.command_id)) clearConfirmation(key);
  });
  // The last clear can precede the accepted receipt. There is no longer
  // an execution to notify this listener. Confirm only the original ID.
  if (transportFailed || useSessionStore.getState().runningTasks[sessionId]?.execution_id !== executionId) {
    const offRun = useSessionStore.subscribe?.((state, previous) => {
      const task = state.runningTasks[sessionId];
      if (!task || task === previous.runningTasks[sessionId] || task.execution_id === executionId) return;
      const row = queueFor(sessionId).find(item => item.id === messageId);
      if (row?.steerCommand?.command_id === command.command_id && !row.steerReplaced) {
        useSendQueue.getState().setSteering(sessionId, messageId, { steerReplaced: true });
      }
    });
    const pending: Confirmation = {
      stop: () => { offQueue(); offRun?.(); },
      delay: Math.min((prior?.delay ?? 750) * 2, 30000),
    };
    pending.timer = setTimeout(() => {
      pending.timer = undefined;
      void steerQueuedMessage(sessionId, messageId);
    }, pending.delay);
    confirmations.set(key, pending);
    return;
  }
  const pending: Confirmation = { delay: 750 };
  const again = () => {
    if (confirmations.get(key) !== pending) return;
    pending.stop?.();
    pending.stop = undefined;
    void steerQueuedMessage(sessionId, messageId);
  };
  const onExecution = (event: Event) => {
    const moved = (event as CustomEvent<{ execution?: { execution_id?: string } }>).detail?.execution?.execution_id;
    if (!executionId || !moved || moved === executionId) again();
  };
  const events = typeof window !== "undefined" && typeof window.addEventListener === "function" ? window : null;
  events?.addEventListener("op:execution-update", onExecution);
  const offRun = typeof useSessionStore.subscribe === "function"
    ? useSessionStore.subscribe((state, previous) => {
      if (state.runningTasks[sessionId] !== previous.runningTasks[sessionId]) again();
    })
    : () => {};
  const offOpen = onReconnected(again);
  pending.stop = () => {
    events?.removeEventListener("op:execution-update", onExecution);
    offRun();
    offOpen();
    offQueue();
  };
  confirmations.set(key, pending);
}

function holdsCommand(sessionId: string, messageId: string, commandId: string): boolean {
  return queueFor(sessionId).find(row => row.id === messageId)?.steerCommand?.command_id === commandId;
}

/** Resolves once no steer request for the row is in flight. */
function requestSettled(sessionId: string, messageId: string): Promise<void> {
  const busy = () => queueFor(sessionId).some(row => row.id === messageId && row.injecting);
  if (!busy()) return Promise.resolve();
  return new Promise((resolve) => {
    const stop = useSendQueue.subscribe(() => {
      if (busy()) return;
      stop();
      resolve();
    });
  });
}

/** Take a message back from the current turn while its steer still waits
 *  for a safe point, so it can be edited or removed. True when the row is an
 *  held draft again; false when the turn already has the message
 *  (the row then leaves the queue as delivered) or the answer is unknown. */
export async function takeBackQueuedSteer(sessionId: string, messageId: string): Promise<boolean> {
  await requestSettled(sessionId, messageId);
  const command = queueFor(sessionId).find(row => row.id === messageId)?.steerCommand;
  if (!command) return queueFor(sessionId).some(row => row.id === messageId);
  const key = confirmationKey(sessionId, messageId);
  clearConfirmation(key);
  const queue = useSendQueue.getState();
  // The editor may not open immediately, for example while IndexedDB
  // restores the files. Withdrawal alone never authorizes a new turn.
  const release = () => queue.setSteering(sessionId, messageId, {
    steerCommand: undefined, steerError: "withdrawn", steerReplaced: undefined,
  });
  try {
    const result = await withdrawExecutionCommand(command.command_id, AbortSignal.timeout(15000), sessionId);
    if (!holdsCommand(sessionId, messageId, command.command_id)) return false;
    if (result.withdrawn) { release(); return true; }
    if (result.command.status === "applied") { queue.remove(sessionId, messageId); return false; }
  } catch (error) {
    if (!holdsCommand(sessionId, messageId, command.command_id)) return false;
    // No accessible receipt. Keep the draft for the user to review.
    if (error instanceof ExecutionApiError && error.status === 404) { release(); return true; }
  }
  // Still on its way into the turn, or unknown: keep confirming it.
  confirmLater(sessionId, messageId, false);
  return false;
}

/** The queue is the fallback; this path never cancels an execution. */
export async function steerQueuedMessage(
  sessionId: string, messageId: string, intended?: SteerTarget | null,
): Promise<boolean> {
  const entry = queueFor(sessionId).find(item => item.id === messageId);
  const key = confirmationKey(sessionId, messageId);
  if (!entry) { clearConfirmation(key); return false; }
  if (entry.editing || entry.injecting) return false;
  const canSubmit = () => {
    // An ACK may have bound a provisional row while the snapshot loaded.
    const row = queueFor(sessionId).find(item => item.id === messageId);
    const task = useSessionStore.getState().runningTasks[sessionId];
    return row && ownsSendBranch(row, selectedSendBranch(sessionId))
      && (!task?.branch_id || task.branch_id === row.branchId);
  };
  // A command already posted is confirmed by its immutable receipt even
  // after checkout. Only a new submission requires the selected branch.
  if (!entry.steerCommand && (entry.recording || entry.deliveryError || entry.attachmentsPending || entry.storedAttachmentIds || !canSubmit())) return false;
  // A send that might be running must not also be submitted as a steer.
  if (!entry.steerCommand && mayBeRunning(entry.request)) return false;
  const pending = confirmations.get(key);
  if (pending?.timer !== undefined) {
    clearTimeout(pending.timer);
    pending.timer = undefined;
  }
  const queue = useSendQueue.getState();
  queue.setSteering(sessionId, messageId, { injecting: true,
    ...(entry.steerCommand ? {} : { steerError: undefined }) });
  // Identity belongs to this user intent, not to a later version retry.
  const current = useSessionStore.getState().runningTasks[sessionId];
  const target = entry.steerCommand
    ? { execution_id: entry.steerCommand.execution_id, msg_id: "" }
    : intended === undefined ? current : intended;
  const targetId = target?.execution_id || current?.execution_id;
  const observed = observeSteerTarget(sessionId, target ?? null, () => {
    // A reload can happen before the outstanding request settles.
    const row = queueFor(sessionId).find(item => item.id === messageId);
    if (!row || row.steerError === "cancelled") return;
    queue.setSteering(sessionId, messageId, row.steerCommand
      ? { steerReplaced: true, steerError: "unconfirmed" }
      : { steerError: "ended" });
  });
  const replaced = () => Boolean(entry.steerCommand && entry.steerReplaced) || observed.replaced;
  const stopped = () => queueFor(sessionId).find(row => row.id === messageId)?.steerError === "cancelled";
  let command: Omit<ExecutionCommand, "payload"> | undefined = entry.steerCommand;
  try {
    // A receipt read does not need the files, even while they are loading.
    const submission = command ? null : queuedMessagePayload(entry);
    if (submission && Array.from(submission.text).length > 4096) {
      queue.setSteering(sessionId, messageId, { steerError: "too_long" });
      return false;
    }
    // One retry is allowed only after a definitive version-conflict receipt.
    for (let attempt = 0; attempt < 2; attempt++) {
      if (!command) {
        if (stopped() || !canSubmit()) return false;
        const task = useSessionStore.getState().runningTasks[sessionId];
        if (replaced() || (targetId && !task)) {
          queue.setSteering(sessionId, messageId, { steerError: targetGone(sessionId) });
          return false;
        }
        if (!task) return false;
        if (!task.execution_id) {
          queue.setSteering(sessionId, messageId, { steerError: "retry" });
          retryWhenExecutionKnown(sessionId, messageId, target ?? task);
          return false;
        }
        const snapshot = await getExecutionSnapshot(task.execution_id, AbortSignal.timeout(15000), sessionId);
        if (stopped() || !canSubmit()) return false;
        if (replaced() || useSessionStore.getState().runningTasks[sessionId]?.execution_id !== targetId) {
          queue.setSteering(sessionId, messageId, { steerError: targetGone(sessionId) });
          return false;
        }
        const foreground = snapshot.foreground_task;
        if (foreground?.branch_id ? foreground.branch_id !== selectedSendBranch(sessionId) : foreground?.side_branch) {
          // Another device can change the selected execution before the
          // local session read catches up. Never steer it from this draft.
          queue.setSteering(sessionId, messageId, { steerError: "ended" });
          return false;
        }
        if (snapshot.execution_id === task.execution_id && snapshot.session_id === sessionId
          && ["completed", "failed", "interrupted", "cancelled"].includes(snapshot.status)) {
          requestTerminalRunState(sessionId, task.execution_id);
        }
        if (!queueFor(sessionId).some(item => item.id === messageId)
          || snapshot.session_id !== sessionId || snapshot.execution_id !== task.execution_id
          || !snapshot.capabilities?.steer || !["running", "paused", "pausing"].includes(snapshot.status)) {
          queue.setSteering(sessionId, messageId, { steerError: snapshot.status === "cancelled" || snapshot.status === "cancelling" ? "cancelled" : "unavailable" });
          return false;
        }
        command = {
          type: "execution.command", action: "execution.steer", command_id: crypto.randomUUID(),
          execution_id: snapshot.execution_id, expected_version: snapshot.status_version,
        };
        queue.setSteering(sessionId, messageId, { steerCommand: command });
      }
      let result: CommandResult;
      try {
        const signal = AbortSignal.timeout(15000);
        if (submission) {
          const { text, attachments } = submission;
          const payload = attachments.length ? { message: text, attachments } : { message: text };
          result = await postExecutionCommand({ ...command, payload }, signal, sessionId);
        } else {
          result = await getExecutionCommandReceipt(command, signal, sessionId);
        }
      } catch (error) {
        if (!submission) throw error;
        if (error instanceof ExecutionApiError && error.command?.command_id === command.command_id
          && error.command.status === "rejected") result = error.command;
        else if (error instanceof ExecutionApiError && error.status >= 400 && error.status < 500
          && ![408, 409].includes(error.status)) {
          queue.setSteering(sessionId, messageId, { steerCommand: undefined, steerError: stopped() ? "cancelled" : "unavailable" });
          return false;
        } else throw error;
      }
      if (result.command_id !== command.command_id) throw new Error("Unconfirmed command acknowledgement");
      // Taken back while this request was out: the row is no longer this
      // command's, whatever the receipt says.
      if (!holdsCommand(sessionId, messageId, command.command_id)) return false;
      if (result.status === "applied") {
        clearConfirmation(key);
        queue.remove(sessionId, messageId);
        return true;
      }
      if (["accepted", "applying"].includes(result.status)) {
        if (!stopped()) queue.setSteering(sessionId, messageId, {steerError: undefined});
        // The server owns this command, but delivery is not complete until the
        // instruction has been persisted in the conversation.
        confirmLater(sessionId, messageId, false);
        return false;
      }
      if (result.status !== "rejected") throw new Error("Unconfirmed command outcome");
      clearConfirmation(key);
      queue.setSteering(sessionId, messageId, { steerCommand: undefined });
      command = undefined;
      if (stopped() || result.rejection_code === "superseded_by_cancel" || result.rejection_code === "withdrawn") {
        queue.setSteering(sessionId, messageId, { steerError: "cancelled" });
        return false;
      }
      if (targetId && (result.rejection_code === "execution_finished" || result.rejection_code === "invalid_state")) {
        requestTerminalRunState(sessionId, targetId);
      }
      if (submission && result.rejection_code === "stale_version" && attempt === 0) continue;
      queue.setSteering(sessionId, messageId, { steerError: "unavailable" });
      return false;
    }
    return false;
  } catch {
    if (command && !holdsCommand(sessionId, messageId, command.command_id)) return false;
    if (!stopped()) queue.setSteering(sessionId, messageId, { steerError: command ? "unconfirmed" : "retry" });
    if (command) confirmLater(sessionId, messageId, true);
    return false;
  } finally {
    // All fallback paths become eligible for ordinary delivery here,
    // including validation failures and delayed negative receipts.
    const row = queueFor(sessionId).find(item => item.id === messageId);
    const hold = replaced();
    observed.close();
    queue.setSteering(sessionId, messageId, {
      injecting: false,
      steerReplaced: row?.steerCommand && hold ? true : undefined,
      ...(hold && row?.steerError !== "cancelled"
        ? { steerError: row?.steerCommand ? "unconfirmed" as const : "ended" as const }
        : {}),
    });
    queue.drain(sessionId);
  }
}
