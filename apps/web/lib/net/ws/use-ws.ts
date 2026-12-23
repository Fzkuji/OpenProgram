"use client";
import { callMobile, mobileBridge } from "@/lib/mobile/bridge";
import { cachedSessionList, restoreCachedSessionList } from "@/lib/mobile/session-list-cache";
import { disposeWsRequests } from "@/lib/net/ws/ws-request";
import { dispatchChanged } from "@/lib/net/ws/changes";
import { missedSinceLoad, socketClosed, socketOpened } from "@/lib/net/ws/missed-since-load";
import { isLoopbackHost } from "@/lib/net/loopback-host";
import { sameSettingsBranch } from "@/lib/session-store/branch-settings";
import { requestSessionLoad, acceptSessionLoad, failSessionLoad, disposeSessionLoads } from "@/lib/runtime-bridge/session/session-load";

/**
 * Chat WebSocket lifecycle — React owner.
 *
 * React owns the WebSocket connection. All message types are dispatched
 * here — known types have explicit handlers, unknown types are surfaced
 * as `op:ws-message` window events for component-level listeners. The
 * live socket is published through `runtimeState` so `wsSend` helpers
 * and non-React modules can reach it.
 */
import { useEffect } from "react";
import { interfaceWindowId, receiveInterface } from "@/lib/framework/connection";
import { createExecutionRecovery, shouldReleaseAfterExecution } from "../execution/execution-recovery";
import { createSocketFrameReader, type WsFrame } from "./history-fragments";
import { noteFrontendBuild } from "./frontend-reload";
import { executionMessageIds, pendingExecutionReplayRequests } from "../execution/execution-message-recovery";
import { useFunctions } from "@/lib/abilities/functions-store";

import { permissionSnapshotPatch } from "@/lib/session-store/permission-state";
import { consumeCommandErrorFrame } from "@/lib/net/action-error";
import type {
  PermissionRulesDetail,
  JobStatusDetail,
} from "@/lib/net/ws/ws-events";
import { useSessionStore, type PendingDecision } from "@/lib/session-store";
import {
  disposeConversationListReads,
  loadSessionData,
  onBranchCheckedOut,
  onWorkspaceAlignmentResolved,
  onBranchesListMessage,
  onChannelAccountsMessage,
} from "@/lib/runtime-bridge/session/conversations";
import {
  handleRunningTask,
  handleRunningTaskClear,
  restoreForegroundExecutionTask,
  handleExecutionCommandUpdated,
  handleSessionsList,
  handleSessionUpdated,
  handleSessionsBatchUpdated,
  handleSessionsBatchDeleted,
  initChatPage,
  wsHandleChatAck,
  finishAcknowledgedReceipt,
  wsHandleChatResponse,
  wsHandleStatus,
} from "@/lib/runtime-bridge/session/chat-handlers";
import { mirrorUpsertConv } from "@/lib/runtime-bridge/session/conv-store-mirror";
import { runtimeState, setSocket } from "@/lib/runtime-bridge/state";
import { applyChatWsMessage, clearSessionByMsgId } from "@/lib/net/ws/chat-stream";
import { flushTextFrames } from "@/lib/net/ws/text-frames";
import { noteJobStatus } from "@/lib/chat/transcript/sub-agent-transcripts";
import { confirmSessionDeletion } from "@/lib/chat/session-deletion";
import { beginHistoryConnection, HISTORY_PROTOCOL, staleHistoryRead, useSessionHistory } from "@/lib/chat/history/session-history";
import { applyTranscriptUpdate, handleViewClosed, repairSessionViews } from "@/lib/runtime-bridge/session/transcript-updates";
import { acceptRunFrame, runFrameStillCurrent } from "@/lib/chat/decisions/run-seq";
import { applyRunState, listedRunStates, unlistedRunning, type RunStateData } from "@/lib/chat/run/running-sessions";
import { ownerAuthJustBootstrapped, waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { recoverOwnerAuth } from "@/lib/net/auth/owner-auth-recovery";
import { showToast } from "@/lib/format-utils/toast";
import {
  clearChannelRollback,
  confirmChannelRollback,
  consumeChannelRollback,
  drainAllChannelRollbacks,
  draftChannelChoiceHost,
  dropDraftChannelChoice,
} from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { notifyDesktopSessionLoaded } from "@/lib/desktop/self-update-reopen";
import { translateText } from "@/lib/i18n";
import { getQueryClient } from "@/lib/query-client";
import { applyProviderQuotaFrame, applyStatusQuotaFrame } from "@/lib/models/provider-state";
import { invalidate as invalidateSettings, setCachedSettings } from "@/lib/prefs/settings-cache";
import { PROVIDER_STATUS_URL } from "@/lib/settings/settings-urls";
import type { ProviderStatusPayload } from "@/lib/settings/provider-status.generated";
import {
  agentSettingsChanged,
  loadAgentSettings,
  updateAgentBadges,
} from "@/lib/runtime-bridge/providers";
import { loadProgramsMeta } from "@/lib/runtime-bridge/actions/functions-panel";
import { refreshStatusSource, setRunning, updateStatus } from "@/lib/runtime-bridge/ui";
import {
  applyConversationChannelState,
  invalidateChannelAccountsCache,
  refreshChannelBadge,
} from "@/lib/runtime-bridge/session/conversations";
import { onMachinesMessage } from "@/lib/machines/store";
import { loadExecutionCursors, recordExecutionCursor } from "@/lib/net/execution/execution-cursor";
import { pushStatusBadge } from "@/lib/tabs/top-bar-sync";
import {
  forgetSystemAccessWait,
  rememberSystemAccessWait,
} from "@/lib/access/system-access-wait-state";
import {
  getPendingUserMessageId,
  getPendingUserRequestId,
  hasPendingUserText,
} from "@/lib/chat/send/pending-user-text";
import { admissionPending, clearAdmissionObservations, currentTransmission, observeAdmission } from "@/lib/chat/send/chat-admission";
import {
  conflictsWithPendingAck, frameNamesPendingSend, markSendNotSent, pendingSendHasRow, rejectUnadmittedSend,
  returnSendsOnPageHide, settleSendsOnDisconnect, unconfirmedSend,
} from "@/lib/net/ws/unacked-sends";
import { reconcileAfterSessionLoad } from "@/lib/chat/send/send-queue";
import { sendAnswer } from "@/lib/net/ws/send-answer";
import { sendRefusalNotice } from "@/lib/chat/send/send-refusal-notice";
import { forgetWorkerCapabilities, noteWorkerCapabilities, noteWorkerReplied, REPEAT_SEND, workerSupports } from "@/lib/net/ws/worker-capabilities";
import { handleAppActivity, useAppActivity } from "@/lib/chat/run/app-activity";

/** An answer of the dispatcher to the send that waits in its conversation.
 *  True when it settled that send. */
export function settleSendAnswer(frame: { type?: string; error?: unknown; data?: Record<string, unknown> }): boolean {
  const named = frame.data?.session_id ?? (frame as { session_id?: unknown }).session_id;
  const sid = typeof named === "string" ? named : "";
  const id = sid && getPendingUserRequestId(sid);
  if (!id) return false;
  const answer = sendAnswer(frame, { sessionId: sid, clientRequestId: id, requestId: undefined, ...currentTransmission(sid) });
  if (!answer) return false;
  // A command has no row to say it in.
  const hasRow = pendingSendHasRow(sid);
  if (answer.refused) refuseSend(sid, id, answer.code);
  else unconfirmedSend(sid, id);
  if (!hasRow) {
    showToast(sendRefusalNotice(answer.code, translateText)
      ?? translateText("Delivery unconfirmed", "发送结果待确认"), { tone: "error", sessionId: sid });
  }
  return true;
}

/** The send ran nothing: its row says so, and its content goes back. */
function refuseSend(sid: string, id: string, code: string): void {
  markSendNotSent(sid, getPendingUserMessageId(sid), code);
  rejectUnadmittedSend(sid, code);
  const task = useSessionStore.getState().runningTasks[sid];
  if (task?.client_request_id === id && !task.execution_id && !task.msg_id) {
    useSessionStore.getState().setRunningTaskFor(sid, null, "always");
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
    console.error("[useWS] reducer error:", err);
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
  const receipt = code === "request_admitted" || code === "request_pending" || code === "request_conflict";
  if (!sid || !id) return receipt;
  const pending = frameNamesPendingSend(sid, data);
  if (!receipt) return !pending && hasPendingUserText(sid);
  if (!pending && code !== "request_admitted") return true;
  if (code === "request_pending") {
    // Only this socket's handshake can authorize an automatic repeat.
    // Otherwise the ACK deadline returns an unanswered draft for review.
    if (workerSupports(REPEAT_SEND) === true) admissionPending(sid, id, data.retry_after_ms);
  } else if (code === "request_conflict") {
    refuseSend(sid, id, code);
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
    if (ack.status_version === undefined || !Number.isSafeInteger(ack.status_version) || ack.status_version < 1) {
      if (pending) unconfirmedSend(sid, id);
      return true;
    }
    if (!observeAdmission(sid, ack, "receipt")) return true;
    if (pending) acceptChatAck(ack);
    else finishAcknowledgedReceipt(ack);
  } else if (pending) {
    unconfirmedSend(sid, id);
  }
  return true;
}

// A window has one shared socket. A replacement shell can mount before
// React cleans up its predecessor, including during authentication.
let disposeOwner: (() => void) | undefined;

export function useWS(): void {
  useEffect(() => {
    disposeOwner?.();
    disposeOwner = dispose;
    let socket: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let stopped = false;
    let authNoticeShown = false;
    let connectGeneration = 0;
    // The last time this socket heard anything.
    let heardAt = 0;
    let wakeCheck: ReturnType<typeof setTimeout> | undefined;
    let historyDeadline: ReturnType<typeof setTimeout> | undefined;
    let recovery: ReturnType<typeof createExecutionRecovery> | undefined;
    let externalRefresh: ReturnType<typeof setTimeout> | undefined;
    let externalRefreshId: string | undefined;
    let connectionAbort: AbortController | null = null;
    let hasConnectedOnce = false;
    let agentSettingsRefreshQueued = false;
    let projectsChangedQueued = false;
    let releaseConnection: (() => boolean) | undefined;

    function owns(connection: WebSocket | null): connection is WebSocket {
      return !stopped && connection !== null && socket === connection && runtimeState.ws === connection;
    }

    const isDesktopApp = (): boolean => {
      if (typeof window === "undefined") return false;
      const desktop = (
        window as unknown as {
          openprogramDesktop?: {
            refreshOwnerAuth?: unknown;
            auth?: { refreshOwnerToken?: unknown };
          };
        }
      ).openprogramDesktop;
      return (
        typeof desktop?.refreshOwnerAuth === "function"
        || typeof desktop?.auth?.refreshOwnerToken === "function"
      );
    };

    const markReconnecting = (): void => {
      useSessionStore.getState().setWsStatus?.("connecting");
      pushStatusBadge({
        label: "",
        tone: "connecting",
        title: translateText("reconnecting · local worker", "重连中 · 本地 Worker"),
      });
    };

    let attentionModPromise: Promise<typeof import("@/lib/desktop/attention")> | null = null;
    const loadAttentionMod = () => (attentionModPromise ??= import("@/lib/desktop/attention"));
    let conversationWorkModPromise: Promise<typeof import("@/lib/chat/conversation-work")> | null = null;
    const loadConversationWorkMod = () => (conversationWorkModPromise ??= import("@/lib/chat/conversation-work"));
    let otherBranchRunsModPromise: Promise<typeof import("@/lib/chat/run/other-branch-runs")> | null = null;
    const loadOtherBranchRunsMod = () => (otherBranchRunsModPromise ??= import("@/lib/chat/run/other-branch-runs"));
    let taskBlocksModPromise: Promise<typeof import("@/lib/chat/transcript/task-blocks")> | null = null;
    const loadTaskBlocksMod = () => (taskBlocksModPromise ??= import("@/lib/chat/transcript/task-blocks"));

    function refreshExternalTranscript(id: string, connection: WebSocket) {
      if (externalRefresh !== undefined && externalRefreshId === id) return;
      clearTimeout(externalRefresh);
      externalRefreshId = id;
      function refresh() {
        externalRefresh = undefined;
        if (!owns(connection) || connection.readyState !== WebSocket.OPEN
          || runtimeState.currentSessionId !== id) return;
        if (useSessionStore.getState().runningTasks[id]) {
          externalRefresh = setTimeout(refresh, 500);
          return;
        }
        requestSessionLoad({ action: "load_session", session_id: id, external_refresh: true }, true);
      }
      externalRefresh = setTimeout(refresh, 100);
    }

    /** React-side dispatch for all WS message types. Known types have
     *  explicit handlers; unknown types are surfaced as `op:ws-message`
     *  window events for component-level listeners. */
    function dispatch(msg: {
      type?: string;
      data?: Record<string, unknown>;
    }, recovered = false): boolean {
      const source = socket;
      if (msg.type !== "execution.replay") {
        const frame = msg as { execution?: { event_cursor?: unknown; status?: unknown; session_id?: unknown }; event_cursor?: unknown; data?: { event_cursor?: unknown; status?: unknown; session_id?: unknown } };
        const rawCursor = frame.event_cursor ?? frame.execution?.event_cursor ?? frame.data?.event_cursor;
        if (rawCursor !== undefined) {
          const observed = recordExecutionCursor(
            rawCursor,
            frame.execution ?? (msg.type === "execution.updated" ? frame.data : undefined),
          );
          if (observed.replayAfter !== undefined) {
            if (observed.cursor) recovery?.request(observed.cursor.execution_id, observed.replayAfter);
            return true;
          }
        }
      }
      if (msg.type === "operation_error" || msg.type === "action_error" || msg.type === "error") {
        if (settleSendAnswer(msg)) return true;
        // The refusal of access has its fields at the top.
        const failed = msg.data ?? (msg as Record<string, unknown>);
        // An answer to a read this page gave up (it shows another branch now)
        // says nothing about what it shows.
        if (failed.action === "load_session" && socket
          && (failSessionLoad(socket, failed) || failed.request_id === undefined)) {
          clearTimeout(historyDeadline);
          recovery?.start();
          // An id the server does not know (a stale link, a chat deleted
          // elsewhere): no sidebar row, and its tabs move on as on delete.
          const missing = failed.session_id;
          if (failed.code === "session_not_found" && typeof missing === "string" && missing) {
            void import("@/lib/tabs/navigation/open-session").then(({ forgetMissingSession }) => {
              if (!owns(source)) return;
              forgetMissingSession(missing);
            });
          }
        }
        if (consumeCommandErrorFrame(msg, translateText)) return true;
      }
      if (msg.type === "framework.interface" && socket && msg.data) {
        void receiveInterface(socket, msg.data);
        return true;
      }
      const d = msg.data;
      // Sent only in answer to a command of this socket; a broadcast run
      // state can arrive before the Worker's announcement.
      if (msg.type === "session_loaded" || (msg.type === "run_state" && !(msg as { broadcast?: unknown }).broadcast)) {
        noteWorkerReplied();
      }
      switch (msg.type) {
        case "pong":
          return true;
        case "worker_capabilities":
          noteWorkerCapabilities((msg as { server?: unknown }).server);
          return true;
        case "chat_ack":
          acceptChatAck(d ?? {});
          return true;
        case "chat_response": {
          if (receiveAdmission(d)) return true;
          const responseType = (d as { type?: unknown } | undefined)?.type;
          try {
            applyChatWsMessage({ type: "chat_response", data: d });
          } catch (err) {
            console.error("[useWS] reducer error:", err);
          }
          // High-frequency token/nested-stream deltas are pure transcript/stream
          // frames batched onto rAF by text-frames.ts; skip redundant legacy
          // bookkeeping scans on every token.
          if (responseType !== "stream_event" && responseType !== "execution_stream") {
            wsHandleChatResponse((d ?? {}) as never);
          }
          return true;
        }
        case "status":
          wsHandleStatus(msg as never);
          return true;
        // `steer_ack` is consumed by the request-correlated listener in
        // steer-message.ts. It needs no global session-store mutation here.
        case "steer_ack":
          return true;
        case "transcript_update":
          if (d) applyTranscriptUpdate(d as never);
          return true;
        case "transcript_gap":
          if (typeof d?.session_id === "string") repairSessionViews(d.session_id);
          return true;
        case "view_closed":
          if (typeof d?.view === "string") handleViewClosed(d.view);
          return true;
        case "branches_changed": {
          const sid = d?.session_id as string | undefined;
          if (sid) {
            const hadCached = Boolean(runtimeState._branchesByConv[sid]);
            delete runtimeState._branchesByConv[sid];
            if (
              sid === runtimeState.currentSessionId ||
              useSessionHistory.getState().pages[sid] ||
              hadCached
            ) {
              socket?.send(JSON.stringify({ action: "list_branches", session_id: sid }));
            }
          }
          return true;
        }
        case "attach_branch_result": {
          // Failure surface for the Branches panel's "Attach to" action.
          // On success (including duplicate re-attach) the attach card
          // reaches open chats as a transcript update and the branch list
          // as `branches_changed` (websocket_actions/branch.py::handle_attach_branch),
          // so only the failure branch needs handling here.
          if (d?.ok !== false) return true;
          // A frame owned by another conversation must not toast into this one.
          const sid = d?.session_id as string | undefined;
          if (sid && sid !== runtimeState.currentSessionId) return true;
          const err = (d?.error as string | undefined) || "unknown error";
          console.error("[useWS] attach_branch failed:", d);
          void import("@/lib/format-utils/toast").then(({ showToast }) => {
            showToast(
              translateText(`Branch attach failed: ${err}`, `分支挂接失败：${err}`),
              { tone: "error" },
            );
          });
          return true;
        }
        case "merge_branches_result": {
          if (!d?.failed) {
            const touched = new Set<string>();
            if (typeof d?.session_id === "string" && d.session_id) touched.add(d.session_id);
            for (const key of ["peers", "sub_sessions", "peer_session_ids", "merged_sessions"] as const) {
              const list = (d as Record<string, unknown> | undefined)?.[key];
              if (!Array.isArray(list)) continue;
              for (const entry of list) {
                if (typeof entry === "string" && entry) {
                  const peerSid = entry.split(":")[0]?.trim();
                  if (peerSid) touched.add(peerSid);
                } else if (entry && typeof entry === "object") {
                  const peerSid = (entry as { session_id?: unknown }).session_id;
                  if (typeof peerSid === "string" && peerSid.trim()) touched.add(peerSid.trim());
                }
              }
            }
            for (const cachedSid of Object.keys(runtimeState._branchesByConv)) {
              if (cachedSid) touched.add(cachedSid);
            }
            for (const peerSid of touched) {
              const hadCached = Boolean(runtimeState._branchesByConv[peerSid]);
              delete runtimeState._branchesByConv[peerSid];
              if (
                peerSid === runtimeState.currentSessionId ||
                useSessionHistory.getState().pages[peerSid] ||
                hadCached
              ) {
                socket?.send(JSON.stringify({ action: "list_branches", session_id: peerSid }));
              }
            }
            return true;
          }
          const sid = d?.session_id as string | undefined;
          if (sid && sid !== runtimeState.currentSessionId) return true;
          const err = (d?.error as string | undefined) || "unknown error";
          console.error("[useWS] merge_branches failed:", d);
          void import("@/lib/format-utils/toast").then(({ showToast }) => {
            showToast(
              translateText(`Branch merge failed: ${err}`, `分支合并失败：${err}`),
              { tone: "error" },
            );
          });
          return true;
        }
        case "nodes_deleted":
        case "nodes_restored":
          // Replies to the DAG canvas's delete / undo
          // (dag/interaction/selection/node-delete.ts owns the undo stack and the
          // action bar). The transcript learns of the change as a
          // transcript update.
          window.dispatchEvent(new CustomEvent("op:dag-nodes", {
            detail: { type: msg.type, data: d || {} },
          }));
          return true;
        case "branch_renamed":
        case "branch_name_deleted":
        case "branch_deleted": {
          const sid = d?.session_id as string | undefined;
          if (sid) {
            socket?.send(
              JSON.stringify({ action: "list_branches", session_id: sid }),
            );
          }
          return true;
        }
        case "permission_rules": {
          // 权限规则面板刷新：把 session 层规则派给 PermissionsSection。
          window.dispatchEvent(
            new CustomEvent("op:permission-rules", {
              detail: (d ?? {}) as PermissionRulesDetail,
            }),
          );
          return true;
        }
        case "changed": {
          const frame = msg as { topic?: unknown; keys?: unknown };
          if (typeof frame.topic !== "string") return true;
          const keys = Array.isArray(frame.keys) ? frame.keys.filter((k): k is string => typeof k === "string") : null;
          dispatchChanged(frame.topic, keys);
          return true;
        }
        case "changes_since": {
          missedSinceLoad(d);
          return true;
        }
        case "skills:changed": {
          // File-system watcher fired — refresh the skills list so the
          // /skills page, Discovery counts, and slash menu reflect the
          // change without any user action.
          import("@/lib/abilities/skills-store").then(({ useSkills }) => {
            useSkills.getState().fetchSkills();
          });
          return true;
        }
        case "plugins:changed":
        case "plugins:update_available":
          // Both mean "the plugins list is stale" — update_available is
          // broadcast by the server's update poll (server.py) and rides
          // the same refresh so the upgrade hint can surface.
          import("@/lib/abilities/plugins-store").then(({ usePluginsStore }) => {
            usePluginsStore.getState().refresh();
          });
          return true;
        case "programs:changed":
          // A harness was installed at runtime (cloned into agentics/ or
          // `programs install`) and the backend re-scanned — refresh the
          // function catalogue so its new functions show up live, no
          // reload needed. Same shape as skills/plugins above.
          import("@/lib/abilities/functions-actions").then(({ refreshFunctionsList }) => {
            refreshFunctionsList();
          });
          return true;
        case "execution.updated": {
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
          if (!execution?.execution_id) return true;
          const eventCursor = (msg as { event_cursor?: unknown }).event_cursor
            ?? (d as { event_cursor?: unknown } | undefined)?.event_cursor;
          window.dispatchEvent(new CustomEvent("op:execution-update", {
            detail: { execution, event_cursor: eventCursor },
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
          )) return true;
          const observedRunningExecution = useSessionStore.getState().runningTasks[String(execution.session_id || "")]?.execution_id === eid;
          if (execution.session_id) {
            const attentionSessionId = String(execution.session_id);
            const attentionStatus = execution.status;
            void loadAttentionMod().then(({ reportExecutionStatus }) =>
              reportExecutionStatus(eid, attentionSessionId, attentionStatus));
          }
          restoreForegroundExecutionTask(d?.foreground_task ?? execution.foreground_task, execution);
          {
            const store = useSessionStore.getState();
            const sid = String(execution.session_id || "");
            if (typeof execution.status_version === "number") {
              observeAdmission(sid, { execution_id: eid, status_version: execution.status_version });
            }
            const terminal = new Set(
              ["cancelled", "completed", "failed", "interrupted", "error", "done"],
            );
            if (terminal.has(String(execution.status))) {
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
            if (matches && terminal.has(String(execution.status))) {
              handleRunningTaskClear(sid, {
                execution_id: eid,
                ...(task?.msg_id ? { msg_id: task.msg_id } : {}),
              });
            }
            if (terminal.has(String(execution.status))) {
              // The page's own stop of this turn is answered here, once the
              // execution reports it ended; a command's answer only says the
              // stop is in force.
              let stopped = false;
              for (const [commandId, pendingCancel] of Object.entries(
                runtimeState._optimisticCancels,
              )) {
                if (
                  pendingCancel.sessionId === sid
                  && pendingCancel.task.execution_id === eid
                ) {
                  stopped = true;
                  delete runtimeState._optimisticCancels[commandId];
                }
              }
              if (stopped && execution.status === "cancelled") showToast("Stopped.");
            }
            // The terminal execution frame releases the composer; the reply's
            // own terminal row reaches the chat as a transcript update. An old
            // execution must not clear a newer task occupying this session.
            const fresh = useSessionStore.getState();
            if (
              sid === runtimeState.currentSessionId
              && shouldReleaseAfterExecution(recovered, observedRunningExecution)
              && terminal.has(String(execution.status))
              && (!fresh.runningTasks[sid]
                || fresh.runningTasks[sid]?.execution_id === eid)
            ) {
              setRunning(false);
            }
          }
          return true;
        }
        case "execution.replay": {
          const replay = d as { snapshot?: Record<string, unknown>; event_cursor?: unknown; recovery?: string } | undefined;
          const snapshot = replay?.snapshot;
          const replayId = (msg as { execution_id?: string }).execution_id ?? snapshot?.execution_id;
          if (typeof replayId === "string") {
            recovery?.complete(replayId, ["cancelled", "completed", "failed", "interrupted", "error", "done"].includes(String(snapshot?.status)));
          }
          if (snapshot && typeof snapshot.execution_id === "string") {
            recordExecutionCursor(replay?.event_cursor, snapshot, true);
            return dispatch({ type: "execution.updated", execution: snapshot, data: snapshot, event_cursor: replay?.event_cursor } as never, true);
          }
          return true;
        }
        case "execution.command.updated":
          // Canonical command frames carry `command` at the envelope root.
          // Do not fall back to the removed legacy nested payload.
          handleExecutionCommandUpdated(msg);
          return true;
        case "running_task": {
          const rd = d as { session_id?: string; run_seq?: unknown } | undefined;
          if (acceptRunFrame(rd?.session_id, rd?.run_seq)) handleRunningTask(d);
          return true;
        }
        case "running_task_clear":
          {
            const rd = d as { session_id?: string; run_seq?: unknown } | undefined;
            if (!acceptRunFrame(rd?.session_id, rd?.run_seq)) return true;
          }
          handleRunningTaskClear(
            (d as { session_id?: string } | undefined)?.session_id,
            {
              execution_id: (d as { execution_id?: string } | undefined)?.execution_id,
              msg_id: (d as { msg_id?: string } | undefined)?.msg_id,
            },
          );
          return true;
        case "job_status": {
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
          return true;
        }
        case "spawn_job_result":
        case "jobs_list":
        case "job":
        {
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
          return true;
        }
        case "provider_info":
        case "provider_changed":
          return true;
        case "agent_settings_changed": {
          // Coalesce bursty settings notifications within the same microtask so
          // back-to-back broadcasts do not issue duplicate reads and query invalidations.
          if (!agentSettingsRefreshQueued) {
            agentSettingsRefreshQueued = true;
            queueMicrotask(() => {
              agentSettingsRefreshQueued = false;
              if (!owns(source)) return;
              void agentSettingsChanged();
              const qc = getQueryClient();
              qc?.invalidateQueries({ queryKey: ["models-enabled"] });
              qc?.invalidateQueries({ queryKey: ["harnesses"] });
            });
          }
          return true;
        }
        case "provider_quota": {
          // One key's new quota and its provider's picker state: the model
          // picker and its trigger follow it without a request. Update
          // settings-cache directly too so Settings > Providers stays warm
          // even when unmounted, and keep the custom event for active listeners.
          applyProviderQuotaFrame(getQueryClient(), d as never);
          setCachedSettings<ProviderStatusPayload>(PROVIDER_STATUS_URL, (prev) =>
            prev ? applyStatusQuotaFrame(prev, d as never) : prev,
          );
          window.dispatchEvent(new CustomEvent("op:provider-quota", { detail: d }));
          return true;
        }
        case "provider.credentials.changed": {
          // A provider's credential list changed (added, renamed, reordered,
          // cooling, refused): its Credentials section, the card counts and
          // the model menu's key row read it again.
          const provider = typeof d?.provider === "string" ? d.provider : "";
          invalidateSettings(
            provider
              ? `/api/providers/${encodeURIComponent(provider)}/credentials`
              : /\/api\/providers\/[^/]+\/credentials$/,
          );
          const queryClient = getQueryClient();
          queryClient?.invalidateQueries({ queryKey: ["provider-credentials", provider] });
          window.dispatchEvent(new CustomEvent("op:provider-credentials-changed", { detail: { provider } }));
          return true;
        }
        case "session.credentials.changed": {
          // A conversation was pinned to a credential, or set back to automatic.
          const sid = typeof d?.session_id === "string" ? d.session_id : "";
          if (sid) getQueryClient()?.invalidateQueries({ queryKey: ["session-credentials", sid] });
          return true;
        }
        case "provider_models_changed": {
          const provider = typeof d?.provider === "string" ? d.provider : "";
          const queryClient = getQueryClient();
          queryClient?.invalidateQueries({ queryKey: ["models-enabled"] });
          // The current settings surface still owns its provider-model rows
          // as local component state.  Give it the same invalidation signal;
          // this can disappear once that surface is migrated to React Query.
          window.dispatchEvent(new CustomEvent("op:provider-models-changed", {
            detail: { provider },
          }));
          return true;
        }
        case "chat_session_update":
          if (d?.session_id && runtimeState._agentSettings.chat) {
            runtimeState._agentSettings.chat.session_id = d.session_id;
            updateAgentBadges();
          }
          return true;
        case "event":
          return true;
        // runtime.ask/confirm/approval —— 系统停下来等用户决定。入 composer
        // 的 pendingDecisions 队列，由输入框 question/approval mode 承接呈现
        // （docs/reference/design/ui/composer/composer-interaction-modes.html）。不再走独立浮窗。
        case "system_access.waiting":
        case "system_access.resolved":
          if (msg.type === "system_access.waiting" && d) {
            // Only the worker's live request may arm native setup. A
            // session_loaded/reconnect replay is a status restoration and
            // must remain passive until the owner explicitly acts.
            rememberSystemAccessWait(d, d.live === true);
            if (d.live === true && typeof d.wait_id === "string" && typeof d.session_id === "string") {
              const waitId = d.wait_id;
              const waitSessionId = d.session_id;
              void import("@/lib/desktop/attention").then(({ reportAttention }) => reportAttention({
                kind: "system_access", sessionId: waitSessionId, key: `system-access:${waitId}`,
              }));
            }
            for (const request of pendingExecutionReplayRequests([d])) {
              recovery?.request(request.execution_id, request.after_sequence);
            }
          } else if (msg.type === "system_access.resolved" && d) {
            forgetSystemAccessWait(d);
          }
          window.dispatchEvent(new CustomEvent("op:system-access", { detail: { type: msg.type, data: d } }));
          return true;
        case "question.asked":
          import("@/lib/session-store").then(({ useSessionStore }) => {
            if (!owns(source)) return;
            const dd = (d || {}) as Record<string, unknown>;
            if (!dd.id) return;
            const decisionSessionId = String(dd.asked_in_session || dd.session_id || "");
            void loadAttentionMod().then(({ reportAttention }) => reportAttention({
              kind: "needs_input",
              sessionId: decisionSessionId,
              key: `question:${String(dd.id)}`,
              detail: String(dd.prompt || ""),
            }));
            for (const request of pendingExecutionReplayRequests([dd])) {
              recovery?.request(request.execution_id, request.after_sequence);
            }
            useSessionStore.getState().enqueueDecision({
              id: String(dd.id),
              sessionId: decisionSessionId,
              executionId: String(dd.execution_id || ""),
              waitGeneration: Number(dd.wait_generation || 0),
              expectedVersion: Number(dd.expected_version || 0),
              kind: (dd.kind as "ask" | "confirm" | "approval" | "form" | "ask_many") || "ask",
              prompt: String(dd.prompt || ""),
              options: Array.isArray(dd.options) ? (dd.options as string[]) : [],
              multi: Boolean(dd.multi),
              allow_custom: dd.allow_custom !== false,
              detail: dd.detail ? String(dd.detail) : undefined,
              tool: dd.tool ? String(dd.tool) : undefined,
              args: (dd.args as Record<string, unknown>) || undefined,
              allowedScopes: Array.isArray(dd.allowed_scopes) ? dd.allowed_scopes.filter((scope): scope is string => typeof scope === "string") : undefined,
              risk_level: (dd.risk_level as "low" | "medium" | "high") || undefined,
              askedBy: typeof dd.asked_by === "string" && dd.asked_by ? dd.asked_by : undefined,
              reason: typeof dd.reason === "string" && dd.reason ? dd.reason : undefined,
              writeRoot: typeof dd.write_root === "string" && dd.write_root ? dd.write_root : undefined,
              schema:
                dd.schema && typeof dd.schema === "object"
                  ? (dd.schema as PendingDecision["schema"])
                  : undefined,
              questions: Array.isArray(dd.questions)
                ? (dd.questions as PendingDecision["questions"])
                : undefined,
            });
          });
          return true;
        case "question.replied":
        case "question.rejected":
          import("@/lib/session-store").then(({ useSessionStore }) => {
            if (!owns(source)) return;
            const id = (d as Record<string, unknown>)?.id;
            if (id) useSessionStore.getState().dequeueDecision(String(id));
          });
          return true;
        case "functions_list":
          if (Array.isArray(d)) useFunctions.getState().setFunctions(d);
          void loadProgramsMeta();
          return true;
        case "channel_accounts":
          onChannelAccountsMessage(d as never);
          return true;
        case "machines":
          onMachinesMessage(d);
          return true;
        case "branches_list":
          onBranchesListMessage(d as never);
          return true;
        case "branch_checked_out":
          onBranchCheckedOut(d as never);
          return true;
        case "workspace_alignment_resolved":
          onWorkspaceAlignmentResolved(d as never);
          return true;
        // Broadcast after set_working_dirs succeeds — the backend is the
        // source of truth, so it overwrites any optimistic UI update.
        case "working_dirs":
          import("@/lib/session-store").then(({ useSessionStore }) => {
            if (!owns(source)) return;
            const dd = (d || {}) as { session_id?: string; dirs?: unknown };
            if (!dd.session_id) return;
            useSessionStore
              .getState()
              .setAdditionalWorkingDirs(
                dd.session_id,
                Array.isArray(dd.dirs) ? (dd.dirs as string[]) : [],
              );
          });
          return true;
        case "permission_changed": {
          const value = d as { session_id?: string; mode?: unknown; version?: unknown; active_branch_id?: unknown };
          if (value?.session_id) {
            const store = useSessionStore.getState();
            if (!sameSettingsBranch(store.composerSettingsBySession[value.session_id] ?? {}, value)) return true;
            const patch = permissionSnapshotPatch(store.composerSettingsBySession[value.session_id] ?? {}, value);
            if (patch) store.setComposerSettings(patch, value.session_id);
          }
          return true;
        }
        case "sandbox_changed":
          import("@/lib/session-store").then(({ useSessionStore }) => {
            if (!owns(source)) return;
            const dd = (d || {}) as { session_id?: string; sandbox?: unknown; request_id?: string; active_branch_id?: unknown };
            // Correlated replies belong to their request owner, which rejects stale reads.
            if (dd.request_id) return;
            if (!dd.session_id || typeof dd.sandbox !== "boolean") return;
            if (!sameSettingsBranch(useSessionStore.getState().composerSettingsBySession[dd.session_id] ?? {}, dd)) return;
            useSessionStore
              .getState()
              .setComposerSettings({ sandbox: dd.sandbox }, dd.session_id);
          });
          return true;
        case "session_loaded": {
          if (!socket || !d) return true;
          const stale = staleHistoryRead(d.id, d.window);
          // Retire even obsolete reads through the owner so a queued refresh can run.
          if (!acceptSessionLoad(socket, d, stale ? () => {} : loadSessionData)) return true;
          clearTimeout(historyDeadline);
          recovery?.start();
          if (stale) return true;
          notifyDesktopSessionLoaded((d as { id?: unknown } | null)?.id);
          {
            const dd = d as {
              id?: unknown;
              head_id?: unknown;
              messages?: unknown;
              turns?: Array<{ rows: Array<{ id?: unknown; status?: unknown; attachCards?: unknown[]; runtimeChildren?: unknown[] }> }>;
              graph?: unknown;
              run_active?: unknown;
              run_task?: { msg_id?: string; execution_id?: string; status_version?: number; op_kind?: string; op_id?: string } | null;
              run_seq?: unknown;
              restart_undecided?: unknown;
            } | undefined;
            if (typeof dd?.id === "string" && dd.id) {
              const sid = dd.id;
              const runFresh = acceptRunFrame(sid, dd.run_seq);
              if (runFresh && dd.run_active === true && dd.run_task) observeAdmission(sid, dd.run_task);
              // In the same step as the rows: a later switch of branch must
              // not find this answer still to be applied.
              reconcileAfterSessionLoad(sid, dd.run_active === true, dd.run_task,
                runFresh && runFrameStillCurrent(sid, dd.run_seq), dd.restart_undecided === true);
            }
          }
          // Restore the session's additional working directories from the
          // persisted settings (refresh / device switch recovery). Its
          // permission and sandbox came with the rows (loadSessionData).
          {
            const dd = d as Record<string, unknown> | null;
            const sid = dd?.id;
            const settings = dd?.settings as
              | Record<string, unknown>
              | undefined;
            const dirs = settings?.additional_working_dirs;
            if (typeof sid === "string" && sid && Array.isArray(dirs)) {
              useSessionStore.getState().setAdditionalWorkingDirs(sid, dirs as string[]);
            }
          }
          // 刷新恢复：函数可能正阻塞在 runtime.ask 等用户答题。live 的
          // question.asked 帧在本次（重）连之前就发过了，刷新后丢了卡片 →
          // 函数卡在 Running。这里确定性地按 session 主动拉一次还在 pending
          // 的提问重建卡片（不靠 WS replay 时序）。
          {
            const sid = (d as Record<string, unknown>)?.id;
            if (typeof sid === "string" && sid) {
              const previousDecisions = useSessionStore.getState().pendingDecisions.filter((q) => q.sessionId === sid);
              void fetch(`/api/questions?session_id=${encodeURIComponent(sid)}`, { signal: connectionAbort?.signal })
                .then((r) => (r.ok ? r.json() as Promise<{ questions?: unknown }> : null))
                .then((j) => {
                  if (!owns(source) || !j || !Array.isArray(j.questions)) return;
                  const qs = j.questions.filter(
                    (q): q is Record<string, unknown> => !!q && typeof q === "object",
                  );
                  for (const request of pendingExecutionReplayRequests(qs)) {
                    recovery?.request(request.execution_id, request.after_sequence);
                  }
                  import("@/lib/session-store").then(({ useSessionStore }) => {
                    if (!owns(source)) return;
                    const store = useSessionStore.getState();
                    const openIds = new Set(qs.map((q: Record<string, unknown>) => String(q.id)));
                    for (const prior of previousDecisions) {
                      if (!openIds.has(prior.id) && store.pendingDecisions.includes(prior)) store.dequeueDecision(prior.id);
                    }
                    for (const dd of qs as Record<string, unknown>[]) {
                      if (!dd.id) continue;
                      store.enqueueDecision({
                        id: String(dd.id),
                        sessionId: String(dd.asked_in_session || dd.session_id || sid),
                        executionId: String(dd.execution_id || ""),
                        waitGeneration: Number(dd.wait_generation || 0),
                        expectedVersion: Number(dd.expected_version || 0),
                        kind: (dd.kind as PendingDecision["kind"]) || "ask",
                        prompt: String(dd.prompt || ""),
                        options: Array.isArray(dd.options) ? (dd.options as string[]) : [],
                        multi: Boolean(dd.multi),
                        allow_custom: dd.allow_custom !== false,
                        detail: dd.detail ? String(dd.detail) : undefined,
                        tool: dd.tool ? String(dd.tool) : undefined,
                        args: (dd.args as Record<string, unknown>) || undefined,
              allowedScopes: Array.isArray(dd.allowed_scopes) ? dd.allowed_scopes.filter((scope): scope is string => typeof scope === "string") : undefined,
              risk_level: (dd.risk_level as "low" | "medium" | "high") || undefined,
              askedBy: typeof dd.asked_by === "string" && dd.asked_by ? dd.asked_by : undefined,
              reason: typeof dd.reason === "string" && dd.reason ? dd.reason : undefined,
              writeRoot: typeof dd.write_root === "string" && dd.write_root ? dd.write_root : undefined,
                        schema:
                          dd.schema && typeof dd.schema === "object"
                            ? (dd.schema as PendingDecision["schema"])
                            : undefined,
                        questions: Array.isArray(dd.questions)
                          ? (dd.questions as PendingDecision["questions"])
                          : undefined,
                      });
                    }
                  });
                })
                .catch(() => { /* 网络抖动忽略；WS replay 仍是兜底 */ });
            }
          }
          return true;
        }
        case "run_state": {
          applyRunState(d as RunStateData | undefined);
          return true;
        }
        case "running_sessions": {
          // The answer to this connection's `get_running_sessions`
          // (lib/chat/run/running-sessions.ts).
          const listed = listedRunStates(d);
          for (const state of listed) applyRunState(state);
          void import("@/lib/chat/run/other-branch-runs").then(({ useOtherBranchRuns, sessionsWithBranchRun }) => {
            if (!owns(source)) return;
            const shown = [
              ...Object.keys(useSessionStore.getState().runningTasks),
              ...Object.keys(sessionsWithBranchRun(useOtherBranchRuns.getState().runs)),
            ];
            for (const sid of unlistedRunning(listed, shown, runtimeState.currentSessionId)) {
              socket?.send(JSON.stringify({ action: "get_run_state", session_id: sid }));
            }
          });
          return true;
        }
        case "sessions_list": {
          const envelope = msg as {
            append?: boolean;
            has_more?: boolean;
            next_cursor?: number | null;
            archived_count?: number;
            total_active?: number;
            include_archived?: boolean;
            project_id?: string | null;
          };
          handleSessionsList((d ?? []) as never, {
            append: envelope.append,
            has_more: envelope.has_more,
            next_cursor: envelope.next_cursor,
            archived_count: envelope.archived_count,
            total_active: envelope.total_active,
            include_archived: envelope.include_archived,
            project_id: envelope.project_id,
          });
          if (Array.isArray(d)) {
            if (envelope.append || envelope.project_id) useAppActivity.getState().merge(d);
            else useAppActivity.getState().seed(d);
          }
          return true;
        }
        case "external_transcript_changed": {
          const id = runtimeState.currentSessionId;
          if (id && socket && (d?.session_id === id ||
            (Array.isArray(d?.session_ids) && d.session_ids.includes(id)))) {
            refreshExternalTranscript(id, socket);
          }
          return true;
        }
        case "app_activity":
          handleAppActivity(d);
          return true;
        case "always_on_report": {
          const report = d?.report as { id?: unknown; session_id?: unknown; title?: unknown } | undefined;
          const sid = report?.session_id;
          // The server decides from the Agent's notify rules whether this
          // kind of report raises a desktop notification (lib/desktop/attention).
          // The desktop App says it took the notification; without that answer
          // the worker posts it itself.
          if (typeof sid === "string" && sid && typeof report?.id === "string") {
            const reportId = report.id;
            void import("@/lib/desktop/attention").then(({ reportAttention, reportNotifiesDesktop }) => {
              if (!owns(source)) return;
              if (!reportNotifiesDesktop(d)) return;
              const shown = reportAttention({
                kind: "report", sessionId: sid, key: `always-on-report:${reportId}`,
                title: typeof d?.agent_name === "string" ? d.agent_name : undefined,
                detail: typeof report.title === "string" ? report.title : undefined,
              });
              if (shown) socket?.send(JSON.stringify({ action: "reminder_shown", id: reportId }));
            });
          }
          if (typeof sid === "string" && sid) {
            void import("@/lib/chat/conversation-work").then(({ notifyConversationWorkChanged }) => notifyConversationWorkChanged(sid));
          }
          return true;
        }
        case "reminder": {
          // A scheduled reminder came due (openprogram/runtime/scheduler/reminders.py).
          const reminderId = typeof d?.id === "string" ? d.id : "";
          const message = typeof d?.message === "string" ? d.message : "";
          if (reminderId && message) {
            const sid = typeof d?.session_id === "string" ? d.session_id : "";
            void import("@/lib/format-utils/toast").then(({ showToast }) =>
              showToast(`⏰ ${message}`, { duration: 15000 }));
            // The desktop App posts the system notification and says so;
            // without that answer the worker posts it itself.
            void import("@/lib/desktop/attention").then(({ reportAttention }) => {
              if (!owns(source)) return;
              const shown = reportAttention({
                kind: "reminder", sessionId: sid, key: `reminder:${reminderId}`,
                title: translateText("Reminder", "提醒"), detail: message,
              });
              if (shown) socket?.send(JSON.stringify({ action: "reminder_shown", id: reminderId }));
            });
          }
          return true;
        }
        case "memory_writer_failed": {
          // The background memory writer failed in a way its own repairs and
          // retries do not cover (openprogram/state/memory/runtime/writer_status.py);
          // said once per streak.
          const reason = typeof d?.reason_code === "string" ? d.reason_code : "";
          void import("@/components/memory/writer-health").then(({ writerFailureText }) =>
            import("@/lib/format-utils/toast").then(({ showToast }) => showToast(
              translateText("Conversations are not reaching memory: ", "对话没有写进记忆：") + writerFailureText(reason),
              { tone: "error", duration: 12000, link: { label: translateText("Open Memory", "打开记忆"), href: "/memory" } },
            )));
          return true;
        }
        case "always_on_update":
        case "open_work_update": {
          // A conversation's wake, report delivery or open work changed
          // (openprogram/runtime/conversation/always_on, openprogram/runtime/conversation/open_work.py).
          const sid = d?.session_id;
          if (typeof sid === "string" && sid) {
            void loadConversationWorkMod().then(({ notifyConversationWorkChanged }) => notifyConversationWorkChanged(sid));
          }
          return true;
        }
        case "branch_running_task":
        case "branch_running_task_clear": {
          // Another branch's run, kept for the panes that show a different
          // branch of the conversation (lib/chat/run/other-branch-runs.ts).
          const type = msg.type;
          if (d && typeof d === "object") {
            void loadOtherBranchRunsMod().then(({ useOtherBranchRuns }) => {
              if (!owns(source)) return;
              useOtherBranchRuns.getState().applyFrame(type, d as Record<string, unknown>);
            });
          }
          return true;
        }
        case "todos_update": {
          // A task changed; `changed` holds its segment under the reply
          // that changed it (lib/chat/transcript/task-blocks.ts).
          const sid = d?.session_id;
          if (typeof sid === "string" && sid) {
            const changed = d?.changed;
            void loadTaskBlocksMod().then(({ useTaskStore }) => {
              if (!owns(source)) return;
              useTaskStore.getState().upsert(sid, changed);
            });
          }
          return true;
        }
        case "projects_changed":
          if (!projectsChangedQueued) {
            projectsChangedQueued = true;
            queueMicrotask(() => {
              projectsChangedQueued = false;
              if (owns(source)) window.dispatchEvent(new Event("project-changed"));
            });
          }
          return true;
        case "frontend_build":
          // Static import: after a swap this page's lazy chunks no longer exist.
          noteFrontendBuild(d?.id);
          return true;
        case "session_updated":
          handleSessionUpdated((d ?? null) as never);
          return true;
        case "sessions_batch_updated":
          handleSessionsBatchUpdated((d ?? null) as never);
          return true;
        case "sessions_batch_deleted": {
          const ids = Array.isArray((d as { session_ids?: unknown[] } | undefined)?.session_ids)
            ? ((d as { session_ids: unknown[] }).session_ids)
            : [];
          for (const rawId of ids) {
            if (typeof rawId === "string" && rawId) {
              clearChannelRollback(rawId);
              dropDraftChannelChoice(draftChannelChoiceHost, rawId, false);
            }
          }
          handleSessionsBatchDeleted((d ?? null) as never);
          return true;
        }
        case "session_deleted": {
          // The broadcast can beat the direct reply, including on the
          // requesting socket. In other windows it is the only confirmation.
          const sid = (msg as { session_id?: string }).session_id;
          if (typeof sid === "string" && sid && owns(source) && !confirmSessionDeletion(sid, source)) {
            void import("@/lib/tabs/navigation/open-session").then(({ forgetDeletedSession }) => {
              if (!owns(source)) return;
              forgetDeletedSession(sid);
            });
          }
          return true;
        }
        case "session_channel_updated": {
          const sid = d?.session_id as string | undefined;
          if (d?.ok) {
            if (sid) {
              const nextChannel = (d.channel as string) || null;
              const nextState = {
                channel: nextChannel,
                account_id: nextChannel ? ((d.account_id as string) || "default") : null,
                peer: nextChannel ? ((d.peer as string) || null) : null,
                peer_display: nextChannel ? ((d.peer_display as string) || null) : null,
              };
              const isExternalEviction = Boolean((d as { evicted_by?: unknown }).evicted_by);
              if (isExternalEviction) {
                clearChannelRollback(sid);
                applyConversationChannelState(sid, nextState, { refresh: true });
              } else if (confirmChannelRollback(sid, nextState) !== false) {
                applyConversationChannelState(sid, nextState, { refresh: true });
              }
            }
          } else {
            const rollback = sid ? consumeChannelRollback(sid) : null;
            if (sid && rollback) {
              applyConversationChannelState(sid, rollback, { refresh: true });
            }
            const err = typeof d?.error === "string" && d.error.trim()
              ? d.error
              : "Failed to update channel binding.";
            showToast(err, { tone: "error", sessionId: sid });
          }
          return true;
        }
        // Catch-all: surface any unhandled backend message as a window
        // event so component-level listeners (project menu, settings
        // panel, etc.) can pick them up without needing
        // a dedicated case here. This replaces the legacy
        // window.handleMessage fallback.
        default:
          try {
            window.dispatchEvent(
              new CustomEvent("op:ws-message", {
                detail: { type: msg.type, data: d },
              }),
            );
          } catch {
            /* defensive */
          }
          return true;
      }
    }

    function connect(): void {
      if (stopped || socket) return;
      void connectAuthenticated();
    }

    async function connectAuthenticated(): Promise<void> {
      const generation = ++connectGeneration;
      connectionAbort?.abort();
      const attemptAbort = new AbortController();
      connectionAbort = attemptAbort;
      if (stopped) return;
      if (hasConnectedOnce || isDesktopApp()) {
        markReconnecting();
      }
      try {
        await waitForOwnerAuthBootstrap();
        if (stopped || generation !== connectGeneration) return;
        // Skip the extra /api/auth/session HTTP probe when #token= or #pair=
        // just exchanged for a cookie moments ago on initial socket connect.
        if (!(generation === 1 && ownerAuthJustBootstrapped())) {
          const probe = await fetch("/api/auth/session", {
            signal: attemptAbort.signal,
            credentials: "same-origin",
            cache: "no-store",
            redirect: "error",
          });
          if (stopped || generation !== connectGeneration) return;
          if (probe.status === 401) {
            const inApp = isDesktopApp();
            if (inApp) markReconnecting();
            const recovered = await recoverOwnerAuth({ signal: attemptAbort.signal });
            if (stopped || generation !== connectGeneration) return;
            if (recovered) {
              authNoticeShown = false;
            } else {
              updateStatus("disconnected");
              if (mobileBridge()) {
                // Reachable, and the credential refused: the device was
                // revoked. The app takes the user back to pairing.
                callMobile("signedOut");
                return;
              }
              if (!authNoticeShown) {
                authNoticeShown = true;
                // The worker mints a new owner token each time it starts. The
                // App retries across the Worker settle window; only surface the
                // expiry notice if recovery genuinely failed after settling.
                showToast(inApp
                  ? translateText(
                    "Owner authentication expired. Reopen OpenProgram to continue.",
                    "所有者认证已过期。请重新打开 OpenProgram 后再继续。",
                  )
                  : translateText(
                    "This page isn't signed in, so it can't load providers, models or agents. Run `openprogram web` in a terminal to open it signed in (`openprogram dev open` for the development instance).",
                    "这个页面没有登录，读不到 Provider、模型和 Agent。在终端运行 `openprogram web`，会打开已登录的页面（开发版用 `openprogram dev open`）。",
                  ), { tone: "error", duration: 20000 });
              }
              if (!stopped) reconnectTimer = setTimeout(connect, 5000);
              return;
            }
          }
        }
      } catch {
        /* Probe failure is not fatal; the WebSocket handshake still reports auth. */
      }
      if (stopped || generation !== connectGeneration) return;
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const FRAME_BUDGET_MS = 6;
      const MIN_SYNC_FRAMES_PER_SLICE = 8;
      const pendingFrames: WsFrame[] = [];
      let drainRafId = 0;
      let drainTimerId: ReturnType<typeof setTimeout> | null = null;
      let sliceWindowStart = 0;
      let sliceSpentMs = 0;
      let sliceFrameCount = 0;

      const cancelPendingFrameDrain = () => {
        if (drainRafId) {
          globalThis.cancelAnimationFrame?.(drainRafId);
          drainRafId = 0;
        }
        if (drainTimerId !== null) {
          clearTimeout(drainTimerId);
          drainTimerId = null;
        }
        pendingFrames.length = 0;
      };

      const processFrame = (frame: WsFrame) => {
        try {
          dispatch(frame as { type?: string; data?: Record<string, unknown> });
        } catch (err) {
          console.error("[useWS] frame handler error:", err);
        }
      };

      const schedulePendingFrameDrain = () => {
        if (drainRafId || drainTimerId !== null) return;
        const hidden = typeof document !== "undefined" && document.visibilityState === "hidden";
        if (!hidden && typeof globalThis.requestAnimationFrame === "function") {
          drainRafId = globalThis.requestAnimationFrame(() => {
            drainPendingFrames();
          });
          // Arm a bounded fallback timer alongside rAF so hiding, minimizing,
          // or Space-switching the App window mid-burst never stalls WS frames.
          drainTimerId = setTimeout(() => {
            drainPendingFrames();
          }, 32);
        } else {
          drainTimerId = setTimeout(() => {
            drainPendingFrames();
          }, 0);
        }
      };

      const drainPendingFrames = () => {
        if (drainRafId) {
          globalThis.cancelAnimationFrame?.(drainRafId);
          drainRafId = 0;
        }
        if (drainTimerId !== null) {
          clearTimeout(drainTimerId);
          drainTimerId = null;
        }
        if (!owns(connection)) {
          cancelPendingFrameDrain();
          return;
        }
        sliceWindowStart = nowFn();
        sliceSpentMs = 0;
        sliceFrameCount = 0;
        while (pendingFrames.length > 0) {
          if (!owns(connection)) {
            cancelPendingFrameDrain();
            return;
          }
          const t0 = nowFn();
          processFrame(pendingFrames.shift()!);
          sliceSpentMs += Math.max(0, nowFn() - t0);
          sliceFrameCount += 1;
          if (
            pendingFrames.length > 0
            && sliceFrameCount >= MIN_SYNC_FRAMES_PER_SLICE
            && sliceSpentMs >= FRAME_BUDGET_MS
          ) {
            schedulePendingFrameDrain();
            return;
          }
        }
      };
      // In the phone app the page is not on the computer's origin: the app
      // names the socket's address and its credential subprotocol.
      const mobile = mobileBridge();
      socket = mobile
        ? new WebSocket(mobile.socket.url, mobile.socket.protocols)
        : new WebSocket(proto + "//" + location.host + "/ws");
      const connection = socket;
      const nowFn = typeof performance !== "undefined" ? () => performance.now() : Date.now;
      // Parsing the frame counts toward the slice's budget.
      let receivedAt = 0;
      const reader = createSocketFrameReader(connection, frames => {
        if (!owns(connection)) return;
        // Preserve strict FIFO frame ordering whenever an earlier burst slice
        // is already queued for the next animation frame.
        if (pendingFrames.length > 0) {
          pendingFrames.push(...frames);
          schedulePendingFrameDrain();
          return;
        }
        const canDefer = typeof globalThis.requestAnimationFrame === "function";
        const t0 = receivedAt;
        if (t0 - sliceWindowStart >= 8) {
          sliceWindowStart = t0;
          sliceSpentMs = 0;
          sliceFrameCount = 0;
        }
        if (canDefer && sliceFrameCount >= MIN_SYNC_FRAMES_PER_SLICE && sliceSpentMs >= FRAME_BUDGET_MS) {
          pendingFrames.push(...frames);
          schedulePendingFrameDrain();
          return;
        }
        processFrame(frames[0]);
        // Frames held back by a rebuilt reply run in a later task: a request
        // awaiting that reply first applies it, and they apply on top of it.
        if (frames.length > 1 && owns(connection)) {
          pendingFrames.push(...frames.slice(1));
          schedulePendingFrameDrain();
        }
        sliceSpentMs += Math.max(0, nowFn() - t0);
        sliceFrameCount += 1;
      });
      recovery?.dispose();
      const connectionRecovery = createExecutionRecovery({
        send: request => {
          if (!owns(connection) || connection.readyState !== WebSocket.OPEN) throw new Error("Connection closed");
          connection.send(JSON.stringify(request));
        },
        schedule: (callback, delay) => setTimeout(callback, delay),
        cancel: timer => clearTimeout(timer),
      });
      recovery = connectionRecovery;
      setSocket(socket);
      forgetWorkerCapabilities();
      pushStatusBadge();

      socket.onopen = () => {
        if (!owns(connection)) return;
        beginHistoryConnection();
        hasConnectedOnce = true;
        authNoticeShown = false;
        socket?.send(JSON.stringify({ action: "framework_interface_register", window_id: interfaceWindowId() }));
        invalidateChannelAccountsCache();
        updateStatus("connected");
        window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
        if (reconnectTimer) {
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
        // currentSessionId is derived from the URL by state.js / the
        // app-shell route effect — send agent_settings + the initial
        // session load so badges + transcript reflect the right conv.
        loadAgentSettings();
        // Changes told while the socket was down were lost: after a drop
        // every topic a window listens to reads again, and every active
        // query once (lib/query-client.ts); the first open reads again only
        // what the Worker says changed since the page loaded.
        socketOpened(frame => socket?.send(JSON.stringify(frame)));
        window.dispatchEvent(new CustomEvent("op:provider-models-changed", {
          detail: { provider: "" },
        }));
        const desktopWindowId = (
          window as unknown as { openprogramDesktop?: { windowId?: string } }
        ).openprogramDesktop?.windowId;
        if (desktopWindowId) {
          socket?.send(JSON.stringify({
            action: "webtab_register", window_id: desktopWindowId,
          }));
        }
        // Before the focus below: a fresh socket counts as visible, and a
        // reconnect in a background window must not read the open chat.
        socket?.send(JSON.stringify({
          action: "set_window_hidden", hidden: document.visibilityState === "hidden",
        }));
        socket?.send(JSON.stringify({
          action: "list_sessions",
          history_version: HISTORY_PROTOCOL,
          include_archived: false,
          limit: 150,
        }));
        // A run's step ("Compacting context…") ends with a frame of its
        // own, which a socket that was down may have missed: the step is
        // dropped here. A compaction still going then reads as an ordinary
        // running turn until it ends.
        {
          const store = useSessionStore.getState();
          for (const [sid, task] of Object.entries(store.runningTasks)) {
            if (!task?.phase || task.op_kind === "compact") continue;
            const { phase: _phase, ...rest } = task;
            store.setRunningTaskFor(sid, rest, "never");
          }
        }
        // Turns already going announced themselves before this socket
        // opened: ask which conversations run (the `running_sessions` case).
        socket?.send(JSON.stringify({ action: "get_running_sessions" }));
        // Machine changes broadcast while disconnected were missed;
        // the reply lands in the `machines` case below.
        socket?.send(JSON.stringify({ action: "list_machines" }));
        if (runtimeState.currentSessionId) {
          clearTimeout(historyDeadline);
          historyDeadline = setTimeout(() => connectionRecovery.start(), 15_000);
          requestSessionLoad({
              action: "load_session",
              session_id: runtimeState.currentSessionId,
            });
          // Re-establish "viewing this conv" focus + clear any unread (blue
          // status dot) that accrued while the socket was disconnected.
          socket?.send(
            JSON.stringify({
              action: "mark_session_read",
              session_id: runtimeState.currentSessionId,
            }),
          );
        }
        for (const cursor of loadExecutionCursors()) {
          connectionRecovery.request(cursor.execution_id, cursor.next_sequence - 1);
        }
        // The first transcript unblocks recovery. An empty/new chat has no
        // transcript request to wait for.
        if (!runtimeState.currentSessionId) connectionRecovery.start();
        // A queue item whose socket write failed is retained in renderer
        // memory. Query background sessions without load_session: loading a
        // transcript also changes this socket's focused-session marker.
        void import("@/lib/chat/send/send-queue").then((m) => {
          if (!owns(connection)) return;
          const queued = Object.keys(m.useSendQueue.getState().queues);
          const focused = runtimeState.currentSessionId;
          for (const sid of new Set(queued.filter((id) => id !== focused))) {
            socket?.send(JSON.stringify({ action: "get_run_state", session_id: sid }));
          }
        });
      };

      socket.onmessage = (e) => {
        if (!owns(connection)) return;
        heardAt = Date.now();
        receivedAt = nowFn();
        try {
          reader.receive(String(e.data));
        } catch (err) {
          console.error("[useWS] onmessage parse error:", err);
        }
      };

      // Release before retrying, even when the native close event is late
      // or the page unmounts. Only the owner can settle shared sends.
      const release = () => {
        if (socket !== connection) return false;
        socket = null;
        releaseConnection = undefined;
        recovery = undefined;
        attemptAbort.abort();
        clearTimeout(wakeCheck);
        clearTimeout(historyDeadline);
        clearTimeout(externalRefresh);
        externalRefresh = undefined;
        cancelPendingFrameDrain();
        connectionRecovery.dispose();
        disposeSessionLoads(connection);
        disposeConversationListReads(connection);
        disposeWsRequests(connection);
        reader.clear();
        if (runtimeState.ws !== connection) return false;
        setSocket(null);
        socketClosed();
        flushTextFrames();
        clearSessionByMsgId();
        clearAdmissionObservations();
        forgetWorkerCapabilities();
        settleSendsOnDisconnect();
        invalidateChannelAccountsCache();
        for (const [sid, snap] of drainAllChannelRollbacks() ?? []) {
          applyConversationChannelState(sid, snap, { refresh: true });
        }
        if (stopped) pushStatusBadge();
        else if (isDesktopApp()) markReconnecting();
        else updateStatus("disconnected");
        window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: false } }));
        return true;
      };
      releaseConnection = release;
      socket.onclose = () => {
        if (release() && !stopped) reconnectTimer = setTimeout(connect, 2000);
      };
      socket.onerror = () => connection.close();
    }

    async function start(): Promise<void> {
      try {
        await waitForOwnerAuthBootstrap();
      } catch {
        return;
      }
      if (stopped) return;
      initChatPage();
      // Desktop, Web, and Mobile show the cached active list until the server responds.
      const kept = cachedSessionList<never>();
      if (kept && Object.keys(runtimeState.conversations).length === 0) {
        handleSessionsList(kept, { from_cache: true });
      } else if (!kept) {
        void restoreCachedSessionList<never>().then((rows) => {
          if (
            !stopped
            && rows
            && Object.keys(runtimeState.conversations).length === 0
            && !useSessionStore.getState().sessionsListed
          ) {
            handleSessionsList(rows, { from_cache: true });
          }
        });
      }
      connect();
    }
    start();

    const keepalive = setInterval(() => {
      if (owns(socket) && socket.readyState === WebSocket.OPEN) socket.send("ping");
    }, 30000);

    // A phone suspends the page in the background and the socket dies
    // without a close, so coming back would wait for the next keepalive.
    // On return (and when the app finds another address) a socket that is
    // not open reconnects at once, and an open one must answer a ping
    // within `probeWait` or is closed and replaced.
    // A dead connection's close can take a minute to report: its close
    // handling runs now, and the next socket opens at once.
    const drop = (dead: WebSocket) => {
      if (!owns(dead) || !releaseConnection?.()) return;
      // A native close may be delayed. Notify other listeners now, unless
      // the transport already did so synchronously.
      let notified = false;
      dead.addEventListener("close", () => { notified = true; }, { once: true });
      try { dead.close(); } catch { /* already closed */ }
      if (!notified) dead.dispatchEvent(new CloseEvent("close"));
      connect();
    };
    // The operating system reports a dead peer on this computer as a close,
    // so silence there means a busy worker, not a dead link.
    const probeWait = () => !mobileBridge() && isLoopbackHost(location.hostname) ? 25_000 : 2000;
    let probe: { socket: WebSocket; sent: number } | undefined;
    const wake = () => {
      if (stopped || document.visibilityState === "hidden") return;
      const mobile = mobileBridge();
      const moved = !!(mobile && socket && socket.url !== mobile.socket.url);
      if (!socket || socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
        if (socket && !releaseConnection?.()) return;
        if (reconnectTimer) clearTimeout(reconnectTimer);
        reconnectTimer = null;
        connect();
        return;
      }
      if (socket.readyState !== WebSocket.OPEN && !moved) return;
      const probed = socket;
      if (moved) {
        drop(probed);
        return;
      }
      const sent = Date.now();
      try { probed.send("ping"); } catch { /* closing already */ }
      const wait = probeWait();
      // The long wait keeps its first deadline: returning again within it
      // would otherwise postpone the replacement of a silent socket each time.
      if (wait > 2000 && probe?.socket === probed && heardAt < probe.sent) return;
      probe = { socket: probed, sent };
      clearTimeout(wakeCheck);
      wakeCheck = setTimeout(() => {
        if (socket === probed && heardAt < sent) drop(probed);
      }, wait);
    };
    document.addEventListener?.("visibilitychange", wake);
    window.addEventListener?.("online", wake);
    window.addEventListener?.("openprogram-mobile-address", wake);
    window.addEventListener?.("op:ws-reconnect-now", wake);
    window.addEventListener?.("pagehide", returnSendsOnPageHide);

    return dispose;

    function dispose() {
      if (stopped) return;
      stopped = true;
      if (disposeOwner === dispose) disposeOwner = undefined;
      connectionAbort?.abort();
      if (reconnectTimer) clearTimeout(reconnectTimer);
      clearInterval(keepalive);
      document.removeEventListener?.("visibilitychange", wake);
      window.removeEventListener?.("online", wake);
      window.removeEventListener?.("openprogram-mobile-address", wake);
      window.removeEventListener?.("op:ws-reconnect-now", wake);
      window.removeEventListener?.("pagehide", returnSendsOnPageHide);
      const connection = socket;
      releaseConnection?.();
      connection?.close();
    }

  }, []);
}
