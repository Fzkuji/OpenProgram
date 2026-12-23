import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { markListArrived } from "@/lib/net/startup-ready";
import { showToast } from "@/lib/format-utils/toast";
import { settleFunctionRetry } from "../actions/function-retry";
/**
 * Chat-page WebSocket handlers.
 *
 * TS port of the legacy `public/js/chat/{init,chat-ws,chat}.js`. These
 * are the WS message handlers (`chat_ack` / `chat_response` / `status`
 * / `sessions_list` / `running_task`) plus the retry / follow-up glue.
 * `useWS` calls the exported functions directly.
 *
 * Imported for side effects + `initChatPage()` by `useWS`.
 */

import { bindPendingStop, finishStopHold, finishStoppedSend, stopHolds } from "@/lib/chat/run/pending-stop";
import { forgetConfirmedAdmission, observeAdmission } from "@/lib/chat/send/chat-admission";
import {
  fetchBranches,
  newSession,
  refreshBranchBadge,
  refreshChannelBadge,
  refreshBranchTokens,
} from "./conversations";
import {
  mirrorMergeConvs,
  mirrorSetConvs,
  mirrorUpsertConv,
} from "./conv-store-mirror";
import {
  responseSessionId,
  responseTargetsActiveChat,
} from "./chat-response-routing";
import {
  draftChannelChoiceHost,
  dropDraftChannelChoice,
} from "../actions/draft-channel-choice";
import { runtimeState, getSocket } from "../state";
import { escHtml } from "../dom/esc-html";
import { setWelcomeVisible } from "../helpers";
import {
  setRunning,
  updatePauseBtn,
  refreshStatusSource,
} from "../ui";
import { loadAgentSettings } from "../providers";
import { refreshHistoryContextRange } from "../dag";
import { chatAckIsActive, isDraftSession, useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { visibleSessionIds } from "@/lib/tabs/navigation/shell-session";
import { selectRow, useSessionStore } from "@/lib/session-store";
import { offSelectedBranch } from "@/lib/chat/run/selected-branch";
import {
  warmContextBreakdown,
  writeContextBreakdownCache,
} from "@/lib/chat/context-breakdown-cache";
import {
  acknowledgePendingUserText,
  clearPendingFirstAck,
  clearPendingUserText,
  getPendingUserMessageId,
  getPendingUserText,
  hasPendingFirstAck,
  hasPendingUserText,
} from "@/lib/chat/send/pending-user-text";
import { conflictsWithPendingAck, frameNamesPendingSend, rejectUnadmittedSend } from "@/lib/net/ws/unacked-sends";
import { forgetQueuedSends, settleDelivered } from "@/lib/chat/send/send-queue";
import { hasUnansweredSend } from "@/lib/chat/send/returned-sends";
import {
  canProjectForegroundTask,
  projectRunTask,
  shouldHonorRunningTaskClear,
  type ClearedTaskIdentity,
} from "@/lib/chat/decisions/running-task-clear";
import { translateText } from "@/lib/i18n";
import { recentConversations } from "@/lib/session-store/conversation-views";
import { cacheSessionList } from "@/lib/mobile/session-list-cache";
import { isBeingStopped, isOpen } from "../../chat/transcript/row-status.ts";
import { appendLocalNotice } from "@/lib/chat/transcript/apply-read";
import type { TurnWindow, WireTurn } from "@/lib/chat/history/history-window";
import { applyFirstRead } from "./transcript-updates";

/** The app's single draft-channel-choice host (module-level, backed by
 *  `runtimeState._pendingChannelChoice`). */
const choiceHost = draftChannelChoiceHost;

/* ===== Run-active flag =========================================== */

// `data-run-active` on #chatMessages drives CSS greying-out of
// Edit/Retry while a run is in flight.
export function setRunActive(active: boolean): void {
  if (typeof document === "undefined") return;
  const c = document.getElementById("chatMessages");
  if (c) c.setAttribute("data-run-active", active ? "true" : "false");
}

// The flag is one DOM attribute for whichever chat the shell shows: it
// follows that chat's running task, so switching chats never carries the
// previous chat's run over. Explicit setRunActive calls (a retry before its
// running_task arrives) hold until the shown chat or its task changes.
let runActiveShown: { key: string | null; running: boolean } | null = null;
useSessionStore.subscribe((s) => {
  const key = s.activeChatKey ?? s.currentSessionId ?? null;
  const running = Boolean(key && s.runningTasks[key]);
  if (runActiveShown?.key === key && runActiveShown.running === running) return;
  runActiveShown = { key, running };
  runtimeState.isRunning = running;
  if (!running) runtimeState.isPaused = false;
  setRunActive(running);
  refreshStatusSource();
});

/* ===== chat_ack / chat_response / status ========================= */

interface ChatAckData {
  admitted_branch_id?: string;
  /** A duplicate receipt proves admission but may describe a past turn. */
  receiptStatus?: string;
  session_id?: string;
  client_request_id?: string;
  msg_id?: string;
  /** The reply row the server writes for this turn. */
  reply_id?: string;
  execution_id?: string;
  status_version?: number;
  /** Effective permission mode the backend adopted for this turn. */
  permission_mode?: string;
  /** Set by a function dispatch (retry_function) whose top-level code node
   *  was pre-created on disk at dispatch time — lets us hydrate the
   *  transcript immediately instead of waiting for the first tree_update. */
  function_run?: boolean;
  retry_request_id?: string;
  /** Set when a Job (sub-agent or a message from another conversation)
   *  accepted its own turn in this session. */
  job_id?: string;
  /** What the view holds, for a socket that held no view of this session. */
  first_read?: { turns: WireTurn[]; window: TurnWindow };
}

function terminalReceipt(status?: string): boolean {
  return ["completed", "failed", "cancelled", "interrupted"].includes(status ?? "");
}

/** The receipt identifies the original turn but carries no reply. The
 * session reader owns both the transcript and the embedded branch list. */
function recoverTerminalTurn(sid: string, executionId: string, messageId: string): boolean {
  forgetConfirmedAdmission(sid, executionId);
  useSessionStore.getState().recordTerminalReceipt(executionId, sid, messageId);
  return requestSessionLoad({ action: "load_session", session_id: sid }, true);
}

/** The ACK has already settled the draft. The terminal receipt still owns
 * one transcript repair even if a run clear has already released the queue. */
export function finishAcknowledgedReceipt(data: ChatAckData): void {
  const { session_id: sid, execution_id: eid, msg_id: msg, client_request_id: request, status_version: version } = data;
  if (!sid || !eid || !msg || !request || !terminalReceipt(data.receiptStatus)
    || version === undefined || !Number.isSafeInteger(version) || hasPendingUserText(sid)) return;
  const state = useSessionStore.getState();
  const current = state.runningTasks[sid];
  if (current && (current.execution_id !== eid || current.msg_id !== msg
    || (current.client_request_id && current.client_request_id !== request)
    || version < (current.status_version ?? 0))) return;
  const held = stopHolds.get(sid);
  if (held && held.executionId !== eid) return;
  recoverTerminalTurn(sid, eid, msg);
  if (current || held) handleRunningTaskClear(sid, data);
}

export function wsHandleChatAck(data: ChatAckData): void {
  // A Job's turn is not the conversation's: it neither runs the session
  // nor consumes the composer's pending text (see wsHandleChatResponse).
  if (data.job_id) return;
  if (data.session_id && conflictsWithPendingAck(data.session_id, data)) return;
  const sid = data.session_id;
  if (sid && offSelectedBranch(data.admitted_branch_id,
    useSessionStore.getState().composerSettingsBySession[sid]?.active_branch_id)) {
    if (!data.client_request_id || !frameNamesPendingSend(sid, data)) return;
    // A checkout won the race. Settle the original send and its Stop, but
    // never put its transcript, permissions or execution on the new branch.
    const pending = getPendingUserMessageId(sid);
    acknowledgePendingUserText(sid);
    clearPendingUserText(sid);
    clearPendingFirstAck(sid);
    const state = useSessionStore.getState();
    if (pending) state.applyLocalChange(sid, { kind: "local_remove", rowId: pending });
    if (terminalReceipt(data.receiptStatus)) finishStoppedSend(sid, data.client_request_id, data.execution_id);
    else bindPendingStop(sid, data, "ack");
    const current = state.runningTasks[sid];
    if (current?.client_request_id === data.client_request_id && !current.msg_id && !current.execution_id) {
      state.setRunningTaskFor(sid, null, "always");
    }
    return;
  }
  if (sid && data.client_request_id && frameNamesPendingSend(sid, data)) settleDelivered(sid, data.client_request_id);
  if (data.session_id && data.first_read) applyFirstRead(data.session_id, data.first_read);
  if (data.session_id && data.function_run) settleFunctionRetry(data.session_id, data.retry_request_id);
  if (data.session_id) {
    const sid = data.session_id;
    const tabs = useCenterTabs.getState();
    const isActive = chatAckIsActive(sid);
    tabs.markSessionReady(sid);
    dropDraftChannelChoice(choiceHost, sid, isActive);
    const pendingProjectId =
      useSessionStore.getState().pendingProjectsByChat[sid];
    const sock = getSocket();
    if (
      pendingProjectId &&
      sock &&
      sock.readyState === WebSocket.OPEN
    ) {
      try {
        sock.send(
          JSON.stringify({
            action: "set_session_project",
            session_id: sid,
            project_id: pendingProjectId,
          }),
        );
        useSessionStore.getState().takePendingProject(sid);
        window.dispatchEvent(new Event("project-changed"));
      } catch {
        // Keep the pending entry when the socket closes between the
        // readyState check and send so the project choice is not lost.
      }
    }
    if (isActive) {
      runtimeState.currentSessionId = sid;
      // The draft's /chat entry becomes the conversation's URL: one history
      // entry per conversation, so Back never lands on an empty /chat under
      // this tab. A page shown from the tab (Settings…) keeps its own URL.
      const path = window.location.pathname;
      if (path !== "/s/" + sid && (path === "/chat" || path.startsWith("/s/"))) {
        history.replaceState(null, "", "/s/" + sid);
      }
    }
    if (typeof data.permission_mode === "string" && data.permission_mode
      && !useSessionStore.getState().composerSettingsBySession[sid]?.permission_version) {
      useSessionStore.getState().setComposerSettings(
        { effective_permission: data.permission_mode },
        sid,
      );
    }
    const convs = runtimeState.conversations;
    if (!convs[sid]) {
      // Seed a preview + created_at from the just-sent user text so the
      // row shows in the sidebar IMMEDIATELY (on run start), not after
      // the turn finishes. Without a preview, isEmptyPlaceholder() filters
      // a "New conversation"-titled row out until the backend re-lists it
      // with a preview at turn end — which read as "the chat only appears
      // after it's done".
      const pending = getPendingUserText(sid) || "";
      const preview = pending.trim().replace(/\s+/g, " ").slice(0, 80);
      convs[sid] = {
        id: sid,
        title: "New conversation",
        messages: [],
        preview: preview || null,
        created_at: Date.now() / 1000,
      };
    }
    // Keep the ACK boundary here as well as in the message reducer so a
    // direct handler call cannot clear a composer before backend acceptance.
    // An ack naming another request leaves this client's pending send alone.
    if (frameNamesPendingSend(sid, data)) {
      acknowledgePendingUserText(sid);
      clearPendingUserText(sid);
      clearPendingFirstAck(sid);
    }
    // Mirror the (seeded or pre-existing) conv into the React store so the
    // sidebar row appears IMMEDIATELY — store.conversations is the
    // sidebar's source of truth.
    mirrorUpsertConv(convs[sid]);
    // Light the row's running animation (convRunningFlow) on THIS tab
    // immediately — keyed on the real sid the server just assigned, so
    // it's idempotent with the incoming running_task broadcast (which
    // overwrites the same key with a richer payload). Without this the
    // sending tab's row appears but doesn't flow until that round-trip.
    // A Stop pressed before this ack is sent now that the turn has a name.
    // A stop names its execution; the version (absent from a function
    // run's ack) is only what the page last saw.
    const state = useSessionStore.getState();
    const current = state.runningTasks[sid];
    const finished = Boolean(data.execution_id && state.executionUpdateOrders[data.execution_id]?.terminal)
      || terminalReceipt(data.receiptStatus);
    const identified = current && (current.execution_id || current.msg_id || current.op_id);
    const canBind = !data.receiptStatus && !finished && (!identified || canProjectForegroundTask(current, data));
    const recovering = finished && data.receiptStatus && data.execution_id && data.msg_id
      && recoverTerminalTurn(sid, data.execution_id, data.msg_id);
    const stoppedSendEnded = finished && data.client_request_id && finishStoppedSend(sid, data.client_request_id, data.execution_id);
    const stop = finished ? "unrelated" : bindPendingStop(sid, data, "ack");
    const stoppedOptimistically = stop === "stopping";
    if (stoppedOptimistically) {
      if (isActive && canBind) setRunning(false);
    } else if (canBind) {
      handleRunningTask(data.admitted_branch_id ? { ...data, branch_id: data.admitted_branch_id } : data);
    } else if (finished && ((!identified && (current || stoppedSendEnded))
      || (data.execution_id && current?.execution_id === data.execution_id))) {
      state.setRunningTaskFor(sid, null, "always");
      if (isActive) setRunning(false);
    }
    if (data.receiptStatus && !finished && !identified && current) {
      void import("@/lib/chat/send/send-queue").then(m => m.recheckRunState(sid));
    }
    if (isActive) {
      void loadAgentSettings();
      refreshChannelBadge();
    }
    if (!recovering) {
      // A fresh session has no branch list until its first accepted turn.
      delete runtimeState._branchesByConv[sid];
      fetchBranches(sid).then(() => {
        if (isActive) refreshBranchBadge();
      });
    }
    if (isActive && canBind && !stoppedOptimistically) setRunActive(true);
  }
}

interface ChatResponseData {
  type?: string;
  session_id?: string;
  [k: string]: unknown;
}

function frameOffSelection(data: ChatResponseData): boolean {
  const sid = typeof data.session_id === "string" ? data.session_id : null;
  if (!sid) return false;
  const selected = useSessionStore.getState().composerSettingsBySession[sid]?.active_branch_id;
  return offSelectedBranch(data.branch_id, selected);
}

export function wsHandleChatResponse(data: ChatResponseData): void {
  // A sub-agent's frames (a Job working in this session) end the Job's
  // own turn, not the conversation's: no running-state, unread or reply
  // bookkeeping here. chat-stream keeps them for the agent's step row.
  if (data.job_id) return;
  // Duplicate receipts are validated before either reducer by receiveAdmission.
  if (data.type === "error" && data.code === "request_admitted") return;
  // A turn on a branch the person switched away from runs on; its frames
  // change nothing on the branch shown, whose run state is its own.
  if (frameOffSelection(data)) return;
  // A bound chat's reply did not reach its channel conversation. The turn
  // itself is finished and unaffected; only the user needs to know.
  if (data.type === "channel_delivery_failed") {
    showChannelDeliveryFailure(data);
    return;
  }
  if (data.type === "error" && typeof data.retry_request_id === "string") {
    settleFunctionRetry(data.session_id || "", data.retry_request_id, String(data.content || "Retry failed"));
    return;
  }
  // `run_active` is a REJECTION of a turn that never started, not the end
  // of one. The chat-stream reducer re-queues the text; this side must
  // stay out of it entirely — falling through would clear the running
  // task of the run that is still going and append an assistant row for
  // a reply that will never exist.
  if (data && data.type === "error"
      && (data as { code?: unknown }).code === "run_active") return;
  // An error with no msg_id answers a request, not a turn (a local command
  // that could not run, a malformed chat frame, a failed compaction). No
  // reply row will carry it, so it surfaces as a toast; when it rejects
  // this client's own send, that turn's bubble and run state settle too.
  if (data && data.type === "error" && !data.msg_id) {
    if (settleUnscopedChatError(data)) return;
  }
  // An error that ends a turn before its ack (the frame's msg_id is fresh,
  // no reply stands behind it) leaves only the send's reservation in the
  // running slot; a running turn's slot names its ids and stays.
  if (data && data.type === "error" && typeof data.session_id === "string") {
    // The rejection callback can already have submitted another turn.
    if (!hasPendingUserText(data.session_id)) clearSendPlaceholder(data.session_id);
  }
  // Cancelled envelope without a msg_id is the force-stop signal.
  if (data && data.type === "cancelled") {
    const sid = responseSessionId(data, runtimeState.currentSessionId);
    const honored = handleRunningTaskClear(sid ?? undefined, {
      execution_id: typeof data.execution_id === "string" ? data.execution_id : undefined,
      msg_id: typeof data.msg_id === "string" ? data.msg_id : undefined,
    });
    if (!honored) return;
    if (!responseTargetsActiveChat(data, runtimeState.currentSessionId)) return;
    try {
      const rp = document.getElementById("runtime_pending");
      if (rp && rp.parentNode) rp.parentNode.removeChild(rp);
    } catch {
      /* ignore */
    }
    Object.keys(runtimeState.pendingResponses).forEach((k) => {
      delete runtimeState.pendingResponses[k];
    });
    setRunActive(false);
    setRunning(false);
    return;
  }
  handleChatResponse(data);
  if (data && (data.type === "result" || data.type === "error")) {
    if (responseTargetsActiveChat(data, runtimeState.currentSessionId)) {
      // From the store, not from the frame: a nested result (an inline
      // Agent finishing, turn_continues) leaves the turn running, and Edit
      // and Retry stay disabled until it ends.
      const sid = runtimeState.currentSessionId;
      setRunActive(Boolean(sid && useSessionStore.getState().runningTasks[sid]));
    }
  }
}

/** The first send of a New chat lost its answer, and now the server lists the
 *  conversation: the chat is no draft any more, and a read says whether it
 *  holds the message. */
function readListedDraft(sid: string): void {
  if (!runtimeState.conversations[sid] || !isDraftSession(sid) || !hasUnansweredSend(sid)
    || hasPendingUserText(sid)) return;
  const shown = chatAckIsActive(sid);
  useCenterTabs.getState().markSessionReady(sid);
  if (!shown) return;
  runtimeState.currentSessionId = sid;
  useSessionStore.getState().setCurrentConv(sid);
  if (window.location.pathname === "/chat") history.replaceState(null, "", "/s/" + sid);
  requestSessionLoad({ action: "load_session", session_id: sid });
}

interface StatusMsg {
  paused?: boolean;
  stopped?: boolean;
}

export function wsHandleStatus(msg: StatusMsg): void {
  runtimeState.isPaused = !!msg.paused;
  if (msg.stopped) {
    runtimeState.isRunning = false;
  }
  updatePauseBtn();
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
  const pending = runtimeState._optimisticCancels[commandId];
  // A stop of an execution that had already ended: nothing was left to
  // stop, and nothing failed. The execution's own frame settles the view.
  if (status === "already_terminal") {
    delete runtimeState._optimisticCancels[commandId];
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
  if (pending) showToast(`Execution request failed: ${command.rejection_code || "unknown error"}`, { tone: "error" });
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
    delete runtimeState._optimisticCancels[commandId];
    return;
  }
  const store = useSessionStore.getState();
  const current = store.runningTasks[snapshotSessionId];
  // A queued follow-up may already own the session. An old rejection must
  // never replace that newer execution with the cancelled command's task.
  if ((current && !canProjectForegroundTask(current, pending.task))
    || store.executionUpdateOrders[executionId]?.terminal) {
    store.applyLocalChange(snapshotSessionId, { kind: "overlay_command_rejected", commandId });
    delete runtimeState._optimisticCancels[commandId];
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
    delete runtimeState._optimisticCancels[commandId];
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
  if (snapshotSessionId === runtimeState.currentSessionId) {
    runtimeState.isPaused = String(snapshot?.status || "") === "paused";
    setRunning(ownsForeground);
    setRunActive(ownsForeground);
    updatePauseBtn();
  }
  delete runtimeState._optimisticCancels[commandId];
}

/* ===== sessions_list / running_task ============================== */

interface SessionRow {
  id: string;
  title?: string;
  created_at?: number;
  /** 最后活跃时间（服务端每次列表都带上，权威值总是覆盖）。 */
  updated_at?: number;
  /** Sidebar placement in the project list (see sessions-list helpers). */
  sort_at?: number;
  sort_since?: number;
  channel?: string | null;
  harness?: string | null;
  model?: string | null;
  account_id?: string | null;
  peer?: string | null;
  peer_display?: string | null;
  source?: string | null;
  /** The outside agent it was brought in from. */
  origin?: string | null;
  agent_id?: string | null;
  preview?: string | null;
  pinned?: boolean;
  archived?: boolean;
  group?: string | null;
  /** Lifecycle status for the sidebar's leading dot (Claude-Code-style):
   *  "needs_input" → amber, "done" → completed, "failed" → the last turn
   *  failed; "done"/"failed" pair with `unread` for the blue/red dot. */
  status?: "needs_input" | "done" | "failed" | "running" | "idle" | null;
  /** Finished result not yet opened → blue dot. */
  unread?: boolean;
  /** Project NAME this conversation belongs to (home-folder name for
   *  ad-hoc chats) — drives the sidebar's "group by project" view. */
  project?: string | null;
  machine_id?: string | null;
}

/** A conversation the user is looking at never shows the unread dot: its
 *  own finished turn is already seen. The focused one (the route) is also
 *  marked read on the server, which keeps that socket's focus on it; a
 *  split's other pane is cleared here only, so focus stays put. */
function unreadOnScreen(sessionId: string): boolean {
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return false;
  if (!visibleSessionIds(useCenterTabs.getState()).includes(sessionId)) return false;
  if (sessionId === runtimeState.currentSessionId
      && typeof window !== "undefined" && window.location.pathname === "/s/" + sessionId) {
    const sock = getSocket();
    if (sock && sock.readyState === WebSocket.OPEN) {
      sock.send(JSON.stringify({ action: "mark_session_read", session_id: sessionId }));
    }
  }
  return true;
}

/** Opening a conversation clears its dot at once, before the server's
 *  session_updated echo of mark_session_read. */
export function markSessionReadLocally(sessionId: string): void {
  const conv = runtimeState.conversations[sessionId];
  if (conv) conv.unread = false;
  const summary = useSessionStore.getState().conversations[sessionId];
  if (summary?.unread) useSessionStore.getState().upsertConversation({ ...summary, unread: false });
}

/** The window was hidden or shown. A hidden one keeps its focus but stops
 *  counting as on screen. Coming back to a window whose open chat finished
 *  meanwhile puts the chat on screen again, so its dot clears like on opening
 *  it. The flag goes first: the server ignores a read from a hidden window. */
export function windowVisibilityChanged(): void {
  const sock = getSocket();
  const open = sock && sock.readyState === WebSocket.OPEN;
  const hidden = document.visibilityState === "hidden";
  if (open) sock.send(JSON.stringify({ action: "set_window_hidden", hidden }));
  const sessionId = runtimeState.currentSessionId;
  if (hidden || !sessionId) return;
  if (!useSessionStore.getState().conversations[sessionId]?.unread) return;
  markSessionReadLocally(sessionId);
  if (open) sock.send(JSON.stringify({ action: "mark_session_read", session_id: sessionId }));
}

export interface SessionsListMeta {
  append?: boolean;
  has_more?: boolean;
  next_cursor?: number | null;
  archived_count?: number;
  total_active?: number;
  include_archived?: boolean;
  project_id?: string | null;
  from_cache?: boolean;
}

function mergeSessionRow(convs: Record<string, ReturnType<typeof runtimeState.conversations[string] extends infer T ? () => T : never>>, c: SessionRow): void {
  const existing = convs[c.id];
  if (!existing) {
    convs[c.id] = {
      id: c.id,
      title: c.title,
      messages: [],
      created_at: c.created_at,
      updated_at: c.updated_at,
      channel: c.channel || null,
      machine_id: c.machine_id || null,
      harness: c.harness || null,
      model: c.model || null,
      account_id: c.account_id || null,
      peer: c.peer || null,
      peer_display: c.peer_display || null,
      source: c.source || null,
      origin: c.origin || null,
      agent_id: c.agent_id || null,
      preview: c.preview || null,
      pinned: !!c.pinned,
      archived: !!c.archived,
      group: c.group || "",
      status: c.status || undefined,
      unread: !!c.unread && !unreadOnScreen(c.id),
      sort_at: c.sort_at || 0,
      sort_since: c.sort_since || 0,
      project: c.project || "",
    };
    return;
  }
  if (c.created_at && (!existing.created_at || existing.created_at === 0)) {
    existing.created_at = c.created_at;
  }
  if ("channel" in c) existing.channel = c.channel || null;
  if ("account_id" in c) existing.account_id = c.account_id || null;
  // The agent it runs in changes with its Harness chip: always current.
  existing.harness = c.harness || null;
  existing.model = c.model || null;
  if (c.peer !== undefined) existing.peer = c.peer || null;
  if (c.peer_display !== undefined) existing.peer_display = c.peer_display || null;
  if (c.source !== undefined) existing.source = c.source || null;
  if (c.origin !== undefined) existing.origin = c.origin || null;
  if (c.preview !== undefined) existing.preview = c.preview || null;
  // Conversation-management flags are authoritative from the
  // server on every list — always overwrite (unlike title/preview
  // which we only backfill) so a pin/archive/group change made in
  // another tab propagates here on the next list.
  if (c.pinned !== undefined) existing.pinned = !!c.pinned;
  if (c.archived !== undefined) existing.archived = !!c.archived;
  if (c.group !== undefined) existing.group = c.group || "";
  if (c.status !== undefined) {
    existing.status = c.status || undefined;
  } else if (useSessionStore.getState().runningTasks[c.id]) {
    // Preserve live status across cold-cache / partial hydration when a turn runs.
    existing.status = existing.status || undefined;
  }
  if (c.unread !== undefined) existing.unread = !!c.unread && !unreadOnScreen(c.id);
  if (c.sort_at !== undefined) existing.sort_at = c.sort_at || 0;
  if (c.sort_since !== undefined) existing.sort_since = c.sort_since || 0;
  if (c.project !== undefined) existing.project = c.project || "";
  if (c.machine_id !== undefined) existing.machine_id = c.machine_id || null;
  if (c.agent_id) existing.agent_id = c.agent_id;
  if (c.created_at != null && existing.created_at == null) {
    existing.created_at = c.created_at;
  }
  if (c.updated_at != null) existing.updated_at = c.updated_at;
  if (c.title && !existing.title) existing.title = c.title;
}

/** Request the next page of sessions (Telegram-style cursor pagination) or load archived rows on demand. */
export function requestMoreSessions(opts?: {
  includeArchived?: boolean;
  projectId?: string;
  limit?: number;
}): boolean {
  const sock = getSocket();
  if (!sock || sock.readyState !== WebSocket.OPEN) return false;
  const store = useSessionStore.getState();
  if (opts?.includeArchived) {
    store.setSessionsListMeta({ loadingMoreSessions: true });
    sock.send(JSON.stringify({
      action: "list_sessions",
      history_version: 3,
      include_archived: true,
    }));
    return true;
  }
  if (opts?.projectId) {
    const projectPage = store.loadedProjects[opts.projectId];
    const beforeTs = projectPage ? projectPage.nextCursor : store.nextSessionsCursor;
    const excludeIds = beforeTs == null
      ? []
      : Object.values(store.conversations)
          .filter((c) => (c.updated_at || c.created_at || 0) <= beforeTs)
          .map((c) => c.id);
    store.setSessionsListMeta({ loadingMoreSessions: true });
    sock.send(JSON.stringify({
      action: "list_sessions",
      history_version: 3,
      include_archived: store.archivedLoaded,
      project_id: opts.projectId,
      limit: opts.limit ?? 50,
      ...(beforeTs != null ? { before_ts: beforeTs, exclude_ids: excludeIds } : {}),
    }));
    return true;
  }
  if (!store.hasMoreSessions || store.nextSessionsCursor == null || store.loadingMoreSessions) {
    return false;
  }
  const beforeTs = store.nextSessionsCursor;
  const excludeIds = Object.values(store.conversations)
    .filter((c) => !c.archived && (c.updated_at || c.created_at || 0) <= beforeTs)
    .map((c) => c.id);
  store.setSessionsListMeta({ loadingMoreSessions: true });
  sock.send(JSON.stringify({
    action: "list_sessions",
    history_version: 3,
    include_archived: store.archivedLoaded,
    limit: opts?.limit ?? 100,
    before_ts: beforeTs,
    exclude_ids: excludeIds,
  }));
  return true;
}

function keepListForNextStart(): void {
  cacheSessionList(() => recentConversations(useSessionStore.getState().conversations));
}

/** 上一条 sessions_list 消息里的会话 id 集合（首条到达前为 null）。 */
let prevServerListedIds: Set<string> | null = null;

export function handleSessionsList(data: SessionRow[], meta?: SessionsListMeta): void {
  const rows = Array.isArray(data) ? data : [];
  const convs = runtimeState.conversations;
  const store = useSessionStore.getState();

  if (meta?.append) {
    for (const c of rows) {
      if (c && c.id) mergeSessionRow(convs as never, c);
    }
    const listMeta = {
      loadingMoreSessions: false,
      ...(typeof meta.archived_count === "number" ? { archivedCount: meta.archived_count } : {}),
      ...(typeof meta.total_active === "number" ? { totalActive: meta.total_active } : {}),
      ...(meta.project_id
        ? {
            projectPage: {
              projectId: meta.project_id,
              hasMore: !!meta.has_more,
              nextCursor: meta.next_cursor ?? null,
            },
          }
        : {
            hasMoreSessions: !!meta.has_more,
            nextSessionsCursor: meta.next_cursor ?? null,
          }),
    };
    mirrorMergeConvs(
      rows.map((c) => convs[c.id]).filter(Boolean) as Record<string, unknown>[],
      listMeta,
    );
    keepListForNextStart();
    return;
  }

  const serverIds = new Set(rows.map((c) => c.id));
  const partialFirstPage = meta?.include_archived === false;
  const hasMore = !!meta?.has_more;
  const cursor = meta?.next_cursor ?? null;

  Object.keys(convs).forEach((id) => {
    if (serverIds.has(id)) return;
    if (partialFirstPage) {
      // Keep hydrated archived rows and older active pages when receiving page 1.
      if (convs[id].archived) return;
      if (id === runtimeState.currentSessionId) return;
      const ts = (convs[id].updated_at || convs[id].created_at || 0) as number;
      if (hasMore && cursor != null && ts <= cursor) return;
    }
    delete convs[id];
  });

  for (const c of rows) {
    if (c && c.id) mergeSessionRow(convs as never, c);
  }

  if (!meta?.from_cache) {
    const archivedLoaded = meta?.include_archived !== undefined ? !!meta.include_archived : true;
    const archivedCount = typeof meta?.archived_count === "number"
      ? meta.archived_count
      : rows.filter((c) => !!c.archived).length;
    const totalActive = typeof meta?.total_active === "number"
      ? meta.total_active
      : Object.values(convs).filter((c) => !c.archived).length;
    mirrorSetConvs(Object.values(convs), {
      archivedCount,
      totalActive,
      archivedLoaded,
      hasMoreSessions: hasMore,
      nextSessionsCursor: cursor,
      loadingMoreSessions: false,
    });
    const sid = runtimeState.currentSessionId;
    markListArrived(sid ?? null);
    keepListForNextStart();
    for (const c of rows) if (c?.id) readListedDraft(c.id);

    if (sid && !convs[sid] && !hasMore && prevServerListedIds?.has(sid)) {
      newSession();
    }
    prevServerListedIds = serverIds;
  } else {
    mirrorSetConvs(Object.values(convs));
  }
}

function reconcileSessionStatusWithRunningTask(
  sessionId: string,
  status: SessionRow["status"] | undefined,
): void {
  if (!sessionId || !status) return;
  const store = useSessionStore.getState();
  const hasTask = Boolean(store.runningTasks[sessionId]);
  if (status === "running" && !hasTask) {
    queueMicrotask(() => {
      if (useSessionStore.getState().runningTasks[sessionId]) return;
      const sock = getSocket();
      if (sock && sock.readyState === WebSocket.OPEN) {
        sock.send(JSON.stringify({ action: "get_run_state", session_id: sessionId }));
      }
    });
    return;
  }
  if ((status === "done" || status === "failed" || status === "idle") && hasTask) {
    queueMicrotask(() => {
      const current = useSessionStore.getState().runningTasks[sessionId];
      if (!current || hasPendingFirstAck(sessionId) || hasPendingUserText(sessionId)) return;
      const sock = getSocket();
      if (sock && sock.readyState === WebSocket.OPEN) {
        sock.send(JSON.stringify({ action: "get_run_state", session_id: sessionId }));
      }
    });
  }
}
/** Patch (or insert when full summary is provided) a single conversation
 *  from a ``session_updated`` frame so activity bumps and edits reflect
 *  immediately without a full re-list. */
export function handleSessionUpdated(
  data: (Partial<SessionRow> & {
    id?: string;
    external_archive_sync?: { desired?: boolean; status?: string; reason?: string } | null;
  }) | null,
): void {
  if (!data || !data.id) return;
  const syncState = data.external_archive_sync;
  if (syncState?.status === "deferred") {
    const msg = syncState.desired === false
      ? translateText(
          "Unarchived locally; will sync once the external app is idle or running.",
          "已在本地取消归档，外部应用空闲或启动后将自动同步。",
        )
      : translateText(
          "Archived locally; will sync once the external app is idle or running.",
          "已在本地归档，外部应用空闲或启动后将自动同步。",
        );
    showToast(msg, { tone: "info", sessionId: data.id, key: `archive-sync:${data.id}` });
  } else if (syncState?.status === "failed") {
    showToast(
      translateText(
        "Updated locally, but syncing archive state to the external app failed.",
        "已在本地更新，但同步外部应用归档状态失败。",
      ),
      { tone: "warn", sessionId: data.id, key: `archive-sync:${data.id}` },
    );
  }
  const existing = runtimeState.conversations[data.id];
  if (!existing) {
    // Allow full summary upserts (new session created, remote session bumped,
    // or deep-link hydration) to insert into the list without a full broadcast.
    if (typeof data.title !== "string" && data.created_at == null && data.updated_at == null) {
      return;
    }
    const created: Record<string, unknown> = {
      id: data.id,
      title: data.title || data.id,
      messages: [],
      created_at: data.created_at ?? data.updated_at ?? 0,
      updated_at: data.updated_at ?? data.created_at ?? 0,
      channel: data.channel || null,
      machine_id: data.machine_id || null,
      harness: data.harness || null,
      model: data.model || null,
      account_id: data.account_id || null,
      peer: data.peer || null,
      peer_display: data.peer_display || null,
      source: data.source || null,
      origin: data.origin || null,
      agent_id: data.agent_id || null,
      preview: data.preview || null,
      pinned: !!data.pinned,
      archived: !!data.archived,
      group: data.group || "",
      status: data.status || undefined,
      unread: !!data.unread && !unreadOnScreen(data.id),
      sort_at: data.sort_at || 0,
      sort_since: data.sort_since || 0,
      project: data.project || "",
    };
    runtimeState.conversations[data.id] = created as never;
    mirrorUpsertConv(created);
    keepListForNextStart();
    if ("status" in data) reconcileSessionStatusWithRunningTask(data.id, data.status);
    readListedDraft(data.id);
    return;
  }

  const wasArchived = !!existing.archived;
  if (typeof data.title === "string") existing.title = data.title;
  if (data.pinned !== undefined) existing.pinned = !!data.pinned;
  if (data.archived !== undefined) existing.archived = !!data.archived;
  if (data.group !== undefined) existing.group = data.group || "";
  if (data.status !== undefined) existing.status = data.status || undefined;
  if (data.unread !== undefined) existing.unread = !!data.unread && !unreadOnScreen(data.id);
  if (data.sort_at !== undefined) existing.sort_at = data.sort_at || 0;
  if (data.sort_since !== undefined) existing.sort_since = data.sort_since || 0;
  if (typeof data.agent_id === "string") existing.agent_id = data.agent_id;
  if (data.created_at != null && (!existing.created_at || existing.created_at === 0)) {
    existing.created_at = data.created_at;
  }
  if (data.updated_at != null) existing.updated_at = data.updated_at;
  if (data.project !== undefined) existing.project = data.project || "";
  if (data.machine_id !== undefined) existing.machine_id = data.machine_id || null;
  if (data.harness !== undefined) existing.harness = data.harness || null;
  if (data.model !== undefined) existing.model = data.model || null;
  if (data.channel !== undefined) existing.channel = data.channel || null;
  if (data.account_id !== undefined) existing.account_id = data.account_id || null;
  if (data.peer !== undefined) existing.peer = data.peer || null;
  if (data.peer_display !== undefined) existing.peer_display = data.peer_display || null;
  if (data.source !== undefined) existing.source = data.source || null;
  if (data.origin !== undefined) existing.origin = data.origin || null;
  if (data.preview !== undefined) existing.preview = data.preview || null;

  if ("archived" in data && !!data.archived !== wasArchived) {
    const store = useSessionStore.getState();
    const delta = data.archived ? 1 : -1;
    store.setSessionsListMeta({ archivedCount: Math.max(0, store.archivedCount + delta) });
  }
  mirrorUpsertConv(existing as Record<string, unknown>);
  keepListForNextStart();
  if ("status" in data) reconcileSessionStatusWithRunningTask(data.id, data.status);
  readListedDraft(data.id);
}

export function handleSessionsBatchUpdated(
  data: { ids?: string[]; patch?: Partial<SessionRow> } | null,
): void {
  if (!data || !Array.isArray(data.ids) || !data.ids.length || !data.patch) return;
  const ids = data.ids.map(String).filter(Boolean);
  const patch = data.patch;
  const store = useSessionStore.getState();
  let archivedDelta = 0;

  for (const id of ids) {
    const conv = runtimeState.conversations[id];
    if (!conv) continue;
    const wasArchived = !!conv.archived;
    if ("archived" in patch) {
      conv.archived = !!patch.archived;
      if (conv.archived !== wasArchived) archivedDelta += conv.archived ? 1 : -1;
    }
    if ("pinned" in patch) conv.pinned = !!patch.pinned;
    if ("unread" in patch) conv.unread = !!patch.unread;
    if ("group" in patch) conv.group = patch.group || "";
  }
  const storePatch: Record<string, unknown> = {};
  if ("archived" in patch) storePatch.archived = !!patch.archived;
  if ("pinned" in patch) storePatch.pinned = !!patch.pinned;
  if ("unread" in patch) storePatch.unread = !!patch.unread;
  if ("group" in patch) storePatch.group = patch.group || "";
  store.batchPatchConversations(ids, storePatch);
  if (archivedDelta !== 0) {
    store.setSessionsListMeta({ archivedCount: Math.max(0, store.archivedCount + archivedDelta) });
  }
  keepListForNextStart();
}

export function handleSessionsBatchDeleted(
  data: { session_ids?: string[] } | null,
): void {
  if (!data || !Array.isArray(data.session_ids) || !data.session_ids.length) return;
  const ids = data.session_ids.map(String).filter(Boolean);
  const store = useSessionStore.getState();
  let archivedDelta = 0;
  for (const id of ids) {
    if (runtimeState.conversations[id]?.archived) archivedDelta -= 1;
    delete runtimeState.conversations[id];
  }
  // First: clearing their run state would send what is queued.
  forgetQueuedSends(ids);
  store.batchRemoveConversations(ids);
  if (archivedDelta !== 0) {
    store.setSessionsListMeta({ archivedCount: Math.max(0, store.archivedCount + archivedDelta) });
  }
  void import("@/lib/tabs/navigation/open-session").then(({ forgetSessionAndRefocus }) => {
    for (const id of ids) forgetSessionAndRefocus(id, { alreadyRemoved: true });
  });
  keepListForNextStart();
}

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
  const activeKey = store.activeChatKey ?? store.currentSessionId ?? runtimeState.currentSessionId;
  if (sid === runtimeState.currentSessionId || sid === activeKey) {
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

/** Toast that a bound chat's reply did not reach its channel conversation
 *  (a `channel_delivery_failed` frame); the turn itself is unaffected. */
function showChannelDeliveryFailure(data: ChatResponseData): void {
  const label = data.channel === "wechat"
    ? translateText("WeChat", "微信")
    : String(data.channel_label || data.channel || "") || translateText("the channel", "渠道");
  const kind = String(data.error_kind || "unknown");
  showToast(
    translateText(
      `The reply was not delivered to ${label} (${kind}).`,
      `回复没有发到${label}（${kind}）。`,
    ),
    {
      tone: "error",
      duration: 8000,
      ...(typeof data.session_id === "string" ? { sessionId: data.session_id } : {}),
    },
  );
}

/** Toast an error frame that names no turn. Returns true when it rejected
 *  this client's pending send for the session, which it then settles. */
function settleUnscopedChatError(data: ChatResponseData): boolean {
  const content = String(data.content || data.code || "")
    || translateText("Request failed", "请求失败");
  showToast(content, { tone: "error" });
  const sid = typeof data.session_id === "string" ? data.session_id : "";
  if (!sid) return false;
  const rejectsSend = frameNamesPendingSend(sid, data) && (hasPendingFirstAck(sid)
    || (typeof data.code === "string" && !!data.code && hasPendingUserText(sid)));
  if (!rejectsSend) return false;
  const store = useSessionStore.getState();
  const pendingId = getPendingUserMessageId(sid);
  if (pendingId && selectRow(sid, pendingId)(store)) {
    store.applyLocalChange(sid, {
      kind: "local_patch", rowId: pendingId,
      fields: {
        status: "error", rawType: "error", ...(content ? { errorDetail: content } : {}),
        ...(typeof data.reason === "string" ? { errorReason: data.reason } : {}),
      },
    });
  }
  useCenterTabs.getState().markSessionSent(sid, false);
  rejectUnadmittedSend(sid, typeof data.code === "string" ? data.code : undefined);
  if (!hasPendingUserText(sid)) clearSendPlaceholder(sid);
  return true;
}

/* ===== handleChatResponse (bookkeeping) ========================== */

/** A turn compacting its own context mid-run: the run indicator names the
 *  step while it lasts. /compact itself is the branch's operation
 *  (`op_kind: "compact"`) and needs nothing here. */
function setRunPhase(sid: string, phase: string | undefined): void {
  const store = useSessionStore.getState();
  const task = store.runningTasks[sid];
  if (!task || task.op_kind === "compact" || task.phase === phase) return;
  const next = { ...task };
  if (phase) next.phase = phase;
  else delete next.phase;
  store.setRunningTaskFor(sid, next, "never");
}

export function handleChatResponse(data: ChatResponseData): void {
  const type = data.type;
  const sid = responseSessionId(data, runtimeState.currentSessionId);
  const targetsActive = responseTargetsActiveChat(
    data,
    runtimeState.currentSessionId,
  );

  if (type === "context_stats") {
    handleContextStats(data as ContextStatsData, sid);
    return;
  }
  // Compaction / snip frames can arrive mid-turn. They must not fall
  // through to the final-reply branch (that clears running + pending).
  if (type === "compaction_started") {
    // The run indicator shows it: /compact is the branch's operation, a
    // turn's own compaction is a phase of that turn.
    if (sid) setRunPhase(sid, "compact");
    return;
  }
  if (type === "compaction_finished") {
    // 压缩把保留尾部重挂到摘要节点下，活跃分支的节点集合整个换了一批。
    // Context tab 的明暗靠 /context-range 的 node_ids，不刷新就停在压缩前
    // 的旧集合上 → 整图全暗。
    if (targetsActive && sid) {
      refreshHistoryContextRange(sid, { changed: true });
      if (!data.no_op) void fetchBranches(sid, { force: true });
    }
    if (sid) {
      setRunPhase(sid, undefined);
      const info = data as {
        no_op?: unknown;
        user_initiated?: unknown;
        harness?: unknown;
        harness_label?: unknown;
        summary_id?: unknown;
        tokens_before?: unknown;
        tokens_after?: unknown;
      };
      const noOp = Boolean(info.no_op);
      // A turn's own compaction that had nothing to cut leaves the history
      // as it was, which is all the person needs to see: only a /compact
      // they asked for answers that it changed nothing.
      if (noOp) {
        if (!info.user_initiated) return;
        appendLocalNotice(sid, {
          id: "compaction_finished_" + Date.now().toString(36),
          role: "system",
          rowKind: "system_event",
          kind: "compaction",
          content: translateText(
            "Context unchanged; no smaller summary was applied.",
            "上下文保持不变，本次没有应用更小的摘要",
          ),
          status: "done",
        });
      } else if (info.harness && !info.summary_id) {
        if (info.user_initiated) {
          const label = typeof info.harness_label === "string" && info.harness_label
            ? info.harness_label
            : String(info.harness);
          const before = Number(info.tokens_before ?? 0);
          const after = Number(info.tokens_after ?? 0);
          const fmtTok = (n: number) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(Math.round(n)));
          const content = before > 0 && after > 0 && after < before
            ? translateText(
                `Compacted conversation context in ${label} (${fmtTok(before)} → ${fmtTok(after)} tokens).`,
                `已在 ${label} 中压缩对话上下文（${fmtTok(before)} → ${fmtTok(after)} tokens）。`,
              )
            : translateText(
                `Compacted conversation context in ${label}.`,
                `已在 ${label} 中压缩对话上下文。`,
              );
          appendLocalNotice(sid, {
            id: "compaction_finished_" + Date.now().toString(36),
            role: "system",
            rowKind: "system_event",
            kind: "compaction",
            content,
            status: "done",
          });
        }
      } else {
        // The read brings the summary card that takes this notice's place.
        const sock = getSocket();
        if (sock && sock.readyState === WebSocket.OPEN) {
          requestSessionLoad({ action: "load_session", session_id: sid }, true);
        }
      }
    }
    return;
  }
  if (type === "compaction_failed") {
    if (sid) {
      setRunPhase(sid, undefined);
      const info = data as { error?: unknown; user_initiated?: unknown; cancelled?: unknown };
      // A turn's own compaction that did not go through leaves the history
      // as it was and is tried again on a later request, so it says nothing.
      // Only a /compact the person ran reports how it ended.
      if (!info.user_initiated) return;
      const err = String(info.error ?? "");
      appendLocalNotice(sid, {
        id: "compaction_failed_" + Date.now().toString(36),
        role: "system",
        rowKind: "system_event",
        kind: "compaction",
        content: info.cancelled
          ? translateText("Compaction stopped; context unchanged.", "已停止压缩，上下文保持不变")
          : err
            ? translateText("Context compaction failed: ", "上下文压缩失败：") + err
            : translateText("Context compaction failed", "上下文压缩失败"),
        status: info.cancelled ? "done" : "error",
      });
    }
    return;
  }
  if (type === "snip") {
    return;
  }
  if (type === "status") {
    handleStatusResponse(data as StatusResponseData, sid, targetsActive);
    return;
  }
  if (type === "local_command") {
    // Backend-executed builtin (/goal status / clear …) — show its reply
    // as a transient system row in the transcript. Not persisted
    // server-side (same as a REPL console print), so it drops on reload.
    // The frame does not end a running turn: /goal status mid-run leaves
    // that run going. Only the command's own send settles here: it was
    // no message, so a bubble drawn for it (a command typed before the
    // registry loaded) goes, and only the reply line stays.
    const content = String((data as { content?: unknown }).content ?? "");
    const store = useSessionStore.getState();
    if (sid) {
      const pendingId = getPendingUserMessageId(sid);
      if (pendingId && selectRow(sid, pendingId)(store)?.status === "pending") {
        store.applyLocalChange(sid, { kind: "local_remove", rowId: pendingId });
      }
      clearPendingUserText(sid);
      clearPendingFirstAck(sid);
      useCenterTabs.getState().markSessionSent(sid, false);
      clearSendPlaceholder(sid);
    }
    if (sid && content) {
      appendLocalNotice(sid, {
        id: "local_cmd_" + Date.now().toString(36),
        role: "system",
        rowKind: "system_text",
        content,
        status: (data as { error?: unknown }).error ? "error" : "done",
      });
    }
    return;
  }
  if (type === "follow_up_question") {
    if (targetsActive) handleFollowUpQuestion(data as { question?: string });
    return;
  }
  if (type === "stream_event" || type === "tree_update" || type === "user_message") {
    return;
  }

  // Nested execution streams and future protocol extensions are not final
  // replies. Only the terminal envelope types may change parent bookkeeping.
  if (type !== "result" && type !== "error" && type !== "retry_result") return;

  // Final response (result / error / retry_result) -- task done.
  // Clear per-session running state from the response's session_id
  // (NOT runtimeState.currentSessionId — the user may have switched away
  // while the background turn was finishing). The clear helper itself
  // flips the legacy button if the cleared session is the active one.
  //
  // 例外：聊天回合中途完成的内联 Agent method / spawn 结果也走
  // display:"runtime" 的 result/error 帧（Server 即时转发），
  // 它结束的是子卡片、不是回合本身——误清 occupancy 会让停止键在流式
  // 输出中途消失（正在推理却像已停止）。frame 的 msg_id 是子块自己的
  // id，与 runningTask 的回合 msg_id 对不上时，跳过清理。
  const runningTask = sid
    ? useSessionStore.getState().runningTasks[sid]
    : undefined;
  const nestedRuntimeResult =
    data.display === "runtime"
    && !!runningTask?.msg_id
    && !!data.msg_id
    && data.msg_id !== runningTask.msg_id;
  if (!nestedRuntimeResult && data.turn_continues !== true) {
    handleRunningTaskClear(sid ?? undefined, {
      execution_id: typeof data.execution_id === "string" ? data.execution_id : undefined,
      msg_id: typeof data.msg_id === "string" ? data.msg_id : undefined,
    });
  }
  if (targetsActive) {
    void loadAgentSettings();
    if (sid) {
      fetchBranches(sid, { force: true }).then(() => refreshBranchTokens());
    }
  }

  const isRuntimeResult =
    data.display === "runtime" ||
    (!!data.function && data.function !== "chat");

  // Store the assistant reply — in the SESSION STORE, the transcript's
  // single source. The legacy ``conv.messages`` mirror takes no
  // incremental writes any more: it is a one-shot load_session
  // snapshot, nothing else (the dual-bookkeeping era ended with the
  // retry-race bug it caused).
  if (sid && runtimeState.conversations[sid]) {
    const conv = runtimeState.conversations[sid] as { title?: string };

    // Conversation title — sidebar metadata, not transcript state.
    if (!conv.title || conv.title === "New conversation") {
      const st = useSessionStore.getState();
      const firstId = (st.messageOrder[sid] ?? [])[0];
      const seed = firstId
        ? String(selectRow(sid, firstId)(st)?.content || "")
        : String(data.content || "");
      if (seed) {
        conv.title = seed.slice(0, 50);
        if (targetsActive) refreshStatusSource();
      }
    }
  }
}

/* ===== context_stats ============================================= */

interface ContextStatsData {
  chat?: { input_tokens?: number; output_tokens?: number; cache_read?: number; cache_write?: number; context_tokens?: number };
  input_tokens?: number;
  output_tokens?: number;
  cache_read?: number;
  cache_write_tokens?: number;
  context_window?: number | null;
  /** Server-computed occupancy — the single number the ring AND the
   *  /context panel both render. `basis` says where it came from:
   *  "measured" (a request just reported its real prompt size) or
   *  "estimated" (the graph moved since, so it was recomputed). */
  window?: number | null;
  total_used?: number;
  basis?: string;
  estimated?: number;
  calibration?: number;
  current_tokens?: number;
  naive_sum?: number;
  cache_hit_rate?: number;
  cache_read_total?: number;
  last_assistant_usage?: number;
  last_assistant_input?: number;
  last_assistant_cache_read?: number;
  last_turn_hit_rate?: number;
  input_total?: number;
  model?: string | null;
  source_mix?: unknown;
  breakdown?: import("@/lib/chat/context-breakdown-cache").ContextBreakdown & {
    head_id?: string | null;
  };
}

function handleContextStats(data: ContextStatsData, sid: string | null): void {
  let chat = data.chat || {};
  if (!data.chat && (data.input_tokens || data.output_tokens)) {
    chat = {
      input_tokens: data.input_tokens || 0,
      output_tokens: data.output_tokens || 0,
      cache_read: data.cache_read || 0,
    };
  }
  const cacheWrite = chat.cache_write || data.cache_write_tokens || 0;

  if (sid) {
    // A graph-change refresh (compaction / model switch / branch move)
    // carries occupancy only — no `chat` block, since no request ran.
    // Keep the previous per-call numbers in that case instead of zeroing
    // them, and always take total_used/basis from the server.
    const prev = useSessionStore.getState().tokens[sid];
    const hasCall = !!data.chat || !!data.input_tokens || !!data.output_tokens;
    useSessionStore.getState().setContextStats(
      sid,
      {
        input: hasCall ? chat.input_tokens || 0 : prev?.input,
        output: hasCall ? chat.output_tokens || 0 : prev?.output,
        cache_read: hasCall ? chat.cache_read || 0 : prev?.cache_read,
        cache_create: hasCall ? cacheWrite : prev?.cache_create,
        context: hasCall ? chat.context_tokens || 0 : prev?.context,
        total_used: data.total_used,
        basis: data.basis || null,
        model: data.model || prev?.model || null,
        provider:
          (data as unknown as { provider?: string }).provider ||
          prev?.provider ||
          null,
      },
      // A record that names its window field but leaves it empty says the
      // window is unknown (0 clears it); an older record without one keeps it.
      data.window || data.context_window
        || ("window" in data || "context_window" in data ? 0 : null),
    );

    const headId =
      (data.breakdown && "head_id" in data.breakdown
        ? data.breakdown.head_id
        : undefined) ?? useSessionStore.getState().heads[sid] ?? null;
    if (data.breakdown) {
      writeContextBreakdownCache(sid, headId, data.breakdown);
    }
    // Occupancy just moved (turn done / graph change). Keep the panel
    // snapshot in lockstep: read again unless the whole of it came along,
    // since counting a long conversation again takes seconds.
    if (data.breakdown?.tools == null) warmContextBreakdown(sid, headId);
  }

  const targetsActive = sid !== null && sid === runtimeState.currentSessionId;
  if (targetsActive) {
    refreshHistoryContextRange(sid, { changed: true });
  }
}

/* ===== status response =========================================== */

interface StatusResponseData {
  context_tree?: { path?: string; name?: string };
}

function handleStatusResponse(
  data: StatusResponseData,
  sid: string | null,
  targetsActive: boolean,
): void {
  if (!targetsActive) return;
  if (data.context_tree) {
    const ct = data.context_tree;
    const rootKey = ct.path || ct.name;
    const trees = runtimeState.trees;
    const idx = trees.findIndex((t) => t.path === rootKey || t.name === ct.name);
    if (idx >= 0) trees[idx] = ct;
    else trees.push(ct);
    // A status tree is execution metadata, not a transcript snapshot.
    // It has neither stable message IDs nor ordered assistant blocks.

  }
}

/* ===== follow-up question ======================================== */

function handleFollowUpQuestion(data: { question?: string }): void {
  const pendingBlock = document.getElementById("runtime_pending");
  if (!pendingBlock) return;
  const contentArea =
    pendingBlock.querySelector(".runtime-block-content") ||
    pendingBlock.querySelector(".runtime-block-body");
  if (!contentArea) return;

  const existing = contentArea.querySelector(".follow-up-container");
  if (existing) existing.remove();

  const esc = escHtml;
  const fuHtml =
    '<div class="follow-up-container" style="margin:12px 0;padding:12px;border:1px solid var(--border);border-radius:var(--radius-md);background:var(--bg-secondary)">' +
    '<div style="color:var(--accent-yellow);font-weight:600;margin-bottom:8px">&#9888; Follow-up Question</div>' +
    '<div style="margin-bottom:10px;color:var(--text-primary)">' +
    esc(data.question) +
    "</div>" +
    '<div style="display:flex;gap:8px">' +
    '<input type="text" id="followUpInput" placeholder="Type your answer..." ' +
    'style="flex:1;padding:8px 12px;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--bg-primary);color:var(--text-primary);font-size:var(--fs-base)" ' +
    "onkeydown=\"if(event.key==='Enter')submitFollowUp()\">" +
    '<button onclick="submitFollowUp()" ' +
    'style="padding:8px 16px;border:none;border-radius:var(--radius-sm);background:var(--accent-blue);color:white;cursor:pointer;font-size:var(--fs-base)">Submit</button>' +
    "</div>" +
    "</div>";
  contentArea.insertAdjacentHTML("beforeend", fuHtml);
  const inp = document.getElementById("followUpInput") as HTMLInputElement | null;
  if (inp) inp.focus();
}

/* ===== follow-up submit ========================================== */

export function submitFollowUp(): void {
  const inp = document.getElementById("followUpInput") as HTMLInputElement | null;
  if (!inp) return;
  const answer = inp.value.trim();
  if (!answer) return;
  const container = inp.closest(".follow-up-container");
  if (container) container.remove();
  const sock = getSocket();
  if (sock && sock.readyState === 1) {
    sock.send(
      JSON.stringify({
        action: "follow_up_answer",
        session_id: runtimeState.currentSessionId,
        answer,
      }),
    );
  }
}

/* ===== assistant message (programs-panel toast) ================== */

export function addAssistantMessage(text: string): void {
  setWelcomeVisible(false);
  // The legacy bubble DOM is dropped (React owns the stream); this is
  // kept only so programs-panel.js's delete-function toast doesn't
  // throw. A real React toast can replace it later.
  void text;
}

/* ===== page init ================================================= */

export function initChatPage(): void {
  // Re-derive currentSessionId from the URL on every chat-page mount.
  const m = window.location.pathname.match(/^\/s\/([^/]+)/);
  runtimeState.currentSessionId = m ? m[1] : null;

  if (!window.location.pathname.match(/^\/s\//)) {
    setWelcomeVisible(true);
  }
}

/* ===== inline-handler bridge ===================================== */

// The follow-up prompt is injected as an HTML string carrying
// `onclick="submitFollowUp()"`, so that one name has to resolve off
// `window` at click time. Everything else is a direct import. The
// server prerender imports this module too (the sidebar marks rows
// read through it), where there is no window to attach to.
if (typeof window !== "undefined") Object.assign(window, { submitFollowUp });
