/**
 * Provisional sends: a chat turn from a draft (local_* key) or a session,
 * from the moment the socket accepts it until the backend's chat_ack.
 *
 * Drives the real send-chat-message, pending-user-text, chat-stream,
 * chat-handlers and session store over a fake socket. The tests share one
 * store and run in order.
 */
import assert from "node:assert/strict";
import { after, describe, test } from "node:test";

import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  transpileTs: true,
  // A React dialog lib modules only reach through confirmAction.
  stubs: {
    "@/components/ui/confirm-dialog": "export const confirmAction = async () => true;"
      + " export const ConfirmDialog = () => null; export const ConfirmDialogHost = () => null;",
  },
});
installDom({ pathname: "/chat" });
// The app's socket, as the WebSocket hook opens it (see "socket routing").
class FakeWebSocket extends window.EventTarget {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  static instances = [];
  readyState = 0;
  frames = [];
  constructor(url) { super(); this.url = url; FakeWebSocket.instances.push(this); }
  /** The hook's keepalive is the bare word "ping", no frame. */
  send(raw) { if (raw !== "ping") this.frames.push(JSON.parse(raw)); }
  close() {
    this.readyState = WebSocket.CLOSED;
    const event = new Event("close");
    this.onclose?.(event);
    this.dispatchEvent(event);
  }
  receive(frame) {
    const event = Object.assign(new Event("message"), { data: JSON.stringify(frame) });
    this.onmessage?.(event);
    this.dispatchEvent(event);
  }
}
globalThis.WebSocket = FakeWebSocket;
globalThis.fetch = async () => new Response(null, { status: 204 });

const sent = [];
const { runtimeState, setSocket: publishSocket } = await import("../../../lib/runtime-bridge/state.ts");
const { disposeConversationListReads } = await import("../../../lib/runtime-bridge/session/conversations.ts");
const setSocket = socket => {
  // These direct send fixtures have no mounted transport to close a pending branch read.
  if (runtimeState.ws) disposeConversationListReads(runtimeState.ws);
  publishSocket(socket);
};
const openSocket = () => setSocket({ readyState: 1, send: (payload) => sent.push(JSON.parse(payload)) });
openSocket();
runtimeState.currentSessionId = null;

const { sendChatMessage } = await import("../../../components/chat/composer/submit/send-chat-message.ts");
const pendingUserText = await import("../../../lib/chat/send/pending-user-text.ts");
const { selectRow, useSessionStore } = await import("../../../lib/session-store/index.ts");
const { transcriptRows } = await import("../../_support/transcript-rows.mjs");
const { applyChatWsMessage } = await import("../../../lib/net/ws/chat-stream.ts");
const { settleSendAnswer } = await import("../../../lib/net/ws/use-ws.ts");
const { useSendQueue, releaseStopHold, stopPending } = await import("../../../lib/chat/send/send-queue.ts");
const chatHandlers = await import("../../../lib/runtime-bridge/session/chat-handlers.ts");
const channelDrafts = await import("../../../lib/runtime-bridge/actions/draft-channel-choice.ts");
const target = await import("../../../components/chat/composer/modes/fn-form/session-target.ts");
const attachmentDb = await import("../../../components/chat/composer/attach/attach-idb.ts");
const { stopSession } = await import("../../../components/chat/composer/submit/use-chat-submit.ts");

const store = () => useSessionStore.getState();
const transcript = transcriptRows(useSessionStore, selectRow);
/** The row with this id in whichever view holds it. */
const message = (id) => {
  for (const view of Object.keys(store().rowsByView)) {
    const row = selectRow(view, id)(store());
    if (row) return row;
  }
  return undefined;
};
const provisional = "local_duplicate_send";
const send = (text) => sendChatMessage({ text, sessionId: provisional, thinking: "medium", webSearchEnabled: false });
const forget = (sid) => {
  pendingUserText.clearPendingUserText(sid);
  pendingUserText.clearPendingFirstAck(sid);
};
const quietly = (fn) => {
  const original = console.error;
  const logged = [];
  console.error = (...args) => logged.push(args);
  try { return [fn(), logged]; } finally { console.error = original; }
};

describe("first ACK of a draft", () => {
  test("a duplicate submit before the first ACK is handled locally and keeps the first text", () => {
    assert.equal(send("first"), true);
    assert.equal(send("second"), true, "a duplicate UI submit is handled locally");
    assert.equal(sent.length, 1, "only one provisional turn may wait for its first ACK");
    assert.equal(pendingUserText.getPendingUserText(provisional), "first");
    assert.ok(store().runningTasks[provisional], "the provisional chat key becomes running immediately");
    assert.ok(Number.isFinite(pendingUserText.getPendingUserTimestamp(provisional)),
      "a successful send captures the user-message timestamp immediately");
  });

  test("an operation_error for a chat releases the send lock without running ACK cleanup", () => {
    const sid = "local_operation-error-chat";
    let cleanups = 0;
    assert.equal(sendChatMessage({
      text: "retry after operation error", sessionId: sid, thinking: "medium", webSearchEnabled: false,
      hasAttachments: true, onAck: () => { cleanups += 1; },
    }), true);
    assert.ok(store().runningTasks[sid]);
    assert.equal(settleSendAnswer({ type: "operation_error", data: { action: "chat", session_id: sid, code: "handler_error",
      request_id: sent.at(-1).request_id } }), true);
    assert.equal(cleanups, 0, "operation_error cannot run ACK cleanup");
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(sendChatMessage({
      text: "retry after operation error", sessionId: sid, thinking: "medium", webSearchEnabled: false, hasAttachments: true,
    }), true, "the rejected chat draft can be sent again");
    forget(sid);
  });

  test("the live user bubble carries the original send time", () => {
    const sentAt = pendingUserText.getPendingUserTimestamp(provisional);
    applyChatWsMessage({ type: "chat_ack", data: { session_id: provisional, msg_id: "sent-user-1", text: "first" } });
    assert.equal(message("sent-user-1").timestamp, sentAt);
  });
});

describe("ACK boundary", () => {
  test("a resized image keeps its original bytes, and cleanup runs once at chat_ack, not on socket write", () => {
    const sid = "local_ack-boundary";
    let cleanups = 0;
    const image = {
      type: "image", data: "aW1hZ2U=", media_type: "image/png",
      original_data: "b3JpZ2luYWw=", original_media_type: "image/jpeg",
    };
    assert.equal(sendChatMessage({
      text: "caption with image", sessionId: sid, attachments: [image],
      thinking: "medium", webSearchEnabled: false, onAck: () => { cleanups += 1; },
    }), true);
    assert.deepEqual(sent.at(-1).attachments[0], image);
    assert.equal(cleanups, 0, "socket write success cannot run ACK cleanup");
    assert.equal(pendingUserText.pendingUserHasAttachments(sid), true);
    applyChatWsMessage({ type: "chat_ack", data: { session_id: sid, msg_id: "accepted-attachment", text: "caption with image" } });
    assert.equal(cleanups, 1, "backend chat_ack runs the captured cleanup once");
    forget(sid);
  });

  test("a definitive rejection keeps the draft but releases the duplicate-submit lock", () => {
    const sid = "local_rejected-attachment";
    let cleanups = 0;
    assert.equal(sendChatMessage({
      text: "caption with rejected image", sessionId: sid,
      attachments: [{ type: "image", data: "aW1hZ2U=", media_type: "image/png" }],
      thinking: "medium", webSearchEnabled: false, hasAttachments: true, onAck: () => { cleanups += 1; },
    }), true);
    applyChatWsMessage({
      type: "chat_response",
      data: { type: "error", session_id: sid, msg_id: "rejected-attachment", reason: "rejected" },
    });
    assert.equal(cleanups, 0);
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
    forget(sid);
  });

  test("run_active is not an ACK and never requeues an attachment turn as plain text", async () => {
    const sid = "local_run-active-attachment";
    let cleanups = 0;
    // A native path-only document has no inline payload but is still an attachment turn.
    assert.equal(sendChatMessage({
      text: "retry this image", sessionId: sid, thinking: "medium", webSearchEnabled: false,
      hasAttachments: true, onAck: () => { cleanups += 1; },
    }), true);
    applyChatWsMessage({
      type: "chat_response",
      data: { type: "error", session_id: sid, client_request_id: pendingUserText.getPendingUserRequestId(sid),
        msg_id: "run-active-attachment", code: "run_active", retry_query: "retry this image" },
    });
    await Promise.resolve();
    assert.equal(cleanups, 0);
    assert.equal(useSendQueue.getState().queues[sid], undefined);
    // Later tests count from the first provisional send.
    sent.length = 1;
  });
});

describe("message timestamps", () => {
  test("every live message appended to the store gets a timestamp", () => {
    transcript.localRow("timestamp-system", { id: "system-without-explicit-time", role: "system", rowKind: "system_event", content: "transient notice", status: "done" });
    assert.ok(Number.isFinite(message("system-without-explicit-time").timestamp));
  });

  test("history keeps persisted times and gives legacy rows the load time, not their index", () => {
    const persisted = 1_700_000_000;
    const loadTime = 1_700_000_009_000;
    const realNow = Date.now;
    Date.now = () => loadTime;
    try {
      transcript.replaceRows("timestamp-history", [
        { id: "history-authoritative-time", role: "assistant", content: "persisted", status: "done", timestamp: persisted },
        { id: "history-missing-time", role: "user", content: "legacy", status: "done" },
        { id: "history-second-missing-time", role: "assistant", content: "legacy reply", status: "done" },
      ]);
    } finally {
      Date.now = realNow;
    }
    assert.equal(message("history-authoritative-time").timestamp, persisted);
    assert.equal(message("history-missing-time").timestamp, loadTime);
    assert.equal(message("history-second-missing-time").timestamp, loadTime);
  });

  test("mid-run hydration prefers a persisted time, else keeps the live start time", () => {
    const persisted = 1_700_000_000;
    transcript.putRow("timestamp-hydrate", { id: "live-placeholder", role: "assistant", content: "", status: "streaming", timestamp: 1_111 });
    transcript.replaceRows("timestamp-hydrate", [
      { id: "live-placeholder", role: "assistant", content: "", status: "running", timestamp: persisted },
    ]);
    assert.equal(message("live-placeholder").timestamp, persisted);

    transcript.putRow("timestamp-hydrate-missing", {
      id: "live-placeholder-without-persisted-time", role: "assistant", content: "", status: "streaming", timestamp: 2_222,
    });
    transcript.replaceRows("timestamp-hydrate-missing", [
      { id: "unrelated-before-placeholder", role: "user", content: "older", status: "done" },
      { id: "live-placeholder-without-persisted-time", role: "assistant", content: "", status: "running" },
    ]);
    assert.equal(message("live-placeholder-without-persisted-time").timestamp, 2_222);
  });

  test("nested runtime and attach rows inherit their parent's time", () => {
    const persisted = 1_700_000_000;
    transcript.replaceRows("timestamp-nested", [{
      id: "parent-with-nested-rows", role: "assistant", content: "parent", status: "done", timestamp: persisted,
      runtimeChildren: [{ id: "nested-runtime", role: "assistant", content: "", status: "running" }],
      attachCards: [{ id: "nested-attach", role: "assistant", content: "", status: "running" }],
    }]);
    const parent = message("parent-with-nested-rows");
    assert.equal(parent.runtimeChildren[0].timestamp, persisted);
    assert.equal(parent.attachCards[0].timestamp, persisted);
  });

});

describe("failed and local sends", () => {
  test("a local command response releases the reservation so the draft can send again", () => {
    store().setCurrentDraft(provisional);
    chatHandlers.handleChatResponse({ type: "local_command", session_id: provisional, content: "local output" });
    assert.equal(pendingUserText.hasPendingFirstAck(provisional), false);
    assert.equal(pendingUserText.getPendingUserText(provisional), undefined);
    assert.equal(store().runningTasks[provisional], undefined);
    assert.equal(runtimeState.isRunning, false);
    assert.equal(send("after local command"), true);
    assert.equal(sent.filter((frame) => frame.action === "chat").length, 2, "a local command response allows the next send");
    chatHandlers.handleChatResponse({ type: "local_command", session_id: provisional, content: "second local output" });
  });

  test("a command that only answers leaves its reply line in the draft and no user bubble", () => {
    const sid = "local_reply_only";
    store().setCurrentDraft(sid);
    assert.equal(sendChatMessage({ text: "/goal status", sessionId: sid, thinking: "medium", webSearchEnabled: false, bubble: false }), true);
    const users = () => (store().messageOrder[sid] ?? []).map(message).filter((row) => row?.role === "user");
    assert.deepEqual(users(), [], "no bubble while the server decides");
    chatHandlers.handleChatResponse({ type: "local_command", session_id: sid, content: "No goal set." });
    assert.deepEqual(users(), []);
    const rows = (store().messageOrder[sid] ?? []).map(message);
    assert.deepEqual(rows.map((row) => [row.rowKind, row.content]), [["system_text", "No goal set."]]);
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
  });

  test("a bubble drawn for a command that turned out to only answer is removed", () => {
    const sid = "local_reply_typed";
    store().setCurrentDraft(sid);
    sendChatMessage({ text: "/goal status", sessionId: sid, thinking: "medium", webSearchEnabled: false });
    assert.equal((store().messageOrder[sid] ?? []).length, 1);
    chatHandlers.handleChatResponse({ type: "local_command", session_id: sid, content: "No goal set." });
    assert.deepEqual((store().messageOrder[sid] ?? []).map(message).map((row) => row.role), ["system"]);
  });

  test("a throwing socket write returns false, logs the error and releases the provisional turn", () => {
    const sid = "local_send-throws";
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "optimistic", started_at: Date.now() / 1000 });
    const failure = new Error("socket closed during send");
    setSocket({ readyState: 1, send: () => { throw failure; } });
    const [result, logged] = quietly(() => sendChatMessage({ text: "retry me", sessionId: sid, thinking: "medium", webSearchEnabled: false }));
    assert.equal(result, false, "send failure is reported through false, not thrown");
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
    assert.equal(pendingUserText.getPendingUserText(sid), undefined);
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(logged.at(-1)?.at(-1), failure, "the caught exception stays observable");
  });

  test("a failed send restores the previous pending text and timestamp", () => {
    const sid = "existing-pending-send";
    pendingUserText.setPendingUserText(sid, "older pending", 777);
    setSocket({ readyState: 1, send: () => { throw new Error("closed"); } });
    const [result] = quietly(() => sendChatMessage({ text: "new send that fails", sessionId: sid, thinking: "medium", webSearchEnabled: false }));
    assert.equal(result, false);
    assert.equal(pendingUserText.getPendingUserText(sid), "older pending");
    assert.equal(pendingUserText.getPendingUserTimestamp(sid), 777);
    pendingUserText.clearPendingUserText(sid);
  });

  test("a socket that closes during the write counts as not sent", () => {
    const sid = "local_send-closes";
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "optimistic", started_at: Date.now() / 1000 });
    setSocket({ readyState: 1, send() { this.readyState = 3; } });
    assert.equal(sendChatMessage({ text: "retry after close", sessionId: sid, thinking: "medium", webSearchEnabled: false }), false);
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
    assert.equal(pendingUserText.getPendingUserText(sid), undefined);
    assert.equal(store().runningTasks[sid], undefined);
    openSocket();
  });

  test("the user timestamp and the optimistic run share the time the socket accepted the send", () => {
    const sid = "timestamp-send-success";
    const realNow = Date.now;
    let clock = 1_000;
    Date.now = () => clock;
    setSocket({ readyState: 1, send: (payload) => { sent.push(JSON.parse(payload)); clock = 5_000; } });
    try {
      assert.equal(sendChatMessage({ text: "accepted now", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
    } finally {
      Date.now = realNow;
    }
    assert.equal(pendingUserText.getPendingUserTimestamp(sid), 5_000);
    assert.equal(store().runningTasks[sid].started_at, 5);
    pendingUserText.clearPendingUserText(sid);
    store().setRunningTaskFor(sid, null);
    openSocket();
  });
});

describe("channel choice", () => {
  test("a draft send keeps its captured channel after another real session activates", t => {
    const sid = "local_channel-owner";
    const previous = runtimeState.currentSessionId;
    const host = channelDrafts.draftChannelChoiceHost;
    const choices = host.__pendingChannelChoices;
    t.after(() => {
      forget(sid);
      store().setRunningTaskFor(sid, null, "always");
      host.__pendingChannelChoices = choices;
      runtimeState.currentSessionId = previous;
    });
    runtimeState.currentSessionId = "real-session-b";
    host.__pendingChannelChoices = { ...choices, [sid]: { channel: "wechat", account_id: "work" } };
    assert.equal(sendChatMessage({ text: "channel owner", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
    assert.equal(sent.at(-1).channel, "wechat");
    assert.equal(sent.at(-1).account_id, "work");
  });

  test("ACK cleanup clears the keyed choice and only the compatibility choice the draft owns", () => {
    const acknowledged = {};
    channelDrafts.setDraftChannelChoice(acknowledged, "local_channel-owner", { channel: "wechat", account_id: "work" });
    channelDrafts.dropDraftChannelChoice(acknowledged, "local_channel-owner");
    assert.equal(channelDrafts.draftChannelChoiceFor(acknowledged, "local_channel-owner"), null);
    assert.equal(acknowledged._pendingChannelChoice, null);

    const legacy = { _pendingChannelChoice: { channel: "slack", account_id: "team" } };
    channelDrafts.dropDraftChannelChoice(legacy, "local_channel-owner", true);
    assert.equal(legacy._pendingChannelChoice, null, "an active legacy first-turn ACK clears the unkeyed choice");

    const background = {};
    channelDrafts.setDraftChannelChoice(background, "local_background-a", { channel: "wechat", account_id: "a" });
    channelDrafts.switchDraftChannelChoice(background, "local_background-a", "local_active-b");
    channelDrafts.setDraftChannelChoice(background, "local_active-b", { channel: "slack", account_id: "b" });
    channelDrafts.dropDraftChannelChoice(background, "local_background-a", false);
    assert.deepEqual(background._pendingChannelChoice, { channel: "slack", account_id: "b" },
      "a background ACK does not clear another draft's global choice");

    const other = {};
    channelDrafts.setDraftChannelChoice(other, "local_ack-owner", { channel: "wechat", account_id: "owner" });
    other._pendingChannelChoice = { channel: "slack", account_id: "other" };
    channelDrafts.dropDraftChannelChoice(other, "local_ack-owner", true);
    assert.deepEqual(other._pendingChannelChoice, { channel: "slack", account_id: "other" },
      "an active ACK does not clear a compatibility choice owned by another draft");
  });

  test("chat_ack consumes the channel choice its first payload carried", () => {
    const sid = "local_ack-consumes-channel";
    channelDrafts.setDraftChannelChoice(channelDrafts.draftChannelChoiceHost, sid, { channel: "wechat", account_id: "w" });
    chatHandlers.wsHandleChatAck({ session_id: sid, msg_id: "ack-channel" });
    assert.equal(channelDrafts.draftChannelChoiceFor(channelDrafts.draftChannelChoiceHost, sid), null);
    store().setRunningTaskFor(sid, null, "always");
  });
});

describe("function-form target", () => {
  test("a function form targets the draft key, or the real session", () => {
    assert.equal(target.resolveFnFormSessionId(null, provisional), provisional);
    assert.equal(target.resolveFnFormSessionId("real", "real"), "real");
  });

  test("a failed dispatch clears the legacy running flag only when it still owns the visible chat", () => {
    assert.equal(target.shouldClearLegacyRunning(provisional, "local_other", null), false);
    assert.equal(target.shouldClearLegacyRunning("real-a", "real-b", "real-b"), false);
    assert.equal(target.shouldClearLegacyRunning(provisional, provisional, null), true);
  });
});

describe("closed draft attachments", () => {
  test("closing a draft notifies the live cache and blocks a late IndexedDB write", async () => {
    let notified = null;
    const unsubscribe = attachmentDb.onAttachmentOwnerClosed((owner) => { notified = owner; });
    attachmentDb.markAttachmentOwnerClosed("local_closed-attachments");
    unsubscribe();
    assert.equal(notified, "local_closed-attachments");
    assert.equal(attachmentDb.attachmentOwnerIsClosed("local_closed-attachments"), true);
    let opens = 0;
    window.indexedDB = { open: () => { opens++; throw new Error("closed owner must not open IndexedDB"); } };
    await attachmentDb.saveAttachments("local_closed-attachments", { images: [], docs: [] });
    assert.equal(opens, 0, "a FileReader completion after draft close does not persist its owner");
  });
});

describe("per-session composer settings", () => {
  test("patching a background session's settings never touches the focused one", () => {
    store().setCurrentDraft("focused_chat");
    store().setComposerSettings({ thinking: "high" });
    store().setComposerSettings({ webSearch: false }, "background_chat");
    const settings = store().composerSettingsBySession;
    assert.equal(settings.focused_chat.thinking, "high");
    assert.equal(settings.focused_chat.webSearch, true);
    assert.equal(settings.background_chat.thinking, "", "a background session does not inherit the focused settings");
  });

  test("a send carries the draft's extra working directories only when they were set", () => {
    const frames = [];
    setSocket({ readyState: 1, send: (payload) => frames.push(JSON.parse(payload)) });
    for (const [suffix, dirs] of [["empty", []], ["set", ["/extra"]], ["unset", undefined]]) {
      const key = `local_project_directories_${suffix}`;
      store().setCurrentDraft(key);
      if (dirs !== undefined) store().setAdditionalWorkingDirs(key, dirs);
      assert.equal(sendChatMessage({ text: "test directory intent", sessionId: key, thinking: "medium", webSearchEnabled: false }), true);
      const frame = frames.at(-1);
      assert.equal(frame.session_id, key);
      if (dirs === undefined) assert.equal(Object.hasOwn(frame, "additional_working_dirs"), false);
      else assert.deepEqual(frame.additional_working_dirs, dirs);
      forget(key);
      store().setRunningTaskFor(key, null, "always");
    }
    openSocket();
  });
});

describe("Stop and execution commands", () => {
  const sid = "stop-session";
  // A Stop holds the queue and asks a server that is not there; let go of it.
  after(() => {
    releaseStopHold(sid, false);
    releaseStopHold("local_stop-before-ack", false);
  });
  const reset = () => {
    store().setRunningTaskFor(sid, null, "always");
    runtimeState._optimisticCancels = {};
    runtimeState._optimisticStops = {};
  };

  test("Stop marks the live reply cancelled and frees the slot, without a cancelling flag", () => {
    reset();
    transcript.putRow(sid, { id: "exec-1", role: "assistant", rowKind: "assistant", content: "partial", status: "running" });
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u1", execution_id: "exec-1", status_version: 3 });
    const frames = [];
    stopSession(sid, (frame) => { frames.push(frame); return true; });
    assert.deepEqual(
      { ...frames[0], command_id: typeof frames[0].command_id },
      { type: "execution.command", action: "execution.cancel", command_id: "string", execution_id: "exec-1", expected_version: 3, payload: {} },
    );
    assert.equal(message("exec-1").status, "cancelled");
    assert.equal(store().runningTasks[sid], undefined);
  });

  test("a Stop goes out once, and an accepted answer leaves the reply stopping until the turn ends", () => {
    reset();
    transcript.putRow(sid, { id: "exec-4", role: "assistant", rowKind: "assistant", content: "partial", status: "running" });
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u4", execution_id: "exec-4", status_version: 1 });
    const frames = [];
    stopSession(sid, (frame) => { frames.push(frame); return true; });
    chatHandlers.handleExecutionCommandUpdated({ command: {
      command_id: frames[0].command_id, execution_id: "exec-4", status: "accepted", result_version: 4,
    } });
    assert.equal(frames.length, 1);
    assert.equal(message("exec-4").status, "cancelled", "the stop is under way");
    assert.equal(store().runningTasks[sid], undefined);
    assert.ok(runtimeState._optimisticCancels[frames[0].command_id], "closed by the execution's cancelled frame");
  });

  test("a refused stop restores the task from the snapshot, only when it owns the foreground", () => {
    for (const [status, owns] of [["running", true], ["paused", false]]) {
      reset();
      store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u1", execution_id: "exec-1", status_version: 3 });
      const frames = [];
      stopSession(sid, (frame) => { frames.push(frame); return true; });
      chatHandlers.handleExecutionCommandUpdated({ command: {
        command_id: frames[0].command_id, execution_id: "exec-1", status: "rejected", rejection_code: "unsupported_capability",
        latest_snapshot: { execution_id: "exec-1", session_id: sid, status, status_version: 4 },
      } });
      assert.equal(frames.length, 1, "only a stale refusal is sent again");
      const task = store().runningTasks[sid];
      if (owns) {
        assert.equal(task.execution_id, "exec-1");
        assert.equal(task.status_version, 4);
        assert.equal(task.cancelling, false);
      } else {
        assert.equal(task, undefined, "a paused execution does not take the composer back");
      }
      assert.deepEqual(runtimeState._optimisticCancels, {});
    }
  });

  test("a refused stop whose turn the slot already holds at a newer version takes the stop off the reply", () => {
    reset();
    transcript.putRow(sid, { id: "exec-3", role: "assistant", rowKind: "assistant", content: "partial", status: "running" });
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u3", execution_id: "exec-3", status_version: 3 });
    const frames = [];
    stopSession(sid, (frame) => { frames.push(frame); return true; });
    assert.equal(message("exec-3").status, "cancelled");
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u3", execution_id: "exec-3", status_version: 6 });
    chatHandlers.handleExecutionCommandUpdated({ command: {
      command_id: frames[0].command_id, execution_id: "exec-3", status: "rejected", rejection_code: "invalid_state",
      latest_snapshot: { execution_id: "exec-3", session_id: sid, status: "running", status_version: 5 },
    } });
    assert.equal(message("exec-3").status, "running");
    assert.equal(store().runningTasks[sid].status_version, 6);
    assert.deepEqual(runtimeState._optimisticCancels, {});
  });

  test("an applied command keeps the canonical running-task version", () => {
    reset();
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u1", execution_id: "exec-2", status_version: 5 });
    chatHandlers.handleExecutionCommandUpdated({ command: {
      command_id: "steer-1", execution_id: "exec-2", status: "applied", result_version: 6,
    } });
    assert.equal(store().runningTasks[sid].status_version, 6);
  });

  test("an ACK that follows a pre-ACK Stop issues the exact cancel once the turn is identified", () => {
    reset();
    const draft = "local_stop-before-ack";
    store().setRunningTaskFor(draft, { session_id: draft, msg_id: "" });
    stopSession(draft, () => assert.fail("no cancel without an execution id"));
    assert.ok(runtimeState._optimisticStops[draft], "the Stop is remembered for the ACK");
    const before = sent.length;
    chatHandlers.wsHandleChatAck({ session_id: draft, msg_id: "u9", execution_id: "exec-9", status_version: 2 });
    const cancel = sent.slice(before).find((frame) => frame.action === "execution.cancel");
    assert.ok(cancel);
    assert.equal(cancel.execution_id, "exec-9");
    assert.equal(cancel.expected_version, 2);
    assert.equal(runtimeState._optimisticStops[draft], undefined);
  });

  test("a pre-ACK Stop goes out once when the ACK names the turn, whatever version it names", () => {
    reset();
    const draft = "local_stop-before-ack";
    store().setRunningTaskFor(draft, { session_id: draft, msg_id: "" });
    stopSession(draft, () => assert.fail("no cancel without an execution id"));
    const before = sent.length;
    chatHandlers.wsHandleChatAck({ session_id: draft, msg_id: "u10", execution_id: "exec-10", status_version: 1 });
    const first = sent.slice(before).find((frame) => frame.action === "execution.cancel");
    assert.equal(first.expected_version, 1);
    chatHandlers.handleExecutionCommandUpdated({ command: {
      command_id: first.command_id, execution_id: "exec-10", status: "accepted", result_version: 3,
    } });
    const cancels = sent.slice(before).filter((frame) => frame.action === "execution.cancel");
    assert.equal(cancels.length, 1);
    assert.equal(store().runningTasks[draft], undefined, "the stop is under way");
  });

  test("an ACK naming the turn but not its version sends the pre-ACK Stop at once", () => {
    reset();
    const draft = "local_stop-before-fn-ack";
    transcript.putRow(draft, { id: "exec-11", role: "assistant", rowKind: "assistant", content: "", status: "running" });
    store().setRunningTaskFor(draft, { session_id: draft, msg_id: "" });
    stopSession(draft, () => assert.fail("no cancel without an execution id"));
    assert.equal(message("exec-11").status, "cancelled");
    const before = sent.length;
    chatHandlers.wsHandleChatAck({ session_id: draft, msg_id: "u11", execution_id: "exec-11", function_run: true });
    try {
      const cancels = sent.slice(before).filter((frame) => frame.action === "execution.cancel");
      assert.equal(cancels.length, 1);
      assert.equal(cancels[0].execution_id, "exec-11");
      assert.equal(sent.slice(before).some((frame) => frame.action === "get_run_state"), false);
      assert.equal(store().runningTasks[draft], undefined, "the stop is under way");
    } finally {
      releaseStopHold(draft, false);
      store().setRunningTaskFor(draft, null, "always");
    }
  });
});

describe("theme diagnostics", () => {
  test("a send records only appearance metadata, and a failing logger never blocks it", () => {
    const events = [];
    document.documentElement.setAttribute("data-theme", "dark");
    window.openprogramDesktop = { theme: { trace: (event) => events.push(event) } };
    localStorage.setItem("agentic_theme_mode", "dark");
    setSocket({ readyState: 1, send() {} });
    const diagnosticSend = () => sendChatMessage({
      text: "PRIVATE_MESSAGE_SENTINEL", sessionId: "theme-diagnostic", thinking: "medium", webSearchEnabled: false, background: true,
    });
    try {
      assert.equal(diagnosticSend(), true);
      assert.equal(events.at(-1).source, "message-send");
      assert.equal(events.at(-1).theme, "dark");
      assert.equal(localStorage.getItem("agentic_theme_mode"), "dark");
      assert.doesNotMatch(JSON.stringify(events), /PRIVATE_MESSAGE_SENTINEL|theme-diagnostic/);
      forget("theme-diagnostic");
      store().setRunningTaskFor("theme-diagnostic", null, "never");
      window.openprogramDesktop.theme.trace = () => { throw new Error("diagnostic unavailable"); };
      assert.equal(diagnosticSend(), true);
    } finally {
      delete window.openprogramDesktop;
      // The two sends hold theme-diagnostic's run slot without an ack; left
      // in place, its run-state recheck lands in a later test's socket.
      forget("theme-diagnostic");
      store().setRunningTaskFor("theme-diagnostic", null, "always");
      openSocket();
    }
  });
});


describe("turn results", () => {
  test("a result that says the turn continues keeps the running task; a final result clears it", () => {
    const sid = "result-session";
    const task = { session_id: sid, msg_id: "turn-user", execution_id: "turn-exec", status_version: 1 };
    store().setRunningTaskFor(sid, task);
    chatHandlers.handleChatResponse({
      type: "result", session_id: sid, msg_id: "turn-user", execution_id: "turn-exec", content: "part one", turn_continues: true,
    });
    assert.equal(store().runningTasks[sid]?.execution_id, "turn-exec");
    chatHandlers.handleChatResponse({
      type: "result", session_id: sid, msg_id: "turn-user", execution_id: "turn-exec", content: "done",
    });
    assert.equal(store().runningTasks[sid], undefined);
  });
});

describe("composer socket writes", () => {
  test("the composer's socket write reports false instead of throwing when the socket fails", async () => {
    const { wsSend } = await import("../../../components/chat/composer/index.tsx");
    const failure = new Error("socket broke");
    setSocket({ readyState: 1, send: () => { throw failure; } });
    try {
      const [result, logged] = quietly(() => wsSend("raw frame"));
      assert.equal(result, false);
      assert.equal(logged.at(-1)?.at(-1), failure);
      setSocket({ readyState: 0, send: () => assert.fail("a closed socket is not written") });
      assert.equal(wsSend("raw frame"), false);
    } finally {
      openSocket();
    }
    assert.equal(wsSend('{"action":"ping"}'), true);
    assert.equal(sent.at(-1).action, "ping");
  });
});

describe("composer submit", () => {
  const mountSubmit = async (overrides) => {
    const { createElement } = await import("react");
    const { useChatSubmit } = await import("../../../components/chat/composer/submit/use-chat-submit.ts");
    let hook;
    function Probe() {
      hook = useChatSubmit({
        bound: null, input: "", activeChatKey: null, currentSessionId: null, isRunning: false,
        noEnabledModels: false, promptNeedModel() {}, send: () => true,
        setComposerInputFor: (owner, value) => store().setComposerInputFor(owner, value),
        setHistoryIndex() {}, slash: { runCommand: () => false, close() {} },
        pendingImages: [], pendingDocs: [], clearAttachmentsAfterSubmit() {},
        detachAttachmentsForSubmit: () => ({ release() {}, restore() {} }),
        thinking: "medium", webSearchEnabled: false, fastEnabled: false, fastSupported: false,
        dispatchFunction: () => false,
        ...overrides,
      });
      return null;
    }
    const view = await render(createElement(Probe));
    return { hook: () => hook, view };
  };

  test("a path-only native document still makes the turn an attachment turn", async () => {
    const sid = "local_path-only-doc";
    store().setCurrentDraft(sid);
    const doc = { id: "doc-1", filename: "notes.pdf", ext: "pdf", sizeBytes: 2048, sourcePath: "/Users/test/notes.pdf",
      content: null, dataB64: null, order: 0 };
    const { hook, view } = await mountSubmit({ activeChatKey: sid, input: "read this", pendingDocs: [doc] });
    try {
      await view.act(() => hook().submit());
      const frame = sent.at(-1);
      assert.equal(frame.session_id, sid);
      assert.equal(frame.attachments, undefined, "a native path travels as a marker, not inline bytes");
      assert.match(frame.text, /@json "\/Users\/test\/notes.pdf"/);
      assert.equal(pendingUserText.pendingUserHasAttachments(sid), true);
    } finally {
      await view.unmount();
      forget(sid);
      store().setRunningTaskFor(sid, null, "always");
    }
  });

  test("Stop targets the focused draft key when there is no real session yet", async () => {
    const sid = "local_stop-target";
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u", execution_id: "draft-exec", status_version: 1 });
    const frames = [];
    const { hook, view } = await mountSubmit({
      activeChatKey: sid, currentSessionId: null, isRunning: true,
      send: (frame) => { frames.push(frame); return true; },
    });
    try {
      await view.act(() => hook().stop());
      assert.equal(frames[0].execution_id, "draft-exec");
      assert.equal(store().runningTasks[sid], undefined);
    } finally {
      await view.unmount();
      releaseStopHold(sid, false);
    }
  });
});

test("receipt identities are bounded, superseded by a new send and reset with the connection", async () => {
  const { watchAdmission, finishAdmission, observeAdmission, clearAdmissionObservations }
    = await import("../../../lib/chat/send/chat-admission.ts");
  const frame = { client_request_id: "req", execution_id: "e", msg_id: "m", status_version: 2 };
  for (let i = 0; i < 256; i++) {
    const sid = "bounded-" + i;
    watchAdmission(sid, "req", "write", assert.fail, assert.fail);
    assert.ok(observeAdmission(sid, frame, "ack"));
    finishAdmission(sid);
  }
  assert.equal(observeAdmission("bounded-0", frame, "receipt"), false);
  assert.ok(observeAdmission("bounded-255", frame, "receipt"));
  watchAdmission("bounded-255", "new", "write", assert.fail, assert.fail);
  finishAdmission("bounded-255");
  assert.equal(observeAdmission("bounded-255", frame, "receipt"), false);
  assert.ok(observeAdmission("bounded-254", frame, "receipt"));
  clearAdmissionObservations();
  assert.equal(observeAdmission("bounded-254", frame, "receipt"), false);
});

test("unbound versions are scoped to the waiting send, connection, session and execution", async () => {
  const { watchAdmission, finishAdmission, observeAdmission, clearAdmissionObservations }
    = await import("../../../lib/chat/send/chat-admission.ts");
  const frame = { client_request_id: "req", execution_id: "e", msg_id: "m", status_version: 2 };
  const watch = sid => watchAdmission(sid, "req", "write", assert.fail, assert.fail);
  const unbound = (sid, id, version) => observeAdmission(sid, { execution_id: id, status_version: version });
  const sid = "session-one";
  const other = "session-two";
  try {
    watch(sid);
    watch(other);
    unbound(sid, "e", 4);
    unbound(sid, "e", 1);
    unbound(sid, "elsewhere", 90);
    assert.equal(observeAdmission(sid, { ...frame, client_request_id: "other", status_version: 91 }), false);
    unbound(other, "e", 95);
    assert.equal(observeAdmission(sid, frame, "receipt"), false);
    assert.ok(observeAdmission(sid, { ...frame, status_version: 5 }, "receipt"));
    clearAdmissionObservations();
    assert.ok(observeAdmission(other, frame, "receipt"), "a new connection starts with no old versions");
    assert.ok(observeAdmission(sid, frame, "receipt"), "bound versions are also connection-local");
    watch(sid);
    unbound(sid, "e", 99);
    watch(sid);
    assert.ok(observeAdmission(sid, frame, "receipt"), "replacing the wait drops its observations");
    watch(sid);
    for (let i = 0; i < 256; i++) unbound(sid, "exec-" + i, 90);
    assert.equal(observeAdmission(sid, { ...frame, execution_id: "exec-255" }, "receipt"), false);
    assert.ok(observeAdmission(sid, { ...frame, execution_id: "exec-0" }, "receipt"), "bounded history");
  } finally {
    finishAdmission(sid);
    finishAdmission(other);
    clearAdmissionObservations();
  }
});

function readFor(sid, request, revision, reply) {
  const id = "original-" + sid;
  const rows = [{ id, role: "user", content: "draft", status: "done", timestamp: 1, clientRequestId: request }];
  if (reply) rows.push({ id: "answer-" + sid, role: "assistant", content: reply, status: "done", timestamp: 2 });
  return {
    turns: [{ id, rows }],
    window: { head_id: rows.at(-1).id, revision, before: null, after: null, start: 0, end: 1, total: 1 },
  };
}

// Mount the actual shell: route cleanup and socket cleanup used to compete.
describe("page socket ownership", () => {
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const mount = async (t) => {
    const { createElement } = await import("react");
    const { PageShell } = await import("../../../components/page-shell.tsx");
    const page = name => createElement(PageShell, { page: name });
    const before = FakeWebSocket.instances.length;
    runtimeState.currentSessionId = null;
    const view = await render(page("chat"));
    let mounted = true;
    const unmount = async () => {
      if (!mounted) return;
      mounted = false;
      await view.unmount();
    };
    t.after(unmount);
    await flush();
    assert.equal(FakeWebSocket.instances.length, before + 1);
    const socket = FakeWebSocket.instances.at(-1);
    socket.readyState = WebSocket.OPEN;
    socket.onopen();
    await flush();
    return { socket, unmount, changePage: name => view.rerender(page(name)) };
  };
  const unanswered = requestId => [{ request: { requestId, branchId: null, outcome: "unanswered" } }];
  const draft = (t, sid) => {
    const calls = [];
    t.after(() => { forget(sid); store().setRunningTaskFor(sid, null, "always"); });
    assert.equal(sendChatMessage({
      text: "preserve files", sessionId: sid, thinking: "medium", webSearchEnabled: false,
      hasAttachments: true, onAck: () => calls.push("ack"), onReject: (reason) => { calls.push(reason); },
    }), true);
    const id = pendingUserText.getPendingUserRequestId(sid);
    assert.ok(id && pendingUserText.hasPendingFirstAck(sid));
    return { calls, id };
  };

  test("unmount retires the unanswered first-open query without a later full read", async t => {
    const { onMissedEverything } = await import("../../../lib/net/ws/change-bus.ts");
    let refreshes = 0;
    t.after(onMissedEverything(() => refreshes++));
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const first = await mount(t);
    assert.equal(first.socket.frames.filter(f => f.action === "changes_since").length, 1);
    await first.unmount();
    assert.equal(runtimeState.ws, null);
    t.mock.timers.tick(11_000);
    assert.equal(refreshes, 0, "a retired socket cannot trigger an all-topic read");
    const next = await mount(t);
    assert.equal(next.socket.frames.some(f => f.action === "changes_since"), false);
    assert.equal(refreshes, 1, "the new owner still reads missed changes once");
  });

  test("an owner unmount immediately returns the draft, cancels admission and preserves known runs", async t => {
    const { awaitingAdmission } = await import("../../../lib/chat/send/chat-admission.ts");
    const sid = "local_closing-owner";
    const { socket, unmount } = await mount(t);
    const { calls, id } = draft(t, sid);
    const row = pendingUserText.getPendingUserMessageId(sid);
    socket.receive({ type: "chat_response", data: {
      type: "error", session_id: sid, client_request_id: id, code: "request_pending", retry_after_ms: 1000,
    } });
    const active = "known-run-at-unmount";
    t.after(() => store().setRunningTaskFor(active, null, "always"));
    store().setRunningTaskFor(active, { session_id: active, execution_id: "alive" });
    await unmount();
    assert.deepEqual(calls, unanswered(id));
    assert.equal(awaitingAdmission(sid), false);
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
    assert.equal(pendingUserText.hasPendingUserText(sid), false);
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(store().runningTasks[active].execution_id, "alive");
    assert.equal(message(row)?.errorReason, "disconnected");
  });

  test("a page prop change keeps the live socket and its pending send", async t => {
    const sid = "local_route-owner";
    const { socket, changePage } = await mount(t);
    const { calls, id } = draft(t, sid);
    await changePage("settings");
    assert.equal(runtimeState.ws, socket);
    assert.equal(socket.readyState, WebSocket.OPEN);
    assert.deepEqual(calls, []);
    socket.receive({ type: "chat_ack", data: { session_id: sid, client_request_id: id, msg_id: "route-user" } });
    assert.deepEqual(calls, ["ack"]);
  });

  test("a retired session load cannot restore an obsolete question after reconnection", async t => {
    const { requestSessionLoad } = await import("../../../lib/runtime-bridge/session/session-load.ts");
    const sid = "questions-at-handoff";
    const answers = [];
    const fetch = globalThis.fetch;
    globalThis.fetch = (url, options) => {
      if (!String(url).includes("/api/questions?session_id=" + sid)) return fetch(url, options);
      return new Promise(resolve => answers.push({
        signal: options?.signal,
        reply: id => resolve(Response.json({ questions: [{ id, session_id: sid }] })),
      }));
    };
    t.after(() => {
      globalThis.fetch = fetch;
      for (const id of ["old-question", "live-question"]) store().dequeueDecision(id);
    });
    const load = socket => {
      requestSessionLoad({ action: "load_session", session_id: sid });
      const frame = socket.frames.find(f => f.action === "load_session" && f.session_id === sid);
      socket.receive({ type: "session_loaded", data: {
        id: sid, request_id: frame.request_id, run_active: false, ...readFor(sid, "r", 1),
      } });
    };
    const first = await mount(t);
    load(first.socket);
    assert.equal(answers.length, 1);
    await first.unmount();
    const next = await mount(t);
    load(next.socket);
    assert.equal(answers.length, 2);
    assert.equal(answers[0].signal.aborted, true);
    assert.equal(answers[1].signal.aborted, false);
    answers[1].reply("live-question");
    await flush();
    answers[0].reply("old-question");
    await flush();
    assert.deepEqual(store().pendingDecisions.filter(q => q.sessionId === sid).map(q => q.id), ["live-question"]);
  });

  test("merged branch reads share a bounded wait and keep separate sessions independent", async t => {
    const { fetchBranches } = await import("../../../lib/runtime-bridge/session/conversations.ts");
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const { socket } = await mount(t);
    const waiting = [];
    const read = sid => fetchBranches(sid).then(rows => waiting.push([sid, rows]));
    read("late-branches");
    read("late-branches");
    read("fast-branches");
    assert.deepEqual(socket.frames.filter(f => f.action === "list_branches").map(f => f.session_id),
      ["late-branches", "fast-branches"]);
    socket.receive({ type: "branches_list", data: { session_id: "fast-branches", branches: [{ name: "main" }] } });
    await flush();
    assert.deepEqual(waiting, [["fast-branches", [{ name: "main" }]]]);
    t.mock.timers.tick(3000);
    await flush();
    assert.deepEqual(waiting.slice(1), [["late-branches", []], ["late-branches", []]]);
    read("late-branches");
    assert.equal(socket.frames.filter(f => f.session_id === "late-branches").length, 2);
    socket.receive({ type: "branches_list", data: { session_id: "late-branches", branches: [{ name: "retry" }] } });
    await flush();
    assert.deepEqual(waiting.at(-1), ["late-branches", [{ name: "retry" }]]);
  });

  test("a new socket reads its own branch and channel lists while replies to its predecessor are late", async t => {
    const { fetchBranches, fetchChannelAccounts } = await import("../../../lib/runtime-bridge/session/conversations.ts");
    const sid = "handoff-branches";
    const reads = () => Promise.all([fetchBranches(sid), fetchBranches(sid), fetchChannelAccounts(), fetchChannelAccounts()]);
    const previous = await mount(t);
    const late = previous.socket.onmessage;
    const previousResults = [];
    void reads().then(rows => previousResults.push(rows));
    previous.socket.close();
    window.dispatchEvent(new CustomEvent("op:ws-reconnect-now"));
    await flush();
    const next = FakeWebSocket.instances.at(-1);
    assert.notEqual(next, previous.socket);
    next.readyState = WebSocket.OPEN;
    next.onopen();
    const results = [];
    void reads().then(rows => results.push(rows));
    assert.deepEqual(previousResults, [[[], [], [], []]], "no wait for the old response or timeout");
    for (const socket of [previous.socket, next]) {
      assert.equal(socket.frames.filter(f => f.action === "list_branches" && f.session_id === sid).length, 1);
      assert.equal(socket.frames.filter(f => f.action === "list_channel_accounts").length, 1);
    }
    const branches = name => ({ type: "branches_list", data: { session_id: sid, branches: [{ name }] } });
    const accounts = id => ({ type: "channel_accounts", data: [{ channel: "test", account_id: id }] });
    for (const frame of [branches("old"), accounts("old")]) late.call(previous.socket, { data: JSON.stringify(frame) });
    await flush();
    assert.deepEqual(results, []);
    next.receive(branches("new"));
    next.receive(accounts("new"));
    await flush();
    const branch = [{ name: "new" }];
    const account = accounts("new").data;
    assert.deepEqual(results, [[branch, branch, account, account]]);
    assert.deepEqual(await reads(), results[0], "a completed read is cached");
    assert.equal(next.frames.filter(f => ["list_channel_accounts", "list_branches"].includes(f.action)).length, 2);
  });

  test("waking before native close settles only the retiring socket's requests and listeners", async t => {
    const { wsRequest, wsListen, wsDispatcherAttached, isWsRequestPending } = await import("../../../lib/net/ws/ws-request.ts");
    const { socket } = await mount(t);
    const seen = [];
    const issue = ws => {
      const result = wsRequest("project_file_read", {}, "file_result");
      const id = ws.frames.at(-1).request_id;
      assert.ok(isWsRequestPending(id, "project_file_read"));
      t.after(wsListen("file_result", row => seen.push(row.request_id)));
      return { result, id, reply: () => ws.receive({
        type: "file_result", data: { request_id: id, action: "project_file_read" },
      }) };
    };
    const old = issue(socket);
    socket.readyState = WebSocket.CLOSING;
    window.dispatchEvent(new CustomEvent("op:ws-reconnect-now"));
    await flush();
    const next = FakeWebSocket.instances.at(-1);
    assert.notEqual(next, socket);
    next.readyState = WebSocket.OPEN;
    next.onopen();
    const live = issue(next);
    assert.equal(wsDispatcherAttached(socket), false, "release precedes the native close event");
    assert.equal(isWsRequestPending(old.id, "project_file_read"), false);
    old.reply();
    socket.close();
    assert.deepEqual(seen, []);
    assert.equal(await old.result, null);
    assert.equal(wsDispatcherAttached(socket), false);
    assert.equal(isWsRequestPending(old.id, "project_file_read"), false);
    assert.ok(isWsRequestPending(live.id, "project_file_read"));
    live.reply();
    assert.equal((await live.result).request_id, live.id);
    assert.deepEqual(seen, [live.id]);
  });

  test("queued history and dependent ACKs never replay into the replacement", async t => {
    const old = await mount(t);
    const late = old.socket.onmessage;
    const sid = "local_fragment-owner";
    const fragment = (index, text, final) => ({ type: "history_fragment", data: { id: "held", index, text, final } });
    old.socket.receive(fragment(0, '{"type":"pong"', false));
    old.socket.receive({ type: "chat_ack", data: { session_id: sid, msg_id: "parked-user" } });
    assert.equal(message("parked-user"), undefined);
    const { socket } = await mount(t);
    const current = draft(t, sid);
    late.call(old.socket, { data: JSON.stringify(fragment(1, "}", true)) });
    await flush();
    assert.deepEqual(current.calls, []);
    assert.equal(message("parked-user"), undefined);
    const ack = { type: "chat_ack", data: { session_id: sid, msg_id: "unparked-user", client_request_id: current.id } };
    socket.receive(fragment(0, JSON.stringify(ack), true));
    assert.deepEqual(current.calls, ["ack"]);
    assert.equal(message("unparked-user")?.content, "preserve files");
  });

  test("a replaced shell cannot acknowledge or reject a new reservation or close the new socket", async t => {
    const sid = "local_new-reservation";
    const old = await mount(t);
    const lateClose = old.socket.onclose;
    const lateFrame = old.socket.onmessage;
    const next = await mount(t);
    const current = draft(t, sid);
    lateFrame.call(old.socket, { data: JSON.stringify({ type: "chat_ack",
      data: { session_id: sid, msg_id: "old-shell-user" } }) });
    assert.deepEqual(current.calls, []);
    lateClose.call(old.socket, {});
    assert.deepEqual(current.calls, []);
    await old.unmount();
    assert.equal(runtimeState.ws, next.socket);
    assert.equal(next.socket.readyState, WebSocket.OPEN);
    assert.equal(pendingUserText.getPendingUserRequestId(sid), current.id);
    await next.unmount();
    assert.deepEqual(current.calls, unanswered(current.id));
  });

  test("ordinary close releases once and only the mounted owner reconnects after two seconds", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const { socket, unmount } = await mount(t);
    const count = FakeWebSocket.instances.length;
    const { calls, id } = draft(t, "local_closed-owner");
    const lateClose = socket.onclose;
    socket.close();
    assert.deepEqual(calls, unanswered(id));
    lateClose.call(socket, {});
    t.mock.timers.tick(1999);
    await flush();
    assert.equal(FakeWebSocket.instances.length, count);
    t.mock.timers.tick(1);
    await flush();
    assert.equal(FakeWebSocket.instances.length, count + 1);
    const next = FakeWebSocket.instances.at(-1);
    next.readyState = WebSocket.OPEN;
    next.onopen();
    await unmount();
    t.mock.timers.tick(21_000);
    await flush();
    assert.deepEqual(calls, unanswered(id));
    assert.equal(FakeWebSocket.instances.length, count + 1);
  });

  for (const transition of ["wake", "shell replacement"]) {
    test(transition + " retires a pending send before replacement and ignores stale frames and close", async t => {
      const sid = "local_owner-" + transition;
      const old = await mount(t);
      const lateClose = old.socket.onclose;
      const lateFrame = old.socket.onmessage;
      const first = draft(t, sid);
      let next;
      if (transition === "wake") {
        old.socket.readyState = WebSocket.CLOSING;
        window.dispatchEvent(new CustomEvent("op:ws-reconnect-now"));
        await flush();
        next = FakeWebSocket.instances.at(-1);
        assert.notEqual(next, old.socket);
        next.readyState = WebSocket.OPEN;
        next.onopen();
      } else {
        next = (await mount(t)).socket;
      }
      assert.deepEqual(first.calls, unanswered(first.id));
      const current = draft(t, sid);
      assert.notEqual(current.id, first.id);
      if (transition !== "wake") await old.unmount();
      lateFrame.call(old.socket, { data: JSON.stringify({ type: "chat_ack",
        data: { session_id: sid, msg_id: "late-" + transition } }) });
      lateClose.call(old.socket, {});
      await flush();
      assert.equal(runtimeState.ws, next);
      assert.equal(next.readyState, WebSocket.OPEN);
      assert.deepEqual(current.calls, []);
      assert.equal(pendingUserText.getPendingUserRequestId(sid), current.id);
      next.receive({ type: "chat_ack", data: {
        session_id: sid, client_request_id: current.id, msg_id: "new-" + transition,
      } });
      assert.deepEqual(current.calls, ["ack"]);
      assert.deepEqual(first.calls, unanswered(first.id));
    });
  }
});

// The WebSocket hook routes frames to the handlers tested above. Runs last:
// mounting it replaces the shared socket with the hook's own.
describe("socket routing", () => {
  let view;
  let socket;
  const flush = async () => { for (let i = 0; i < 10; i++) await new Promise((resolve) => setTimeout(resolve, 0)); };
  after(async () => {
    // Idle every session first: an id-less running slot keeps asking a
    // socket for its run state once the hook has let go of it.
    for (const sid of Object.keys(store().runningTasks)) store().setRunningTaskFor(sid, null, "always");
    await view?.unmount();
  });

  test("the WebSocket hook opens the shared socket", async () => {
    const { createElement } = await import("react");
    const { useWS } = await import("../../../lib/net/ws/use-ws.ts");
    function Probe() { useWS(); return null; }
    view = await render(createElement(Probe));
    await flush();
    socket = FakeWebSocket.instances.at(-1);
    assert.ok(socket, "useWS opened a socket");
    socket.readyState = 1;
    socket.onopen?.();
    await flush();
  });

  test("an operation_error frame for a chat releases that pending send", () => {
    const sid = "local_routed-operation-error";
    assert.equal(sendChatMessage({ text: "rejected", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
    assert.equal(socket.frames.at(-1).session_id, sid, "the send went over the hook's socket");
    socket.receive({ type: "operation_error", data: { action: "chat", session_id: sid, code: "handler_error",
      request_id: socket.frames.at(-1).request_id } });
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
    assert.equal(store().runningTasks[sid], undefined);
  });

  test("chat_ack builds the user row before the bookkeeping clears the send time", () => {
    const sid = "local_routed-ack";
    const realNow = Date.now;
    let clock = 1_000_000;
    Date.now = () => clock;
    try {
      assert.equal(sendChatMessage({ text: "timed", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
      clock = 9_000_000;
      socket.receive({ type: "chat_ack", data: { session_id: sid, msg_id: "routed-user", text: "timed" } });
    } finally {
      Date.now = realNow;
    }
    assert.equal(message("routed-user").timestamp, 1_000_000);
    assert.equal(pendingUserText.getPendingUserText(sid), undefined, "the ACK bookkeeping ran too");
    store().setRunningTaskFor(sid, null, "always");
  });

  test("execution.command.updated reads the command at the envelope root, never a nested payload", () => {
    const sid = "routed-command";
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u", execution_id: "routed-exec", status_version: 1 });
    socket.receive({ type: "execution.command.updated", data: { command: {
      command_id: "c-legacy", execution_id: "routed-exec", status: "applied", result_version: 5,
    } } });
    assert.equal(store().runningTasks[sid].status_version, 1, "the removed nested payload is ignored");
    socket.receive({ type: "execution.command.updated", command: {
      command_id: "c-root", execution_id: "routed-exec", status: "applied", result_version: 2,
    } });
    assert.equal(store().runningTasks[sid].status_version, 2);
    store().setRunningTaskFor(sid, null, "always");
  });

  for (const source of ["different branch", "background task"]) {
    test(source + " cannot claim a reservation through a shared message ID", async () => {
      const sid = "routed-branch-" + source;
      runtimeState.currentSessionId = sid;
      store().setComposerSettings({ active_branch_id: "main" }, sid);
      const reservation = { session_id: sid, msg_id: "shared-user", op_id: "main-op", op_kind: "retry" };
      socket.receive({ type: "running_task", data: { ...reservation, run_seq: 1 } });
      const foreign = { session_id: sid, execution_id: "other-" + source, status_version: 5 };
      const display = { user_message_id: "shared-user" };
      socket.receive({ type: "execution.updated", execution: {
        ...foreign, display, status: "running", event_sequence: 5,
        foreground_task: source === "different branch"
          ? { ...foreign, msg_id: "shared-user", branch_id: "other", side_branch: true } : null,
      } });
      await flush();
      assert.deepEqual(store().runningTasks[sid], reservation);
      socket.receive({ type: "execution.updated", execution: {
        ...foreign, display, status: "completed", event_sequence: 6, status_version: 6,
      } });
      await flush();
      assert.deepEqual(store().runningTasks[sid], reservation);
      const own = { session_id: sid, execution_id: "own-" + source, status_version: 2 };
      socket.receive({ type: "execution.updated", execution: {
        ...own, display, status: "running", event_sequence: 2,
        foreground_task: { ...own, msg_id: "shared-user", branch_id: "main", side_branch: false },
      } });
      await flush();
      assert.deepEqual(store().runningTasks[sid], { ...reservation, ...own, branch_id: "main" });
    });
  }

  const sendTracked = (sid, text = "draft") => {
    runtimeState.currentSessionId = sid;
    const counts = {ack: 0, reject: 0};
    assert.equal(sendChatMessage({
      text, sessionId: sid, thinking: "medium", webSearchEnabled: false,
      onAck: () => counts.ack++, onReject: () => counts.reject++,
    }), true);
    const request = pendingUserText.getPendingUserRequestId(sid);
    const pending = pendingUserText.getPendingUserMessageId(sid);
    assert.ok(request && pending);
    const receipt = (code, fields = {}) => socket.receive({ type: "chat_response", data: {
      type: "error", session_id: sid, client_request_id: request, msg_id: "envelope-" + sid,
      original_msg_id: "original-" + sid, execution_id: "exec-" + sid, status: "completed",
      status_version: 3, code, ...fields,
    } });
    const frames = () => socket.frames.filter(f => f.action === "chat" && f.session_id === sid);
    return { receipt, request, pending, counts, frames };
  };

  function refusalSession(t, sid) {
    t.after(() => {
      forget(sid);
      releaseStopHold(sid, false);
      useSendQueue.getState().clearDrafts(sid);
      store().setRunningTaskFor(sid, null, "never");
    });
    return sid;
  }

  const enqueueNext = sid => useSendQueue.getState().enqueue(sid, {
    text: "next", thinking: "medium", webSearchEnabled: false, background: false,
  });

  function busy(sid, request, text = "draft") {
    socket.receive({ type: "chat_response", data: {
      type: "error", session_id: sid, client_request_id: request, msg_id: "busy-" + sid,
      code: "run_active", retry_query: text, display: "chat",
    } });
  }

  async function loadBranch(sid, branch, sequence, { checkout = true, running = false } = {}) {
    const { requestSessionLoad } = await import("../../../lib/runtime-bridge/session/session-load.ts");
    if (checkout) {
      socket.receive({ type: "branch_checked_out", data: {
        ok: true, session_id: sid, active_branch_id: branch, head_msg_id: "msg-" + branch,
      } });
      await flush();
    }
    requestSessionLoad({ action: "load_session", session_id: sid });
    const read = socket.frames.findLast(f => f.action === "load_session" && f.session_id === sid);
    assert.ok(read);
    socket.receive({ type: "session_loaded", data: {
      id: sid, request_id: read.request_id, active_branch_id: branch, run_seq: sequence, run_active: running,
      run_task: running ? { msg_id: "m-" + branch, execution_id: "e-" + branch, branch_id: branch } : null,
      settings: branch === "A" ? { permission_mode: "ask", permission_version: 1, sandbox: true }
        : { permission_mode: "bypass", permission_version: 8, sandbox: false },
      branches: { session_id: sid, branches: [] }, turns: [],
    } });
    await flush();
    assert.equal(store().composerSettingsBySession[sid].active_branch_id, branch);
  }

  for (const cause of ["second client", "busy before switch", "busy after switch", "busy with branch", "Stop", "checkout"]) {
    test("branch queue retains its owner through " + cause, async t => {
      const sid = refusalSession(t, "local_branch-" + cause);
      runtimeState.currentSessionId = sid;
      store().upsertConversation({ id: sid, title: "Synthetic" });
      store().setComposerSettings({ active_branch_id: "A", permission_mode: "ask", permission_version: 1, sandbox: true }, sid);
      const frames = () => socket.frames.filter(f => f.session_id === sid && f.action === "chat");
      const idle = seq => socket.receive({ type: "run_state", data: {
        session_id: sid, run_seq: seq, run_active: false, run_task: null, running_branches: [],
      } });
      const denied = cause.startsWith("busy");
      const before = denied ? sendTracked(sid, "for A") : null;
      if (denied) {
        assert.equal(frames()[0].expected_branch_id, "A");
        if (cause === "busy before switch") busy(sid, before.request);
      } else {
        store().setRunningTaskFor(sid, { session_id: sid, msg_id: "m-A", execution_id: "e-A", branch_id: "A" });
        if (cause === "Stop") stopSession(sid, () => true);
        useSendQueue.getState().enqueue(sid, {
          text: "for A", thinking: "medium", webSearchEnabled: false, background: false,
          docs: [{ id: "d1", filename: "for-a.txt", ext: "txt", mediaType: "text/plain", sizeBytes: 3, dataB64: "QUFB" }],
        });
      }
      if (cause === "checkout") {
        socket.receive({ type: "branch_checked_out", data: { ok: true, session_id: sid, active_branch_id: "B" } });
        idle(1);
        await flush();
        assert.equal(frames().length, 0, "a checkout cannot send under the previous settings");
      }
      await loadBranch(sid, "B", 2, { checkout: cause !== "second client" });
      if (cause === "busy after switch") busy(sid, before.request);
      if (cause === "busy with branch") socket.receive({ type: "chat_response", data: {
        type: "error", session_id: sid, client_request_id: before.request, msg_id: "rejected-" + sid,
        branch_id: "A", code: "run_active", retry_query: "for A", display: "chat",
      } });
      idle(3);
      await flush();
      assert.equal(frames().length, denied ? 1 : 0, "no implicit send to B");
      assert.equal(useSendQueue.getState().queues[sid][0].text, "for A");
      const own = enqueueNext(sid);
      useSendQueue.getState().drain(sid);
      assert.ok(own);
      assert.deepEqual(frames().slice(-1).map(f => [f.text, f.expected_branch_id, f.permission_mode, f.sandbox_enabled]),
        [["next", "B", "bypass", false]], "a held row does not block B");
      socket.receive({ type: "chat_ack", data: { session_id: sid, msg_id: "b-" + sid, execution_id: "b-" + sid,
        client_request_id: frames().at(-1).client_request_id, admitted_branch_id: "B" } });
      await loadBranch(sid, "A", 4);
      assert.equal(frames().length, denied ? 3 : 2);
      const original = frames().at(-1);
      assert.deepEqual([original.text, original.expected_branch_id, original.permission_mode, original.sandbox_enabled],
        [denied ? "for A" : "[attachment: for-a.txt (txt, 1 KB)]\n\nfor A", "A", "ask", true], "the original branch's permission version is independent of B");
      if (!denied) assert.equal(original.attachments[0].data, "QUFB");
      assert.equal(useSendQueue.getState().queues[sid], undefined);
    });
  }

  for (const receipt of [false, true]) {
    test("branch queue binds only the first send's " + (receipt ? "admission receipt" : "ACK"), async t => {
      const sid = refusalSession(t, "local_first-branch-" + receipt);
      const initial = sendTracked(sid);
      assert.equal(initial.frames()[0].expected_branch_id, null);
      enqueueNext(sid);
      const ack = { session_id: sid, msg_id: "original-" + sid, execution_id: "exec-" + sid, status_version: 1,
        client_request_id: initial.request, admitted_branch_id: "A" };
      socket.receive({ type: "chat_ack", data: { ...ack, client_request_id: "other", admitted_branch_id: "B" } });
      assert.equal(store().composerSettingsBySession[sid]?.active_branch_id ?? null, null);
      if (receipt) initial.receipt("request_admitted", { admitted_branch_id: "A", status: "running" });
      else socket.receive({ type: "chat_ack", data: ack });
      await flush();
      assert.equal(store().composerSettingsBySession[sid].active_branch_id, "A");
      await loadBranch(sid, "A", 1, { checkout: false });
      assert.deepEqual(initial.frames().map(f => [f.text, f.expected_branch_id]), [["draft", null], ["next", "A"]]);
    });
  }

  test("branch queue ignores a later first ACK when restoring the newly selected branch", async t => {
    const sid = refusalSession(t, "local_first-switch");
    const initial = sendTracked(sid);
    enqueueNext(sid);
    await loadBranch(sid, "B", 1, { checkout: false });
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, msg_id: "m-previous", execution_id: "e-previous", status_version: 2,
      admitted_branch_id: "A", client_request_id: initial.request,
    } });
    await flush();
    assert.equal(initial.counts.ack, 1);
    assert.equal(pendingUserText.getPendingUserRequestId(sid), undefined);
    assert.equal(store().composerSettingsBySession[sid].active_branch_id, "B");
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(initial.frames().length, 1);
    await loadBranch(sid, "A", 2);
    assert.deepEqual(initial.frames().map(f => [f.text, f.expected_branch_id]), [["draft", null], ["next", "A"]]);
  });

  for (const order of ["refusal first", "idle first", "cancel marked first"]) {
    test("Stop before ACK keeps a busy refusal out of the queue with " + order, async t => {
      const sid = refusalSession(t, "local_stop-busy-" + order);
      const { request, frames, counts, pending } = sendTracked(sid);
      let cancel;
      stopSession(sid, frame => { cancel = frame; return true; });
      assert.equal(cancel.client_request_id, request);
      enqueueNext(sid);
      const idle = seq => socket.receive({ type: "run_state", data: {
        session_id: sid, run_seq: seq, run_active: false, run_task: null, running_branches: [],
      } });
      const marked = () => socket.receive({ type: "execution.command.updated", command: {
        session_id: sid, command_id: cancel.command_id, execution_id: "", client_request_id: request,
        kind: "cancel", status: "marked", result_version: null,
      } });
      if (order === "idle first") idle(1);
      if (order === "cancel marked first") marked();
      await flush();
      busy(sid, request);
      await flush();
      if (order !== "cancel marked first") marked();
      idle(2);
      await flush();
      busy(sid, request);
      idle(3);
      await flush();
      assert.deepEqual(frames().map(f => f.text), ["draft", "next"]);
      assert.equal(pendingUserText.getPendingUserRequestId(sid), frames()[1].client_request_id);
      assert.deepEqual(counts, { ack: 0, reject: 1 });
      assert.equal(message(pending)?.status, "error");
      assert.equal(stopPending(sid), false);
      assert.equal(runtimeState._optimisticStops[sid], undefined);
      assert.equal(useSendQueue.getState().queues[sid]?.length ?? 0, 0);
    });
  }

  test("a busy refusal cannot erase a new Stop made before the next microtask", async t => {
    const sid = refusalSession(t, "local_busy-stop-replacement");
    const first = sendTracked(sid);
    stopSession(sid, () => true);
    busy(sid, first.request);
    const next = sendTracked(sid, "new request");
    stopSession(sid, () => true);
    busy(sid, first.request);
    await flush();
    assert.equal(runtimeState._optimisticStops[sid]?.clientRequestId, next.request);
    assert.equal(stopPending(sid), true);
    assert.deepEqual(first.counts, { ack: 0, reject: 1 });
    assert.deepEqual(next.counts, { ack: 0, reject: 0 });
  });

  test("a busy refusal needs a pending owner before it can queue text", async t => {
    const sid = refusalSession(t, "local_unowned-busy");
    busy(sid, undefined, "orphaned");
    await flush();
    assert.equal(useSendQueue.getState().queues[sid]?.length ?? 0, 0);
  });

  test("a busy refusal of an ordinary send retries once ahead of later messages", async t => {
    const sid = refusalSession(t, "local_ordinary-busy");
    const { request, frames, counts } = sendTracked(sid);
    enqueueNext(sid);
    busy(sid, request);
    busy(sid, request);
    socket.receive({ type: "run_state", data: { session_id: sid, run_seq: 1, run_active: false } });
    await flush();
    assert.deepEqual(frames().map(f => f.text), ["draft", "draft"]);
    assert.deepEqual(counts, { ack: 0, reject: 0 });
    assert.deepEqual(useSendQueue.getState().queues[sid].map(r => r.text), ["next"]);
  });

  test("an uncorrelated busy refusal cannot consume a pending request or its Stop", async t => {
    const sid = refusalSession(t, "local_unkeyed-busy");
    const { request, counts } = sendTracked(sid);
    stopSession(sid, () => true);
    busy(sid, undefined, "old text");
    await flush();
    assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
    assert.equal(runtimeState._optimisticStops[sid]?.clientRequestId, request);
    assert.deepEqual(counts, { ack: 0, reject: 0 });
    assert.equal(useSendQueue.getState().queues[sid]?.length ?? 0, 0);
  });

  test("a stopped busy refusal asks for authoritative state before a waiting queue resumes", async t => {
    const sid = refusalSession(t, "local_probe-busy");
    const { request, frames } = sendTracked(sid);
    stopSession(sid, () => true);
    enqueueNext(sid);
    const removed = useSendQueue.getState().enqueue(sid, {
      text: "remove this", thinking: "medium", webSearchEnabled: false, background: false,
    });
    await flush();
    busy(sid, request);
    await flush();
    assert.equal(stopPending(sid), false);
    // Removing another item also asks the queue to drain. It cannot
    // release the wait for the turn reported by the Worker.
    assert.ok(store().runningTasks[sid]);
    assert.equal(store().runningTasks[sid].client_request_id, undefined);
    assert.equal(useSendQueue.getState().removeDraft(sid, removed), true);
    await flush();
    assert.equal(frames().length, 1);
    assert.equal(socket.frames.filter(f => f.action === "get_run_state" && f.session_id === sid).length, 1);
    // A lost probe response is recoverable. A clear without a matching
    // identity asks again and cannot drain the queue by itself.
    socket.receive({ type: "running_task_clear", data: {
      session_id: sid, run_seq: 1, msg_id: "other", execution_id: "other",
    } });
    await flush();
    assert.equal(frames().length, 1);
    assert.equal(socket.frames.filter(f => f.action === "get_run_state" && f.session_id === sid).length, 2);
    socket.receive({ type: "run_state", data: { session_id: sid, run_seq: 2, run_active: true,
      run_task: { msg_id: "older", execution_id: "older-execution", session_id: sid } } });
    await flush();
    assert.equal(store().runningTasks[sid].execution_id, "older-execution");
    assert.equal(frames().length, 1);
    socket.receive({ type: "run_state", data: { session_id: sid, run_seq: 3, run_active: false } });
    await flush();
    assert.deepEqual(frames().map(f => f.text), ["draft", "next"]);
  });

  for (const row of [true, false]) {
    test("a definitive refusal releases a stopped request " + (row ? "with" : "without") + " a response id", async t => {
      const sid = refusalSession(t, "local_stopped-rejected-" + row);
      const { request, frames, counts } = sendTracked(sid);
      stopSession(sid, () => true);
      enqueueNext(sid);
      await flush();
      socket.receive({ type: "chat_response", data: {
        type: "error", session_id: sid, client_request_id: request, code: "invalid_request",
        ...(row ? { msg_id: "invalid-" + sid } : {}), content: "Request refused",
      } });
      await flush();
      assert.deepEqual(counts, { ack: 0, reject: 1 });
      assert.equal(stopPending(sid), false);
      assert.equal(runtimeState._optimisticStops[sid], undefined);
      assert.deepEqual(frames().map(f => f.text), ["draft", "next"]);
    });
  }

  test("a stopped queued send remains recoverable after a busy refusal and explicit retry gets a new id", async t => {
    const sid = refusalSession(t, "local_stopped-queued-busy");
    runtimeState.currentSessionId = sid;
    const queue = useSendQueue.getState();
    const enqueue = text => queue.enqueue(sid, { text, thinking: "medium", webSearchEnabled: false, background: false });
    const sent = () => socket.frames.filter(f => f.action === "chat" && f.session_id === sid);
    const idle = seq => socket.receive({ type: "run_state", data: {
      session_id: sid, run_seq: seq, run_active: false, run_task: null, running_branches: [],
    } });
    const id = enqueue("draft");
    queue.drain(sid);
    const request = pendingUserText.getPendingUserRequestId(sid);
    stopSession(sid, () => true);
    enqueue("next");
    await flush();
    busy(sid, request);
    await flush();
    idle(1);
    await flush();
    assert.deepEqual(sent().map(f => f.text), ["draft", "next"]);
    const recovered = useSendQueue.getState().queues[sid][0];
    assert.equal(recovered.id, id);
    assert.ok(recovered.deliveryError);
    forget(sid);
    store().setRunningTaskFor(sid, null, "never");
    queue.retryDraft(sid, id);
    await flush();
    assert.deepEqual(sent().map(f => f.text), ["draft", "next", "draft"]);
    assert.notEqual(sent()[2].client_request_id, request);
  });

  test("a busy refusal cannot retry a request whose execution arrived before its ACK", async t => {
    const sid = refusalSession(t, "local_run-before-busy");
    const { request, frames, counts } = sendTracked(sid);
    const task = { session_id: sid, client_request_id: request, msg_id: "server-message", execution_id: "executing", status_version: 1 };
    stopSession(sid, () => true);
    socket.receive({ type: "run_state", data: { session_id: sid, run_active: true, run_task: task, run_seq: 1 } });
    await flush();
    busy(sid, request);
    await flush();
    assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
    socket.receive({ type: "chat_ack", data: task });
    socket.receive({ type: "run_state", data: { session_id: sid, run_active: false, run_task: null, run_seq: 2 } });
    await flush();
    assert.deepEqual(counts, { ack: 1, reject: 0 });
    assert.equal(frames().length, 1);
    assert.equal(useSendQueue.getState().queues[sid]?.length ?? 0, 0);
  });

  test("a busy refusal cannot turn a recording into an automatic plain text send", async t => {
    const sid = refusalSession(t, "local_recorded-busy");
    let rejected = 0;
    assert.ok(sendChatMessage({ text: "recorded", sessionId: sid, thinking: "medium", webSearchEnabled: false,
      recording: "recording-fixture", hasAttachments: false, onReject: () => { rejected++; } }));
    busy(sid, pendingUserText.getPendingUserRequestId(sid), "recorded");
    await flush();
    assert.equal(rejected, 1);
    assert.equal(useSendQueue.getState().queues[sid]?.length ?? 0, 0);
  });

  test("send admission releases a command without an optimistic row on disconnect", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const sid = "local_command-no-rows";
    runtimeState.currentSessionId = sid;
    let rejects = 0;
    assert.equal(sendChatMessage({
      text: "/rename New title", sessionId: sid, thinking: "medium", webSearchEnabled: false,
      bubble: false, onReject: () => rejects++,
    }), true);
    assert.equal(store().messageOrder[sid], undefined);
    assert.equal(pendingUserText.hasPendingUserText(sid), true);
    const { settleSendsOnDisconnect } = await import("../../../lib/net/ws/unacked-sends.ts");
    settleSendsOnDisconnect();
    assert.equal(rejects, 1);
    assert.equal(pendingUserText.hasPendingUserText(sid), false);
    assert.equal(pendingUserText.hasPendingFirstAck(sid), false);
    assert.equal(store().runningTasks[sid], undefined);
    t.mock.timers.tick(30000);
    assert.equal(rejects, 1);
  });

  test("only a correlated operation_error can mark this send unconfirmed", async () => {
    const sid = "local_dispatcher-error";
    const { counts, frames, pending, request } = sendTracked(sid);
    const fail = fields => socket.receive({ type: "operation_error", data: {
      action: "chat", session_id: sid, code: "handler_error", ...fields,
    } });
    const transport = frames()[0].request_id;
    for (const other of [{ request_id: "stale" }, {}, { request_id: request }, { request_id: "other", client_request_id: request },
      { request_id: transport, client_request_id: "foreign" }, { session_id: "elsewhere", request_id: transport }]) {
      fail(other);
      await flush();
      assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
      assert.equal(selectRow(sid, pending)(store()).status, "pending");
      assert.deepEqual(counts, { ack: 0, reject: 0 });
    }
    assert.notEqual(transport, request, "a transmission has an id of its own");
    fail({ request_id: transport });
    fail({ request_id: transport });
    await flush();
    assert.equal(selectRow(sid, pending)(store()).errorReason, "unconfirmed");
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(frames().length, 1);
    assert.deepEqual(counts, { ack: 0, reject: 1 });
  });

  const reads = sid => socket.frames.filter(f => f.action === "load_session" && f.session_id === sid);
  const loaded = (sid, load, read) => socket.receive({ type: "session_loaded", data: {
    id: sid, request_id: load.request_id, run_active: false, ...read,
  } });

  test("a matching terminal receipt after an ordinary ACK settles only that execution and preserves the next draft", async () => {
    const sid = "established-ack-first";
    const { receipt, counts, request } = sendTracked(sid);
    const ack = {
      session_id: sid, client_request_id: request, msg_id: "original-" + sid, execution_id: "exec-" + sid,
      status_version: 2, first_read: readFor(sid, request, 3),
    };
    socket.receive({ type: "chat_ack", data: ack });
    await flush();
    assert.equal(store().runningTasks[sid]?.execution_id, ack.execution_id);
    store().setComposerSettings({ agentInvocation: { agentId: "next-agent" } }, sid);
    for (const mismatch of [
      { status: "running" }, { client_request_id: "foreign" }, { original_msg_id: "other" },
      { execution_id: "another" }, { status_version: 1 }, { status_version: undefined },
    ]) receipt("request_admitted", mismatch);
    await flush();
    assert.equal(store().runningTasks[sid]?.execution_id, ack.execution_id);
    assert.equal(reads(sid).length, 0);
    receipt("request_admitted");
    receipt("request_admitted");
    await flush();
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(reads(sid).length, 1);
    loaded(sid, reads(sid)[0], readFor(sid, request, 5, "complete"));
    await flush();
    assert.equal(reads(sid).length, 1);
    assert.equal(selectRow(sid, "answer-" + sid)(store())?.content, "complete");
    assert.equal(store().composerSettingsBySession[sid]?.agentInvocation?.agentId, "next-agent");
    assert.deepEqual(counts, { ack: 1, reject: 0 });
  });

  for (const source of ["execution.updated", "running_task_clear"]) {
    test("a terminal receipt recovers the transcript once after " + source, async () => {
      const sid = "established-cleared-" + source;
      const { receipt, request, counts } = sendTracked(sid);
      const task = { session_id: sid, client_request_id: request, msg_id: "original-" + sid, execution_id: "exec-" + sid };
      socket.receive({ type: "chat_ack", data: { ...task, status_version: 2, first_read: readFor(sid, request, 3) } });
      await flush();
      socket.receive(source === "running_task_clear"
        ? { type: source, data: { ...task, run_seq: 9 } }
        : { type: source, execution: { session_id: sid, execution_id: task.execution_id,
          status: "completed", status_version: 3, event_sequence: 7, display: { user_message_id: task.msg_id } } });
      await flush();
      assert.equal(store().runningTasks[sid], undefined);
      for (const mismatch of [{ client_request_id: "wrong" }, { original_msg_id: "wrong" }, { execution_id: "wrong" }]) {
        receipt("request_admitted", mismatch);
      }
      if (source === "execution.updated") receipt("request_admitted", { status_version: 2 });
      await flush();
      assert.equal(reads(sid).length, 0);
      receipt("request_admitted");
      receipt("request_admitted");
      await flush();
      assert.equal(reads(sid).length, 1);
      loaded(sid, reads(sid)[0], readFor(sid, request, 5, "complete"));
      receipt("request_admitted");
      await flush();
      assert.equal(reads(sid).length, 1);
      assert.equal(selectRow(sid, "answer-" + sid)(store())?.content, "complete");
      assert.deepEqual(counts, { ack: 1, reject: 0 });
    });
  }

  test("a terminal receipt cannot revive a superseded send after the newer turn clears", async () => {
    const sid = "established-superseded";
    const acknowledge = async (request, msg, execution, seq) => {
      const task = { session_id: sid, client_request_id: request, msg_id: msg, execution_id: execution };
      socket.receive({ type: "chat_ack", data: { ...task, status_version: 1 } });
      await flush();
      socket.receive({ type: "running_task_clear", data: { ...task, run_seq: seq } });
      await flush();
    };
    const old = sendTracked(sid);
    await acknowledge(old.request, "original-" + sid, "exec-" + sid, 1);
    const next = sendTracked(sid, "second");
    old.receipt("request_admitted");
    await flush();
    assert.equal(pendingUserText.getPendingUserRequestId(sid), next.request);
    await acknowledge(next.request, "u2", "e2", 2);
    old.receipt("request_admitted");
    await flush();
    assert.equal(reads(sid).length, 0);
    next.receipt("request_admitted", { original_msg_id: "u2", execution_id: "e2" });
    await flush();
    assert.equal(reads(sid).length, 1);
    assert.deepEqual(next.counts, { ack: 1, reject: 0 });
  });

  for (const [source, order] of [
    ["execution.updated", "after ACK"], ["execution.updated", "before ACK"], ["execution.updated", "without ACK"],
    ["running_task", "after ACK"], ["running_task", "before ACK"], ["running_task", "before Stop"],
    ["running_task", "with request"], ["run_state", "before Stop"], ["request_admitted", "after ACK"],
  ]) {
    test("Stop rejects a stale terminal receipt after " + source + " " + order, async () => {
      const sid = "established-hold-revision-" + source + "-" + order.replaceAll(" ", "-");
      const { request, receipt, frames, counts } = sendTracked(sid);
      const task = { session_id: sid, msg_id: "original-" + sid, execution_id: "exec-" + sid };
      const ack = async () => {
        socket.receive({ type: "chat_ack", data: { ...task, client_request_id: request, status_version: 2 } });
        if (source !== "run_state") await flush();
      };
      const update = async () => {
        const run = { ...task, status_version: 4, run_seq: 2 };
        if (source === "request_admitted") {
          receipt(source, { status: "running", status_version: 4 });
        } else if (source === "execution.updated") {
          socket.receive({ type: source, execution: { session_id: sid, execution_id: task.execution_id,
            status: "running", status_version: 4, event_sequence: 8 } });
        } else if (source === "run_state") {
          socket.receive({ type: source, data: { session_id: sid, run_active: true, run_task: run, run_seq: 2 } });
        } else {
          socket.receive({ type: source, data: order === "with request" ? { ...run, client_request_id: request } : run });
        }
        // A run snapshot can share a delivery batch with the ACK and receipt.
        if (source !== "run_state") await flush();
      };
      try {
        if (order === "after ACK") await ack();
        if (order === "before Stop") await update();
        stopSession(sid, () => true);
        useSendQueue.getState().enqueue(sid, { text: "next", thinking: "medium", webSearchEnabled: false, background: false });
        if (order !== "before Stop") await update();
        if (order === "before ACK" || order === "before Stop") await ack();
        receipt("request_admitted", { status: "cancelled", status_version: 3 });
        await flush();
        assert.ok(stopPending(sid));
        assert.equal(frames().length, 1);
        assert.equal(reads(sid).length, 0);
        receipt("request_admitted", { status: "cancelled", status_version: 5 });
        await flush();
        assert.ok(!stopPending(sid));
        assert.equal(frames().length, 2);
        assert.equal(reads(sid).length, 1);
        assert.deepEqual(counts, { ack: 1, reject: 0 });
      } finally {
        forget(sid);
        releaseStopHold(sid, false);
      }
    });
  }

  test("a terminal receipt recovers the original answer once, even after changing sessions", async () => {
    const sid = "local_receipt-repair";
    const { receipt, counts, request, frames } = sendTracked(sid);
    receipt("request_admitted");
    receipt("request_admitted");
    await flush();
    assert.equal(reads(sid).length, 1);
    assert.ok(!socket.frames.some(f => f.session_id === sid && f.action === "list_branches"),
      "the recovery read includes branches");
    const other = "local_after-receipt";
    runtimeState.currentSessionId = other;
    store().setCurrentConv(other);
    loaded(sid, reads(sid)[0], readFor(sid, request, 5, "recovered"));
    await flush();
    const answer = () => selectRow(sid, "answer-" + sid)(store())?.content;
    assert.equal(answer(), "recovered");
    assert.equal(runtimeState.currentSessionId, other);
    assert.equal(store().currentSessionId, other);
    assert.equal(reads(sid).length, 1);
    store().setComposerSettings({ agentInvocation: { agentId: "new-draft" } }, sid);
    const late = () => socket.receive({ type: "chat_ack", data: {
      session_id: sid, client_request_id: request, msg_id: "original-" + sid, execution_id: "exec-" + sid,
      status_version: 1, first_read: readFor(sid, request, 3),
    } });
    const sentBefore = socket.frames.length;
    late();
    await flush();
    assert.equal(answer(), "recovered");
    assert.equal(runtimeState.currentSessionId, other);
    assert.equal(store().currentSessionId, other);
    assert.equal(store().composerSettingsBySession[sid]?.agentInvocation?.agentId, "new-draft");
    assert.equal(store().runningTasks[sid], undefined);
    assert.deepEqual(counts, { ack: 1, reject: 0 });
    assert.deepEqual(socket.frames.slice(sentBefore).filter(f => f.session_id === sid), []);
    assert.equal(frames().length, 1);
    const next = sendTracked(sid, "next");
    late();
    await flush();
    assert.equal(answer(), "recovered");
    assert.equal(pendingUserText.getPendingUserRequestId(sid), next.request);
    assert.equal(store().runningTasks[sid]?.client_request_id, next.request);
    assert.deepEqual(next.counts, { ack: 0, reject: 0 });
    forget(sid);
    store().setRunningTaskFor(sid, null, "always");
  });

  test("a delayed ACK with an older window has no side effects even without a terminal event", async () => {
    const sid = "established-late-read";
    const { applyFirstRead } = await import("../../../lib/runtime-bridge/session/transcript-updates.ts");
    const old = {
      session_id: sid, client_request_id: "previous", msg_id: "original-" + sid, execution_id: "exec-" + sid,
      status_version: 1, first_read: readFor(sid, "previous", 3),
    };
    applyFirstRead(sid, readFor(sid, "previous", 5, "complete"));
    store().setComposerSettings({ agentInvocation: { agentId: "future" } }, sid);
    const before = socket.frames.length;
    socket.receive({ type: "chat_ack", data: old });
    await flush();
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(store().composerSettingsBySession[sid]?.agentInvocation?.agentId, "future");
    assert.equal(selectRow(sid, "answer-" + sid)(store())?.content, "complete");
    assert.deepEqual(socket.frames.slice(before).filter(f => f.session_id === sid), []);
  });

  test("a correlated older session load retires its request without replacing newer rows or losing a refresh", async () => {
    const sid = "local_regressed-load";
    const { requestSessionLoad } = await import("../../../lib/runtime-bridge/session/session-load.ts");
    const { applyFirstRead } = await import("../../../lib/runtime-bridge/session/transcript-updates.ts");
    const { useSessionHistory } = await import("../../../lib/chat/history/session-history.ts");
    const load = () => requestSessionLoad({ action: "load_session", session_id: sid }, true);
    load();
    load();
    applyFirstRead(sid, readFor(sid, "r", 5, "current"));
    assert.equal(reads(sid).length, 1);
    loaded(sid, reads(sid)[0], readFor(sid, "r", 3));
    await flush();
    assert.equal(selectRow(sid, "answer-" + sid)(store())?.content, "current");
    assert.equal(useSessionHistory.getState().pages[sid].revision, 5);
    assert.equal(reads(sid).length, 2);
    loaded(sid, reads(sid)[1], readFor(sid, "r", 6, "updated"));
    await flush();
    assert.equal(selectRow(sid, "answer-" + sid)(store())?.content, "updated");
    assert.equal(useSessionHistory.getState().pages[sid].revision, 6);
  });

  test("send admission resolves the original row once without starting a completed execution", async () => {
    const sid = "local_admitted-replay";
    const { receipt, counts, frames, pending } = sendTracked(sid);
    receipt("request_admitted");
    receipt("request_admitted");
    await flush();
    assert.deepEqual(counts, { ack: 1, reject: 0 });
    assert.equal(frames().length, 1);
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(pendingUserText.hasPendingUserText(sid), false);
    assert.equal(selectRow(sid, pending)(store()), undefined);
    assert.equal(selectRow(sid, "envelope-" + sid)(store()), undefined);
    assert.equal(selectRow(sid, "original-" + sid)(store())?.content, "draft");
  });

  test("send admission preserves the real foreground owner and ignores stale responses", async () => {
    const sid = "local_receipt-owner";
    const { receipt, counts, request } = sendTracked(sid);
    for (const code of ["request_pending", "request_admitted", "request_conflict", "handler_error"]) {
      receipt(code, { client_request_id: "other" });
      await flush();
      assert.equal(store().runningTasks[sid]?.client_request_id, request);
      assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
    }
    const current = { session_id: sid, msg_id: "live", execution_id: "live-exec" };
    store().setRunningTaskFor(sid, current);
    receipt("request_admitted", { status: "running" });
    await flush();
    assert.deepEqual(counts, { ack: 1, reject: 0 });
    assert.deepEqual(store().runningTasks[sid], current);
  });

  test("send admission conflicts restore the draft with no implicit retry", async () => {
    const sid = "local_conflict";
    const { receipt, counts, frames, pending } = sendTracked(sid);
    receipt("request_conflict", { content: "The original differs." });
    await flush();
    assert.deepEqual(counts, { ack: 0, reject: 1 });
    assert.equal(frames().length, 1);
    assert.equal(selectRow(sid, pending)(store())?.errorReason, "request_conflict");
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(selectRow(sid, "original-" + sid)(store()), undefined);
  });

  test("an unsupported socket cannot automatically replay a pending send", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const sid = refusalSession(t, "local_pending-unsupported");
    socket.receive({ type: "worker_capabilities", server: { capabilities: [] } });
    const { receipt, frames, request, pending, counts } = sendTracked(sid);
    receipt("request_pending", { original_msg_id: undefined, execution_id: undefined, retry_after_ms: 1000 });
    await new Promise(resolve => setImmediate(resolve));
    t.mock.timers.tick(1500);
    assert.deepEqual(frames().map(frame => frame.client_request_id), [request]);
    assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
    t.mock.timers.tick(30000);
    assert.deepEqual(counts, { ack: 0, reject: 1 });
    assert.equal(selectRow(sid, pending)(store())?.errorReason, "unconfirmed");
    assert.equal(frames().length, 1);
  });

  test("an acknowledgement on a different branch cannot bind the request or its execution", async (t) => {
    const sid = refusalSession(t, "local_pending-branch");
    store().setComposerSettings({ active_branch_id: "A" }, sid);
    const { receipt, request, counts } = sendTracked(sid);
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, client_request_id: request, admitted_branch_id: "B",
      execution_id: "unrelated-execution", msg_id: "unrelated-message", status_version: 10,
    } });
    receipt("request_admitted", { admitted_branch_id: "B", status_version: 9 });
    await flush();
    assert.deepEqual(counts, { ack: 0, reject: 0 });
    assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
    assert.equal(selectRow(sid, "unrelated-message")(store()), undefined);
    receipt("request_admitted", { admitted_branch_id: "A" });
    await flush();
    assert.deepEqual(counts, { ack: 1, reject: 0 });
  });

  test("send admission repeats only a pending immutable request once, then times out safely", async (t) => {
    socket.receive({ type: "worker_capabilities", server: { capabilities: ["repeat_send"] } });
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const sid = "local_pending-replay";
    const { receipt, counts, request, frames, pending } = sendTracked(sid);
    const waiting = () => receipt("request_pending", {
      execution_id: undefined, original_msg_id: undefined, status: undefined, retry_after_ms: 1000,
    });
    waiting();
    waiting();
    await new Promise(resolve => setImmediate(resolve));
    t.mock.timers.tick(999);
    assert.deepEqual(counts, { ack: 0, reject: 0 });
    assert.equal(frames().length, 1);
    assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
    t.mock.timers.tick(1);
    assert.equal(frames().length, 2);
    const [first, second] = frames();
    assert.notEqual(first.request_id, second.request_id, "each write is a transmission of its own");
    assert.deepEqual({ ...first, request_id: 0 }, { ...second, request_id: 0 }, "of the same message");
    waiting();
    await new Promise(resolve => setImmediate(resolve));
    t.mock.timers.tick(30000);
    assert.deepEqual(counts, { ack: 0, reject: 1 });
    assert.equal(frames().length, 2);
    assert.equal(selectRow(sid, pending)(store())?.errorReason, "unconfirmed");
    assert.equal(store().runningTasks[sid], undefined);
  });

  for (const outcome of ["ack", "stop", "connection closed"]) {
    test("send admission pending retry yields to " + outcome, async (t) => {
      t.mock.timers.enable({ apis: ["setTimeout"] });
      const sid = "local_pending-yields-" + outcome;
      socket.receive({ type: "worker_capabilities", server: { capabilities: ["repeat_send"] } });
      const { receipt, counts, request, frames } = sendTracked(sid);
      receipt("request_pending", {
        execution_id: undefined, original_msg_id: undefined, status: undefined, retry_after_ms: 1000,
      });
      await new Promise(resolve => setImmediate(resolve));
      assert.deepEqual(counts, { ack: 0, reject: 0 });
      if (outcome === "ack") socket.receive({ type: "chat_ack", data: {
        session_id: sid, msg_id: "user", execution_id: "accepted-" + sid, client_request_id: request,
      } });
      if (outcome === "stop") stopSession(sid, () => true);
      if (outcome === "connection closed") socket.readyState = 3;
      try {
        await new Promise(resolve => setImmediate(resolve));
        t.mock.timers.tick(30000);
        assert.equal(frames().length, 1);
        assert.equal(counts.ack, outcome === "ack" ? 1 : 0);
        assert.equal(pendingUserText.hasPendingUserText(sid), false);
      } finally {
        socket.readyState = 1;
        forget(sid);
        releaseStopHold(sid, false);
      }
    });
  }

  test("send admission keeps ownership through Stop and an immediate slash command", async () => {
    const sid = "established-stop";
    const { request, frames, counts } = sendTracked(sid);
    try {
      stopSession(sid, () => true);
      assert.equal(sendChatMessage({
        sessionId: sid, text: "/rename New", bubble: false, thinking: "medium", webSearchEnabled: false,
      }), false, "the slash command stays in the composer");
      assert.equal(frames().length, 1);
      assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
      socket.receive({ type: "chat_ack", data: {
        session_id: sid, msg_id: "stopped-user", client_request_id: request, execution_id: "stopped-exec",
      } });
      await flush();
      assert.deepEqual(counts, { ack: 1, reject: 0 });
      assert.equal(pendingUserText.hasPendingUserText(sid), false);
    } finally {
      forget(sid);
      releaseStopHold(sid, false);
    }
  });

  test("send admission protects an existing conversation from a duplicate submit before acknowledgement", async () => {
    const sid = "established-conversation";
    const { request, frames, counts } = sendTracked(sid);
    assert.equal(sendChatMessage({
      text: "different", sessionId: sid, thinking: "medium", webSearchEnabled: false,
    }), false, "leave the second draft with its composer");
    assert.equal(frames().length, 1);
    assert.equal(pendingUserText.getPendingUserRequestId(sid), request);
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, msg_id: "first", client_request_id: request, execution_id: "first-established",
    } });
    await flush();
    assert.deepEqual(counts, { ack: 1, reject: 0 });
  });

  test("send admission confirms an active receipt through ordered run state, not a display row", async () => {
    const sid = "local_durable-running";
    const { receipt, counts } = sendTracked(sid);
    const before = socket.frames.length;
    receipt("request_admitted", {status: "running"});
    await flush();
    assert.deepEqual(counts, { ack: 1, reject: 0 });
    assert.equal(store().runningTasks[sid]?.execution_id, undefined);
    assert.equal(socket.frames.slice(before).filter(f => f.action === "get_run_state" && f.session_id === sid).length, 1);
    socket.receive({ type: "run_state", data: { session_id: sid, run_active: true, run_seq: 1,
      run_task: { msg_id: "latest", execution_id: "real-exec", status_version: 4 } } });
    await flush();
    assert.equal(store().runningTasks[sid]?.execution_id, "real-exec");
  });

  test("send admission rejects a malformed receipt without consuming files", async () => {
    const sid = "local_incomplete";
    const { receipt, counts, pending } = sendTracked(sid);
    receipt("request_admitted", {original_msg_id: undefined});
    await flush();
    assert.deepEqual(counts, { ack: 0, reject: 1 });
    assert.equal(selectRow(sid, pending)(store())?.errorReason, "unconfirmed");
  });

  test("send admission conflicts park a queued draft for editing and refuse Retry", async () => {
    const sid = "established-conflict";
    runtimeState.currentSessionId = sid;
    const queue = useSendQueue.getState();
    const id = queue.enqueue(sid, { text: "draft", thinking: "medium", webSearchEnabled: false, background: false });
    queue.drain(sid);
    const frames = () => socket.frames.filter(f => f.action === "chat" && f.session_id === sid);
    const request = frames()[0].client_request_id;
    socket.receive({ type: "chat_response", data: {
      session_id: sid, type: "error", msg_id: "fresh-envelope", code: "request_conflict",
      client_request_id: request, content: "The request was used for a different message.",
    } });
    await flush();
    queue.retryDraft(sid, id);
    queue.drain(sid);
    assert.equal(frames().length, 1, "a conflict cannot be retried");
    assert.equal(useSendQueue.getState().queues[sid]?.[0].deliveryReason, "request_conflict");
    assert.ok(queue.beginEdit(sid, id));
    assert.ok(queue.updateDraft(sid, id, { text: "amended", images: [], docs: [] }));
    queue.drain(sid);
    assert.equal(frames().length, 2);
    assert.notEqual(frames()[1].client_request_id, request);
    assert.equal(frames()[1].text, "amended");
    forget(sid);
  });

  test("send admission does not resurrect a completed execution from its late ACK", async () => {
    const sid = "established-terminal";
    const { counts, receipt, request } = sendTracked(sid);
    receipt("request_admitted");
    await flush();
    assert.equal(store().runningTasks[sid], undefined);
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, client_request_id: request, msg_id: "original-" + sid, execution_id: "exec-" + sid, status_version: 1,
    } });
    await flush();
    assert.equal(store().runningTasks[sid], undefined);
    assert.deepEqual(counts, { ack: 1, reject: 0 });
  });

  for (const before of ["none", "running_task", "identified", "run_state", "early-identified", "early-task", "early-state", "ack", "early-ack"]) {
    test("send admission releases a matching Stop on a cancelled receipt after " + before, async () => {
      const sid = "established-cancelled-receipt-" + before;
      const { counts, receipt, frames, request } = sendTracked(sid);
      try {
        const stopAndQueue = () => {
          stopSession(sid, () => true);
          assert.ok(stopPending(sid));
          const queue = useSendQueue.getState();
          queue.enqueue(sid, { text: "next", thinking: "medium", webSearchEnabled: false, background: false });
        };
        if (!before.startsWith("early-")) stopAndQueue();
        if (before.endsWith("ack")) {
          socket.receive({ type: "chat_ack", data: {
            session_id: sid, client_request_id: request, msg_id: "original-" + sid, execution_id: "exec-" + sid,
            status_version: 2, first_read: readFor(sid, request, 3),
          } });
          await flush();
        } else if (before !== "none") {
          const task = {
            session_id: sid, msg_id: "original-" + sid, execution_id: "exec-" + sid,
            status_version: 1, run_seq: 1,
            ...(before === "running_task" || before === "early-task" ? {} : { client_request_id: request }),
          };
          socket.receive(before === "run_state" || before === "early-state"
            ? { type: "run_state", data: { session_id: sid, run_active: true, run_task: task, run_seq: 1 } }
            : { type: "running_task", data: task });
          await flush();
          assert.equal(frames().length, 1);
        }
        if (before.startsWith("early-")) stopAndQueue();
        if (before.endsWith("ack")) {
          assert.equal(store().runningTasks[sid], undefined);
          for (const mismatch of [
            { client_request_id: "other" }, { original_msg_id: "foreign" }, { execution_id: "another" },
            { status_version: 1 }, { status_version: undefined }, { status: "running" },
          ]) receipt("request_admitted", { status: "cancelled", ...mismatch });
          if (before === "early-ack") {
            // The execution may advance while cancellation is in flight.
            socket.receive({ type: "running_task", data: {
              session_id: sid, msg_id: "original-" + sid, execution_id: "exec-" + sid, client_request_id: request,
              status_version: 3, run_seq: 2,
            } });
            receipt("request_admitted", { status: "cancelled", status_version: 2 });
          }
          await flush();
          assert.ok(stopPending(sid));
          assert.equal(reads(sid).length, 0);
          assert.equal(frames().length, 1);
        }
        receipt("request_admitted", { status: "cancelled", status_version: 4 });
        await flush();
        assert.deepEqual(counts, { ack: 1, reject: 0 });
        assert.equal(stopPending(sid), false);
        assert.equal(frames().length, 2, "the newly free queue continues immediately");
        if (before.endsWith("ack")) {
          assert.equal(reads(sid).length, 1);
          receipt("request_admitted", { status: "cancelled" });
          loaded(sid, reads(sid)[0], readFor(sid, request, 5, "partial"));
          await flush();
          assert.equal(reads(sid).length, 1);
          assert.equal(selectRow(sid, "answer-" + sid)(store())?.content, "partial");
        }
        socket.receive({ type: "running_task_clear", data: {
          session_id: sid, execution_id: "exec-" + sid, msg_id: "original-" + sid, run_seq: 4,
        } });
        await flush();
        assert.equal(frames().length, 2);
        assert.equal(pendingUserText.getPendingUserRequestId(sid), frames()[1].client_request_id);
      } finally {
        forget(sid);
        releaseStopHold(sid, false);
      }
    });
  }

  test("send admission timeout keeps the same request ID for an explicit queue retry", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const sid = "existing-queue-receipt";
    socket.receive({ type: "worker_capabilities", server: { capabilities: ["repeat_send"] } });
    runtimeState.currentSessionId = sid;
    const queue = useSendQueue.getState();
    const id = queue.enqueue(sid, { text: "send only once", thinking: "medium", webSearchEnabled: false, background: false });
    queue.drain(sid);
    const frames = () => socket.frames.filter(f => f.action === "chat" && f.session_id === sid);
    assert.equal(frames().length, 1);
    const request = frames()[0].client_request_id;
    t.mock.timers.tick(30000);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(useSendQueue.getState().queues[sid]?.[0].deliveryError, true);
    queue.retryDraft(sid, id);
    queue.drain(sid);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(frames().map(f => f.client_request_id), [request, request]);
    forget(sid);
  });

  test("an older execution of the same message cannot replace or finish its retry", async () => {
    const sid = "routed-retry";
    runtimeState.currentSessionId = sid;
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "same", execution_id: "retry", status_version: 1 });
    socket.receive({ type: "execution.updated", execution: {
      execution_id: "previous", session_id: sid, status: "completed", status_version: 8, event_sequence: 8,
      display: { user_message_id: "same", assistant_message_id: "previous-reply" },
    } });
    await flush();
    assert.equal(store().runningTasks[sid]?.execution_id, "retry");
    assert.equal(store().runningTasks[sid]?.status_version, 1);
  });

  test("a stale ACK cannot consume the Stop belonging to the pending request", async () => {
    const sid = "local_pending-identity";
    runtimeState.currentSessionId = sid;
    assert.equal(sendChatMessage({ text: "new", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
    const requestId = pendingUserText.getPendingUserRequestId(sid);
    assert.ok(requestId);
    stopSession(sid, () => true);
    const held = runtimeState._optimisticStops[sid];
    assert.ok(held);
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, msg_id: "old", client_request_id: "an-older-message", execution_id: "old-exec",
    } });
    await flush();
    assert.equal(runtimeState._optimisticStops[sid], held);
    assert.equal(pendingUserText.getPendingUserRequestId(sid), requestId);
    assert.equal(store().runningTasks[sid], undefined);
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, msg_id: "new", client_request_id: requestId, execution_id: "new-exec",
    } });
    await flush();
    assert.equal(runtimeState._optimisticStops[sid], undefined);
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(runtimeState._optimisticCancels[held.commandId]?.task.execution_id, "new-exec");
    delete runtimeState._optimisticCancels[held.commandId];
    releaseStopHold(sid, false);
  });

  test("a stale ACK cannot bind the pending Agent or a different running task to a draft", async () => {
    const sid = "local_waiting-agent";
    runtimeState.currentSessionId = sid;
    assert.equal(sendChatMessage({ text: "new", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
    const requestId = pendingUserText.getPendingUserRequestId(sid);
    store().setComposerSettings({ agentInvocation: { agentId: "agent-next" } }, sid);
    const old = { session_id: sid, msg_id: "old", client_request_id: "other", execution_id: "other-owner" };
    socket.receive({ type: "chat_ack", data: old });
    socket.receive({ type: "running_task", data: { ...old, run_seq: 1 } });
    await flush();
    assert.equal(store().boundAgentBySession[sid], undefined);
    assert.equal(store().composerSettingsBySession[sid]?.agentInvocation?.agentId, "agent-next");
    assert.equal(store().runningTasks[sid]?.client_request_id, requestId);
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, msg_id: "new", client_request_id: requestId, execution_id: "agent-execution",
    } });
    await flush();
    assert.equal(store().boundAgentBySession[sid], "agent-next");
    assert.equal(store().runningTasks[sid]?.execution_id, "agent-execution");
  });

  test("a run state from before the send cannot clear a request waiting for its ACK", async () => {
    const sid = "local_waiting-for-ack";
    runtimeState.currentSessionId = sid;
    assert.equal(sendChatMessage({ text: "new", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
    const requestId = pendingUserText.getPendingUserRequestId(sid);
    assert.ok(requestId);
    socket.receive({ type: "run_state", data: { session_id: sid, run_seq: 1, run_active: false } });
    await flush();
    assert.equal(store().runningTasks[sid]?.client_request_id, requestId);
    socket.receive({ type: "chat_ack", data: {
      session_id: sid, msg_id: "new", client_request_id: requestId, execution_id: "ack-execution",
    } });
    await flush();
    assert.equal(store().runningTasks[sid]?.execution_id, "ack-execution");
  });

  for (const source of ["running_task", "run_state"]) {
    test(source + " binds a Stop of a message reservation once without cancelling the reply", async () => {
      const sid = "local_reserved-" + source;
      runtimeState.currentSessionId = sid;
      const task = { session_id: sid, msg_id: "user", reply_id: "reply" };
      socket.receive({ type: "running_task", data: { ...task, run_seq: 1 } });
      await flush();
      const before = socket.frames.length;
      stopSession(sid, () => assert.fail("unbound Stop must wait for the execution"));
      const canonical = { ...task, execution_id: "assigned-" + source, status_version: 7 };
      for (const seq of [2, 3]) {
        const data = source === "running_task"
          ? { ...canonical, run_seq: seq }
          : { session_id: sid, run_active: true, run_task: canonical, run_seq: seq };
        socket.receive({ type: source, data });
        await flush();
      }
      const cancels = socket.frames.slice(before).filter(f => f.action === "execution.cancel");
      assert.deepEqual(cancels.map(f => f.execution_id), [canonical.execution_id]);
      assert.equal(cancels[0].expected_version, 7);
      assert.equal(store().runningTasks[sid], undefined);
      assert.equal(runtimeState._optimisticStops[sid], undefined);
      delete runtimeState._optimisticCancels[cancels[0].command_id];
      releaseStopHold(sid, false);
    });
  }

  for (const source of ["clear", "idle state"]) {
    test(source + " settles a stopped reservation before the next send is acknowledged", async () => {
      const sid = "local_clear-reservation-" + source;
      runtimeState.currentSessionId = sid;
      const first = { session_id: sid, msg_id: "first", reply_id: "first-reply", run_seq: 1 };
      socket.receive({ type: "running_task", data: first });
      await flush();
      stopSession(sid, () => assert.fail("no execution yet"));
      assert.equal(runtimeState._optimisticStops[sid]?.targetMessageId, "first");
      socket.receive(source === "clear"
        ? { type: "running_task_clear", data: { session_id: sid, msg_id: "first", run_seq: 2 } }
        : { type: "run_state", data: { session_id: sid, run_active: false, run_seq: 2 } });
      await flush();
      assert.equal(stopPending(sid), false);
      assert.equal(sendChatMessage({ text: "next", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
      const requestId = pendingUserText.getPendingUserRequestId(sid);
      socket.receive({ type: "chat_ack", data: {
        session_id: sid, client_request_id: requestId, msg_id: "next", execution_id: "next-" + source,
      } });
      await flush();
      assert.equal(store().runningTasks[sid]?.execution_id, "next-" + source);
      assert.equal(runtimeState._optimisticStops[sid], undefined);
      assert.equal(pendingUserText.hasPendingUserText(sid), false);
    });
  }

  for (const source of ["running_task", "chat_ack", "run_state"]) {
    test(source + " identifies the exact Stop hold before any other execution can clear it", async () => {
      const sid = "local_bound-hold-" + source;
      runtimeState.currentSessionId = sid;
      const first = { session_id: sid, msg_id: "first", reply_id: "first-reply" };
      socket.receive({ type: "running_task", data: { ...first, run_seq: 1 } });
      await flush();
      stopSession(sid, () => assert.fail("no execution yet"));
      const other = { session_id: sid, msg_id: "older", execution_id: "earlier" };
      const canonical = { ...first, execution_id: "bound-" + source, status_version: 3 };
      const data = source === "run_state"
        ? { session_id: sid, run_active: true, run_task: canonical, run_seq: 2 }
        : { ...canonical, run_seq: 2 };
      socket.receive({ type: source, data });
      await flush();
      assert.equal(stopPending(sid), true);
      socket.receive({ type: "running_task_clear", data: { ...other, run_seq: 3 } });
      await flush();
      assert.equal(stopPending(sid), true);
      socket.receive({ type: "running_task_clear", data: { ...canonical, run_seq: 4 } });
      await flush();
      assert.equal(stopPending(sid), false);
      const command = socket.frames.find(f => f.action === "execution.cancel" && f.execution_id === canonical.execution_id);
      assert.ok(command);
      delete runtimeState._optimisticCancels[command.command_id];
    });
  }

  test("a late running task and repeated ACK cannot revive a cancelled execution", async () => {
    const sid = "late-running-cancelled";
    runtimeState.currentSessionId = sid;
    const task = { session_id: sid, msg_id: "u", execution_id: "being-stopped", status_version: 1 };
    store().setRunningTaskFor(sid, task);
    let command;
    stopSession(sid, (payload) => { command = payload; return true; });
    socket.receive({ type: "running_task", data: { ...task, run_seq: 1 } });
    socket.receive({ type: "chat_ack", data: task });
    await flush();
    assert.equal(store().runningTasks[sid], undefined);
    delete runtimeState._optimisticCancels[command.command_id];
    releaseStopHold(sid, false);
  });

  test("a rejected Stop cannot replace a new pending send", async () => {
    const sid = "local_old-stop-rejection";
    runtimeState.currentSessionId = sid;
    const old = { session_id: sid, msg_id: "u-old", execution_id: "to-stop", status_version: 2 };
    store().setRunningTaskFor(sid, old);
    let command;
    stopSession(sid, (payload) => { command = payload; return true; });
    releaseStopHold(sid, false);
    assert.equal(sendChatMessage({ text: "new", sessionId: sid, thinking: "medium", webSearchEnabled: false }), true);
    const request = pendingUserText.getPendingUserRequestId(sid);
    chatHandlers.handleExecutionCommandUpdated({ command: {
      command_id: command.command_id, execution_id: old.execution_id, status: "rejected",
      latest_snapshot: { ...old, status: "running", status_version: 3 },
    } });
    assert.ok(request);
    assert.equal(store().runningTasks[sid]?.client_request_id, request);
    forget(sid);
  });

  test("a terminal execution update for the shown session finishes the running UI", async () => {
    const sid = "routed-terminal";
    runtimeState.currentSessionId = sid;
    store().setRunningTaskFor(sid, { session_id: sid, msg_id: "u", execution_id: "terminal-exec", status_version: 1 });
    runtimeState.isRunning = true;
    socket.receive({ type: "execution.updated", execution: {
      execution_id: "terminal-exec", session_id: sid, status: "completed", status_version: 2, event_sequence: 1,
    } });
    await flush();
    assert.equal(store().runningTasks[sid], undefined);
    assert.equal(runtimeState.isRunning, false);
  });
});
