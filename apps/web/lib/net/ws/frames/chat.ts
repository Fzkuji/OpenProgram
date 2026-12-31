import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { expireBranchList } from "@/lib/chat/branch-lists";
import {
  clearToolPreparingForRow,
  clearToolPreparingForSession,
  noteToolPreparing,
  reconcileToolPreparing,
  type ToolPreparingEvent,
} from "@/lib/chat/tool-preparing";
import { settleAgentInvocation } from "@/lib/agents/settle-agent-invocation";
import { followShownChannel } from "@/lib/channels/channel-health";
import { deliveryFailureReason } from "@/lib/channels/delivery-failure";
import { canProjectForegroundTask } from "@/lib/chat/decisions/running-task-clear";
import { handleAppActivity } from "@/lib/chat/run/app-activity";
import { bindPendingStop, finishStoppedSend } from "@/lib/chat/run/pending-stop";
import { setRunActive, setRunning } from "@/lib/chat/run/run-slot";
import { offSelectedBranch } from "@/lib/chat/run/selected-branch";
import {
  admissionPending,
  currentTransmission,
  forgetConfirmedAdmission,
  observeAdmission,
} from "@/lib/chat/send/chat-admission";
import {
  acknowledgePendingUserText,
  clearPendingFirstAck,
  clearPendingUserText,
  getPendingUserMessageId,
  getPendingUserRequestId,
  getPendingUserText,
  hasPendingFirstAck,
  hasPendingUserText,
} from "@/lib/chat/send/pending-user-text";
import { admitSendBranch, settleDelivered } from "@/lib/chat/send/send-queue";
import { sendRefusalNotice } from "@/lib/chat/send/send-refusal-notice";
import { applyWaitingMessages } from "@/lib/chat/send/waiting-messages";
import { appendLocalNotice } from "@/lib/chat/transcript/apply-read";
import type { TurnWindow, WireTurn } from "@/lib/chat/transcript/model/history-window";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { applyChatWsMessage } from "@/lib/net/ws/chat-stream";
import { handleCompaction, handleContextStats } from "@/lib/net/ws/frames/context";
import { emitRunDagTurnEnd } from "@/lib/execution/run-dag-events";
import { clearSendPlaceholder, handleRunningTask, handleRunningTaskClear } from "@/lib/net/ws/frames/runs";
import { sendAnswer } from "@/lib/net/ws/send-answer";
import { getSocket } from "@/lib/net/ws/socket";
import {
  conflictsWithPendingAck,
  dropSendRow,
  frameNamesPendingSend,
  rejectUnadmittedSend,
  releaseSendSlot,
  unconfirmedSend,
} from "@/lib/net/ws/unacked-sends";
import { REPEAT_SEND, workerSupports } from "@/lib/net/ws/worker-capabilities";
import { draftChannelChoiceHost, dropDraftChannelChoice } from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { settleFunctionRetry } from "@/lib/runtime-bridge/actions/function-retry";
import { escHtml } from "@/lib/runtime-bridge/dom/esc-html";
import { loadAgentSettings } from "@/lib/runtime-bridge/providers";
import { responseSessionId, responseTargetsActiveChat } from "@/lib/runtime-bridge/session/chat-response-routing";
import { conversationSummary } from "@/lib/session-store/conversation-summary";
import { isPrivateChat } from "@/lib/chat/private-chats";
import { fetchBranches } from "@/lib/runtime-bridge/session/conversations";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { applyFirstRead } from "@/lib/runtime-bridge/session/transcript-updates";
import { selectRow, useSessionStore } from "@/lib/session-store";
import { chatAckIsActive, useCenterTabs } from "@/lib/tabs/center-tabs-store";
import type { ChatWaiting } from "@/lib/net/ws/wire.generated";
import type { FrameHandlers } from "./frame";

/** An answer of the dispatcher to the send that waits in its conversation.
 *  True when it settled that send. */
export function settleSendAnswer(frame: { type?: string; error?: unknown; data?: Record<string, unknown> }): boolean {
  const named = frame.data?.session_id ?? (frame as { session_id?: unknown }).session_id;
  const sid = typeof named === "string" ? named : "";
  const id = sid && getPendingUserRequestId(sid);
  if (!id) return false;
  const answer = sendAnswer(frame, { sessionId: sid, clientRequestId: id, requestId: undefined, ...currentTransmission(sid) });
  if (!answer) return false;
  if (answer.refused) rejectUnadmittedSend(sid, answer.code, sendRefusalNotice(answer.code, translateText));
  else unconfirmedSend(sid, id);
  return true;
}

/** The Worker has the message and no turn of it stands behind this answer: it
 *  waits on the Worker's list, or left it. Its row and bubble go. `branchId`
 *  is the branch it waits for. */
function takenByWorker(sid: string, requestId: string, branchId?: string): void {
  if (requestId === getPendingUserRequestId(sid)) {
    // Its first message made the draft a conversation.
    admitSendBranch(sid, requestId, branchId);
    if (!branchId || !offSelectedBranch(branchId, useSessionStore.getState().composerSettingsBySession[sid]?.active_branch_id)) {
      settleAgentInvocation(sid);
    }
    dropSendRow(sid);
    // A Stop that named it holds it on the Worker's list.
    finishStoppedSend(sid, requestId);
    clearPendingFirstAck(sid);
    acknowledgePendingUserText(sid);
    clearPendingUserText(sid);
    releaseSendSlot(sid, requestId);
  }
  settleDelivered(sid, requestId);
}

/** Take the Worker's list of a conversation. A message on it needs no copy
 *  here, whatever became of the answer to its send. */
export function takeWaitingMessages(sessionId: unknown, list: unknown): void {
  if (!applyWaitingMessages(sessionId, list)) return;
  const sid = sessionId as string;
  for (const { id } of (list as { messages: { id: string }[] }).messages) {
    if (id !== getPendingUserRequestId(sid)) settleDelivered(sid, id);
  }
}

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
   *  transcript immediately instead of waiting for the first update. */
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
  recoverTerminalTurn(sid, eid, msg);
  if (current) handleRunningTaskClear(sid, data);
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
      state.setRunningTaskFor(sid, null);
    }
    return;
  }
  if (sid && data.client_request_id) settleDelivered(sid, data.client_request_id);
  if (data.session_id && data.first_read) applyFirstRead(data.session_id, data.first_read);
  if (data.session_id && data.function_run) settleFunctionRetry(data.session_id, data.retry_request_id);
  if (data.session_id) {
    const sid = data.session_id;
    const tabs = useCenterTabs.getState();
    const isActive = chatAckIsActive(sid);
    tabs.markSessionReady(sid);
    dropDraftChannelChoice(draftChannelChoiceHost, sid, isActive);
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
      noteOpened(sid);
      useSessionStore.getState().setCurrentConv(sid);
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
    if (!useSessionStore.getState().conversations[sid]) {
      // The row shows as the run starts: without a preview a "New
      // conversation" is held for an empty placeholder until the server
      // lists it, at the turn's end.
      const pending = getPendingUserText(sid) || "";
      useSessionStore.getState().upsertConversation(conversationSummary({
        id: sid,
        title: "New conversation", // one language: the Worker's own placeholder, shown as "New chat" (tab-label.ts)
        preview: pending.trim().replace(/\s+/g, " ").slice(0, 80) || null,
        created_at: Date.now() / 1000,
        private: isPrivateChat(sid),
        project_id: pendingProjectId,
      }));
    }
    // Keep the ACK boundary here as well as in the message reducer so a
    // direct handler call cannot clear a composer before backend acceptance.
    // An ack naming another request leaves this client's pending send alone.
    if (frameNamesPendingSend(sid, data)) {
      acknowledgePendingUserText(sid);
      clearPendingUserText(sid);
      clearPendingFirstAck(sid);
    }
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
      state.setRunningTaskFor(sid, null);
      if (isActive) setRunning(false);
    }
    if (data.receiptStatus && !finished && !identified && current) {
      void import("@/lib/chat/send/send-queue").then(m => m.recheckRunState(sid));
    }
    if (isActive) {
      void loadAgentSettings();
      followShownChannel();
    }
    if (!recovering) {
      // A fresh session has no branch list until its first accepted turn.
      expireBranchList(sid);
      void fetchBranches(sid);
    }
    if (isActive && canBind && !stoppedOptimistically) setRunActive(true);
  }
}

function acceptChatAck(data: Record<string, unknown>): void {
  if (!data.receiptStatus && !data.job_id && !data.retry_request_id && typeof data.session_id === "string") {
    if (conflictsWithPendingAck(data.session_id, data)) return;
    observeAdmission(data.session_id, data, "ack");
  }
  try {
    applyChatWsMessage({ type: "chat_ack", data });
  } catch (err) {
    console.error("[frames] reducer error:", err);
  }
  wsHandleChatAck(data);
}

/** A repeated send is answered by its admission record. The envelope's
 * own message id has no transcript row. Keep both reducers on the same
 * acknowledgement path and consume stale receipts before either runs. */
function receiveAdmission(data: Record<string, unknown> | undefined): boolean {
  if (data?.type !== "error" || data.job_id || data.retry_request_id) return false;
  const sid = typeof data.session_id === "string" ? data.session_id : "";
  const id = typeof data.client_request_id === "string" ? data.client_request_id : "";
  const code = data.code;
  if (sid && id && (code === "request_withdrawn"
    || (code === "request_admitted" && !(typeof data.status_version === "number" && data.status_version >= 1)))) {
    // It left the Worker's list: withdrawn, or read by a turn that was running.
    takenByWorker(sid, id);
    return true;
  }
  const receipt = code === "request_admitted" || code === "request_pending" || code === "request_conflict";
  if (!sid || !id) return receipt;
  const pending = frameNamesPendingSend(sid, data);
  if (!receipt) return !pending && hasPendingUserText(sid);
  if (!pending && code !== "request_admitted") return true;
  if (code === "request_pending") {
    // Only this socket's handshake can authorize an automatic repeat.
    // Otherwise the ACK deadline leaves the message for review.
    if (workerSupports(REPEAT_SEND) === true) admissionPending(sid, id, data.retry_after_ms);
  } else if (code === "request_conflict") {
    rejectUnadmittedSend(sid, code);
  } else if (typeof data.original_msg_id === "string" && data.original_msg_id
    && typeof data.execution_id === "string" && data.execution_id) {
    const ack = {
      session_id: sid, client_request_id: id, msg_id: data.original_msg_id,
      execution_id: data.execution_id,
      admitted_branch_id: typeof data.admitted_branch_id === "string" ? data.admitted_branch_id : undefined,
      status_version: typeof data.status_version === "number" ? data.status_version : undefined,
      receiptStatus: typeof data.status === "string" ? data.status : "unknown",
    };
    if (pending && conflictsWithPendingAck(sid, ack)) return true;
    if (!observeAdmission(sid, ack, "receipt")) return true;
    if (pending) acceptChatAck(ack);
    else {
      settleDelivered(sid, id);
      finishAcknowledgedReceipt(ack);
    }
  } else if (pending) {
    unconfirmedSend(sid, id);
  }
  return true;
}

interface ChatResponseData {
  type?: string;
  session_id?: string;
  row_id?: string;
  event?: { type?: string; tool_call_id?: string | null; restart?: boolean; [k: string]: unknown };
  [k: string]: unknown;
}

/** Route ephemeral `tool_preparing` frames (or `stream_event` wrappers) into
 *  the live preparing store and reconcile/clear on `tool_use` or retry restart. */
export function handleToolPreparingFrame(data: ChatResponseData, sidOverride?: string | null): boolean {
  const sid = sidOverride ?? responseSessionId(data, useSessionStore.getState().currentSessionId);
  if (!sid) return false;
  const rowId = typeof data.row_id === "string" ? data.row_id : undefined;
  if (data.type === "tool_preparing") {
    noteToolPreparing(sid, rowId, data as unknown as ToolPreparingEvent);
    return true;
  }
  if (data.type === "stream_event" && data.event && typeof data.event === "object") {
    const ev = data.event;
    if (ev.type === "tool_preparing") {
      noteToolPreparing(sid, rowId, ev as unknown as ToolPreparingEvent);
      return true;
    }
    if (ev.type === "tool_use" && typeof ev.tool_call_id === "string" && ev.tool_call_id) {
      reconcileToolPreparing(sid, rowId, [ev.tool_call_id]);
      return true;
    }
    if ((ev.type === "retry" && ev.restart === true) || ev.type === "structured_output_retry") {
      if (rowId) clearToolPreparingForRow(sid, rowId);
      else clearToolPreparingForSession(sid);
      return true;
    }
  }
  return false;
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
    settleFunctionRetry(data.session_id || "", data.retry_request_id, String(data.content || translateText("Retry failed", "重试失败")));
    return;
  }
  // `run_active` is a REJECTION of a turn that never started, not the end
  // of one. The chat-stream reducer keeps the message; this side must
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
    const sid = responseSessionId(data, useSessionStore.getState().currentSessionId);
    if (sid) {
      const rowId = typeof data.row_id === "string" ? data.row_id : undefined;
      if (rowId) clearToolPreparingForRow(sid, rowId);
      else clearToolPreparingForSession(sid);
    }
    const honored = handleRunningTaskClear(sid ?? undefined, {
      execution_id: typeof data.execution_id === "string" ? data.execution_id : undefined,
      msg_id: typeof data.msg_id === "string" ? data.msg_id : undefined,
    });
    if (!honored) return;
    if (!responseTargetsActiveChat(data, useSessionStore.getState().currentSessionId)) return;
    try {
      const rp = document.getElementById("runtime_pending");
      if (rp && rp.parentNode) rp.parentNode.removeChild(rp);
    } catch {
      /* ignore */
    }
    setRunActive(false);
    setRunning(false);
    return;
  }
  handleChatResponse(data);
  if (data && (data.type === "result" || data.type === "error")) {
    if (responseTargetsActiveChat(data, useSessionStore.getState().currentSessionId)) {
      // From the store, not from the frame: a nested result (an inline
      // Agent finishing, turn_continues) leaves the turn running, and Edit
      // and Retry stay disabled until it ends.
      const sid = useSessionStore.getState().currentSessionId;
      setRunActive(Boolean(sid && useSessionStore.getState().runningTasks[sid]));
    }
  }
}

/** Toast that a bound chat's reply did not reach its channel conversation
 *  (a `channel_delivery_failed` frame); the turn itself is unaffected. */
function showChannelDeliveryFailure(data: ChatResponseData): void {
  const label = data.channel === "wechat"
    ? translateText("WeChat", "微信")
    : String(data.channel_label || data.channel || "") || translateText("the channel", "渠道");
  const reason = deliveryFailureReason(String(data.error_kind || "unknown"), translateText);
  showToast(
    translateText(
      `The reply was not delivered to ${label} (${reason}).`,
      `回复没有发到${label}（${reason}）。`,
    ),
    {
      tone: "error",
      duration: 8000,
      ...(typeof data.session_id === "string" ? { sessionId: data.session_id } : {}),
    },
  );
}

/** An error frame that names no turn: a toast, unless it rejected this
 *  client's pending send, whose row then says it. True in that case. */
function settleUnscopedChatError(data: ChatResponseData): boolean {
  const content = String(data.content || data.code || "")
    || translateText("Request failed", "请求失败");
  const sid = typeof data.session_id === "string" ? data.session_id : "";
  const rejectsSend = Boolean(sid) && frameNamesPendingSend(sid, data) && (hasPendingFirstAck(sid)
    || (typeof data.code === "string" && !!data.code && hasPendingUserText(sid)));
  if (!rejectsSend) {
    showToast(content, { tone: "error" });
    return false;
  }
  useCenterTabs.getState().markSessionSent(sid, false);
  rejectUnadmittedSend(sid, typeof data.code === "string" ? data.code : undefined, content);
  if (!hasPendingUserText(sid)) clearSendPlaceholder(sid);
  return true;
}

export function handleChatResponse(data: ChatResponseData): void {
  const type = data.type;
  const sid = responseSessionId(data, useSessionStore.getState().currentSessionId);
  const targetsActive = responseTargetsActiveChat(
    data,
    useSessionStore.getState().currentSessionId,
  );

  if (type === "context_stats") {
    handleContextStats(data as Parameters<typeof handleContextStats>[0], sid);
    return;
  }
  // A compaction frame can arrive mid-turn: it does not end the turn.
  if (type?.startsWith("compaction_")) {
    handleCompaction(data, sid, targetsActive);
    return;
  }
  if (type === "snip") {
    return;
  }
  if (type === "local_command") {
    // Backend-executed builtin (/goal status / clear …) — show its reply
    // as a transient system row in the transcript. Not persisted
    // server-side (same as a REPL console print), so it drops on reload.
    // The frame does not end a running turn: /goal status mid-run leaves
    // that run going. Only the command's own send settles here, and only
    // when the frame names it: it was no message, so a bubble drawn for it
    // (a command typed before the registry loaded) goes, and only the reply
    // line stays.
    // A reply is in this page's language already; a notice to every client brings both.
    const said = data as { content?: unknown; content_zh?: unknown };
    const content = translateText(String(said.content ?? ""), String(said.content_zh || said.content || ""));
    const requestId = data.client_request_id;
    if (sid && typeof requestId === "string" && requestId && requestId === getPendingUserRequestId(sid)) {
      dropSendRow(sid);
      clearPendingFirstAck(sid);
      acknowledgePendingUserText(sid);
      clearPendingUserText(sid);
      useCenterTabs.getState().markSessionSent(sid, false);
      releaseSendSlot(sid, requestId);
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
  if (type === "tool_preparing") {
    handleToolPreparingFrame(data, sid);
    return;
  }
  if (type === "stream_event" || type === "user_message" || type === "status" || type === "audio_transcription_updated") {
    if (type === "stream_event") handleToolPreparingFrame(data, sid);
    return;
  }

  // Nested execution streams and future protocol extensions are not final
  // replies. Only the terminal envelope types may change parent bookkeeping.
  if (type !== "result" && type !== "error" && type !== "retry_result") return;

  if (sid && (type === "result" || type === "error")) {
    emitRunDagTurnEnd({
      sessionId: sid,
      msgId: typeof data.msg_id === "string" ? data.msg_id : undefined,
      type,
    });
  }

  // Final response (result / error / retry_result) -- task done.
  // Clear per-session running state from the response's session_id
  // (NOT useSessionStore.getState().currentSessionId — the user may have switched away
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
  if (sid && !nestedRuntimeResult) {
    const rowId = typeof data.row_id === "string" ? data.row_id : undefined;
    if (rowId) clearToolPreparingForRow(sid, rowId);
    else clearToolPreparingForSession(sid);
  }
  if (!nestedRuntimeResult && data.turn_continues !== true) {
    handleRunningTaskClear(sid ?? undefined, {
      execution_id: typeof data.execution_id === "string" ? data.execution_id : undefined,
      msg_id: typeof data.msg_id === "string" ? data.msg_id : undefined,
    });
  }
  if (targetsActive) {
    void loadAgentSettings();
    if (sid) void fetchBranches(sid, { force: true });
  }

  const isRuntimeResult =
    data.display === "runtime" ||
    (!!data.function && data.function !== "chat");

  // A conversation with no title yet is named by its first message.
  const conv = sid ? useSessionStore.getState().conversations[sid] : undefined;
  if (sid && conv && (!conv.title || conv.title === "New conversation")) {
    const st = useSessionStore.getState();
    const firstId = (st.messageOrder[sid] ?? [])[0];
    const seed = firstId
      ? String(selectRow(sid, firstId)(st)?.content || "")
      : String(data.content || "");
    if (seed) st.upsertConversation({ ...conv, title: seed.slice(0, 50) });
  }
}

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
        session_id: useSessionStore.getState().currentSessionId,
        answer,
      }),
    );
  }
}

export const chatFrames: FrameHandlers = {
  chat_ack: ({ data: d }) => {
    acceptChatAck(d ?? {});
  },
  chat_waiting: ({ data: d }) => {
    const { session_id: sid, client_request_id: id, message } = (d ?? {}) as Partial<ChatWaiting>;
    if (sid && id) takenByWorker(sid, id, message?.branch_id);
  },
  waiting_messages: ({ data: d }) => takeWaitingMessages(d?.session_id, d),
  chat_response: ({ data: d }) => {
    if (receiveAdmission(d)) return;
    const responseType = (d as { type?: unknown } | undefined)?.type;
    try {
      applyChatWsMessage({ type: "chat_response", data: d });
    } catch (err) {
      console.error("[frames] reducer error:", err);
    }
    // High-frequency token/nested-stream deltas are pure transcript/stream
    // frames batched onto rAF by text-frames.ts; skip redundant legacy
    // bookkeeping scans on every token.
    if (responseType !== "stream_event" && responseType !== "execution_stream" && responseType !== "tool_preparing" && responseType !== "audio_transcription_updated") {
      wsHandleChatResponse((d ?? {}) as never);
    }
  },
  tool_preparing: ({ data: d }) => {
    handleToolPreparingFrame({ ...(d ?? {}), type: "tool_preparing" } as ChatResponseData);
  },
  app_activity: ({ data: d }) => {
    handleAppActivity(d);
  },
};

// The follow-up prompt is injected as an HTML string carrying
// `onclick="submitFollowUp()"`, so that one name has to resolve off
// `window` at click time.
if (typeof window !== "undefined") Object.assign(window, { submitFollowUp });
