"use client";

import { sendStops, stopUnderway } from "@/lib/chat/run/stop-records";
import { traceThemeEvent } from "@/lib/prefs/appearance/theme-pref";
import { surfaceOriginForChat } from "@/lib/desktop/desktop-bridge";
import { getSocket } from "@/lib/net/ws/socket";
import { setWelcomeVisible } from "@/lib/runtime-bridge/helpers";
import { setRunning } from "@/lib/chat/run/run-slot";
import { useSessionStore } from "@/lib/session-store";
import {
  registerChatSender,
  selectedSendBranch,
  rememberSendSettings,
  type SendArgs,
} from "@/lib/chat/send/send-queue";
import { hasObservedExecution, watchAdmission } from "@/lib/chat/send/chat-admission";
import { unconfirmedSend } from "@/lib/net/ws/unacked-sends";
import { appendLocalUserTurn } from "@/lib/net/ws/chat-stream";
import { defaultScrollerKey, noteTakeLatest } from "@/lib/chat/history/chat-scroll";
import {
  draftChannelChoiceFor,
  draftChannelChoiceHost,
} from "@/lib/runtime-bridge/actions/draft-channel-choice";
import {
  clearPendingUserText,
  getPendingUserRequestId,
  setPendingFirstAck,
  clearPendingFirstAck,
  setPendingUserText,
} from "@/lib/chat/send/pending-user-text";
import { applicationNote } from "@/lib/chat/send/application-notes";
import { isPrivateChat } from "@/lib/chat/private-chats";

/**
 * Writes one message of the send queue (lib/chat/send/send-queue.ts) to the
 * socket as a `chat` frame.
 *
 * Every frame says `wait`: a Worker whose branch is busy then keeps the
 * message and starts it later, or gives it to the running turn (`now`). The
 * bubble is drawn at once only when the message can start now on the branch
 * shown; one that will wait shows in the queue card.
 *
 * The answer finds the message through `lib/chat/send/pending-user-text` (also
 * read by `lib/net/ws/chat-stream.ts` and `lib/net/ws/frames/chat.ts`).
 */

/** One inline binary attachment delivered alongside the user message.
 *  ``data`` is raw base64 (no ``data:image/...;base64,`` prefix) so the
 *  WS payload matches what ``TurnRequest.attachments`` expects on the
 *  Python side (see ``openprogram/runtime/conversation/turn_runtime.py``). */
export interface ChatAttachment {
  /** "image" → inlined as an ImageContent block for the model;
   *  "document" → saved to the session workdir by the backend so the
   *  agent's file tools can read it (the path is injected into the
   *  message text). */
  type: "image" | "document";
  data: string;
  media_type: string;
  filename?: string;
  /** Internal provenance used by the web backend's path-marker rewrite. */
  source_path?: string;
}

/** The controls a message carries. A conversation the server has stores
 *  each control on its branch the moment it is changed, so its messages
 *  carry none: the branch decides, and an unchanged control never pins
 *  the Agent's value onto it. A draft carries only the controls the person
 *  changed in it (``draftTouched``); the rest follow the Agent. */
export function sentControls(
  sessionId: string | null | undefined,
  draft: { draftTouched?: string[] } | undefined,
  controls: { thinking: string; webSearchEnabled: boolean },
): Record<string, unknown> {
  const existing = Boolean(sessionId && useSessionStore.getState().conversations?.[sessionId]);
  if (existing) return {};
  const touched = new Set(draft?.draftTouched ?? []);
  return {
    ...(touched.has("thinking") ? { thinking_effort: controls.thinking } : {}),
    ...(touched.has("webSearch") ? { web_search: controls.webSearchEnabled } : {}),
  };
}

const PERMISSION_MODES: readonly unknown[] = ["ask", "acceptEdits", "plan", "auto", "bypass"];

/** What a message is sent with besides its own content: the settings of the
 *  conversation's composer, and what only its first message carries. */
function turnSettings({ sessionId, shown, thinking, webSearchEnabled, serviceTier }: {
  sessionId: string; shown: boolean; thinking: string; webSearchEnabled: boolean; serviceTier?: string;
}): Record<string, unknown> {
  // Project picked on a not-yet-created chat: ride the first message so
  // the backend can create the session repo INSIDE the project directory
  // (the post-ack set_session_project arrives after the repo already
  // exists at the home root, too late to relocate it). Not consumed
  // here — wsHandleChatAck still sends set_session_project as the
  // idempotent meta/reverse-index bind and clears the pending entry.
  const pendingProjectId = useSessionStore.getState().pendingProjectsByChat[sessionId];

  // The composer's settings are those of the branch shown; a message for
  // another branch runs with that one's own.
  const draftSettings = shown ? useSessionStore.getState().composerSettingsBySession[sessionId] : undefined;
  const storedMode = draftSettings?.permission_mode;
  const permissionMode = PERMISSION_MODES.includes(storedMode) ? storedMode : "inherit";

  const settings: Record<string, unknown> = {
    ...sentControls(sessionId, draftSettings, { thinking, webSearchEnabled }),
    permission_mode: permissionMode,
  };
  const invocation = draftSettings?.agentInvocation;
  if (invocation) {
    settings.agent_id = invocation.agentId;
    if (invocation.trial) {
      settings.agent_trial = true;
      settings.agent_config = invocation.config;
    }
    if (invocation.model || invocation.thinkingEffort !== undefined) {
      settings.agent_overrides = {
        ...(invocation.model ? { model: invocation.model } : {}),
        ...(invocation.thinkingEffort !== undefined ? { thinking_effort: invocation.thinkingEffort } : {}),
      };
    }
  }
  const sandbox = draftSettings?.sandbox;
  if (typeof sandbox === "boolean") {
    settings.sandbox_enabled = sandbox;
  }
  // A draft's collections; a stored conversation has them on its branch.
  if (draftSettings?.knowledge && !useSessionStore.getState().conversations[sessionId]) {
    settings.knowledge = draftSettings.knowledge;
  }
  // Read by the server with the message that makes the conversation.
  if (isPrivateChat(sessionId)) settings.private = true;
  const surface = surfaceOriginForChat(sessionId);
  if (surface) settings.surface = surface;
  if (serviceTier) {
    settings.service_tier = serviceTier;
  }
  if (pendingProjectId) {
    settings.project_id = pendingProjectId;
  }
  // Additional working directories picked before the session exists ride
  // the chat frame (backend persists them via save_session_run_config on
  // session create). Harmless on existing sessions — same list the
  // backend has. Keyed by the same chat key as pendingProjects:
  // drafts use their local_* key, which the backend adopts as the id.
  const additionalWorkingDirs = useSessionStore.getState().additionalWorkingDirsBySession[sessionId];
  if (additionalWorkingDirs != null) {
    settings.additional_working_dirs = additionalWorkingDirs;
  }
  const note = applicationNote(sessionId);
  if (note) settings.application_note = note;
  // First message of a brand-new conversation: attach the channel
  // choice from the welcome-screen picker, if any. Ignored by the
  // backend for existing convs.
  const channelChoice = draftChannelChoiceFor(draftChannelChoiceHost, sessionId);
  const pendingFirstTurn = sessionId !== useSessionStore.getState().currentSessionId;
  if (pendingFirstTurn && channelChoice?.channel) {
    settings.channel = channelChoice.channel;
    settings.account_id = channelChoice.account_id || "";
  }
  return settings;
}

/**
 * Write a `chat` turn to the WebSocket. Returns `true` if the socket
 * was open and the payload was sent; `false` otherwise (the message
 * stays in the queue).
 */
export function sendChatMessage({
  branchId,
  text,
  textElements,
  sessionId,
  thinking,
  webSearchEnabled,
  serviceTier,
  attachments,
  recording,
  background = false,
  command = false,
  compare,
  now = false,
  requestId,
  repeated,
  sentWith,
  onSettings,
  onAck,
  onReject,
}: SendArgs): boolean {
  const ws = getSocket();
  if (!ws || ws.readyState !== WebSocket.OPEN) return false;
  // Another branch may have been selected since the message was written: it
  // goes to its own, and nothing of it is drawn here.
  const shown = branchId === selectedSendBranch(sessionId);
  // `background` captures the submitting pane, not the focus at send time.
  const ownsFocusedShell = () => {
    const focused = useSessionStore.getState();
    return shown && !background && sessionId === (
      focused.activeChatKey ?? focused.currentSessionId ?? null
    );
  };
  const starts = shown && !useSessionStore.getState().runningTasks[sessionId] && !stopUnderway(sessionId);
  const bubble = starts && !command;
  const messageId = bubble ? `pending_${crypto.randomUUID()}` : undefined;
  const sentAt = Date.now();
  // Before the write: the answer finds the message by this.
  setPendingUserText(sessionId, text, sentAt, { onAck, onReject, messageId, requestId, branchId });
  if (sessionId.startsWith("local_")) setPendingFirstAck(sessionId);
  const rollback = () => {
    if (getPendingUserRequestId(sessionId) !== requestId) return;
    clearPendingUserText(sessionId);
    clearPendingFirstAck(sessionId);
  };

  // Hide the welcome panel right away — before the ack round-trip.
  // Skipped for background sends: the welcome panel belongs to the
  // focused chat shell, not to the peer session being written to.
  if (ownsFocusedShell()) setWelcomeVisible(false, true);

  // Exact registered `name(...)` input is intercepted by useChatSubmit and
  // never reaches this chat bridge. The removed legacy `run ...` syntax is
  // ordinary chat text; there is no execution override here.
  // A repeat goes with what the first write had, whatever was chosen since.
  const settings = sentWith ?? turnSettings({ sessionId, shown, thinking, webSearchEnabled, serviceTier });
  if (!sentWith) onSettings?.(settings);
  const payload: Record<string, unknown> = {
    action: "chat",
    text,
    ...(textElements?.length ? { text_elements: textElements } : {}),
    session_id: sessionId,
    client_request_id: requestId,
    expected_branch_id: branchId,
    wait: true,
    ...(now ? { now: true } : {}),
    ...settings,
  };
  if (recording) payload.recording = recording;
  if (compare) payload.compare = compare;
  if (attachments && attachments.length > 0) {
    // Backend (websocket_actions/chat/turn.py) reads ``attachments`` and dispatcher
    // (TurnRequest.attachments) folds them into the user message as
    // ImageContent blocks. Strip any data-URL prefix the caller might
    // have left behind — backend expects pure base64.
    payload.attachments = attachments.map((a) => ({
      type: a.type,
      data: a.data.replace(/^data:[^;]+;base64,/, ""),
      media_type: a.media_type,
      ...(a.filename ? { filename: a.filename } : {}),
      ...(a.source_path ? { source_path: a.source_path } : {}),
    }));
  }
  /** One write of the message; each has a `request_id` of its own. */
  const transmit = (): string => {
    const transport = crypto.randomUUID();
    ws.send(JSON.stringify({ ...payload, request_id: transport }));
    return transport;
  };
  let transport: string;
  try {
    transport = transmit();
    if (ws.readyState !== WebSocket.OPEN) {
      rollback();
      return false;
    }
  } catch (error) {
    rollback();
    console.error("[sendChatMessage] WebSocket send failed:", error);
    return false;
  }
  rememberSendSettings(sessionId, requestId, branchId, { thinking, webSearchEnabled, serviceTier, background });
  traceThemeEvent("message-send");
  const acceptedAt = Date.now();
  setPendingUserText(sessionId, text, acceptedAt);
  if (messageId) {
    appendLocalUserTurn(sessionId, messageId, text, undefined, acceptedAt, "pending", textElements, requestId);
  }
  if (starts) {
    noteTakeLatest({
      sessionId,
      scrollerKey: defaultScrollerKey(sessionId, background),
      turnSeed: messageId ?? `cmd:${requestId}`,
      reason: "send",
    });
  }
  watchAdmission(sessionId, requestId, transport, () => {
    if (getPendingUserRequestId(sessionId) !== requestId
      || getSocket() !== ws || ws.readyState !== WebSocket.OPEN
      || sendStops[sessionId] || hasObservedExecution(sessionId, requestId)) return;
    try {
      return transmit();
    } catch {
      unconfirmedSend(sessionId, requestId);
    }
  }, () => unconfirmedSend(sessionId, requestId), repeated);
  // Close the gap to the answer: the composer shows Stop at once, and what is
  // typed next is a message during a run. 占位只在槽位为空时写入：覆盖会丢掉
  // 正在运行的回合的 execution_id，之后停止发不出 execution.cancel。
  if (starts) {
    useSessionStore.getState().setRunningTaskFor(sessionId, {
      session_id: sessionId,
      msg_id: "",
      client_request_id: requestId,
      ...(branchId ? { branch_id: branchId } : {}),
      started_at: acceptedAt / 1000,
    });
  }
  // `setRunning` is the focused shell's global run flag (drives its send/stop
  // button). A background turn must not flip it — the focused chat isn't the
  // one running. Per-session run state still lands via the store's
  // `setRunningTaskFor` on chat_ack, which is what the peer pane reads.
  // `setRunning` writes the task of the current conversation, which can lag
  // the shown chat for a moment; the keyed task above is enough until both
  // agree, and must never create a task in another chat.
  const current = useSessionStore.getState().currentSessionId;
  if (starts && ownsFocusedShell() && (!current || current === sessionId)) setRunning(true);
  return true;
}

// The send queue drains through this exact function; registering the
// reference here (rather than importing it there) keeps the store free
// of a dependency on the composer tree.
registerChatSender(sendChatMessage);
