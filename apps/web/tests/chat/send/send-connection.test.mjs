/**
 * What becomes of a submitted message, over the real socket hook, submit
 * hook, sender, send queue, frame handlers, transcript read and store: the
 * composer is free at once, the message stays in the send queue until the
 * Worker answers, and a repeat keeps its request id. The WebSocket and the attachment
 * hook are test doubles; the frames have the Worker's shapes
 * (openprogram/interfaces/server).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, afterEach, beforeEach, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({ transpileTs: true, stubs: {
  "@/components/ui/confirm-dialog": "export const confirmAction = async () => true; export const ConfirmDialog = () => null; export const ConfirmDialogHost = () => null;",
} });
installDom({ pathname: "/chat" });
globalThis.fetch = window.fetch = async () => new Response("{}", { status: 200 });

const connections = [];
globalThis.WebSocket = window.WebSocket = class FakeSocket extends EventTarget {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  readyState = 0;
  frames = [];
  constructor(url) { super(); this.url = url; connections.push(this); }
  send(wire) { if (wire !== "ping") this.frames.push(JSON.parse(wire)); }
  close() { this.readyState = 3; this.onclose?.({}); }
  receive(frame) { this.onmessage?.({ data: JSON.stringify(frame) }); }
};
globalThis.CloseEvent ??= class extends Event {};

const { createElement } = await import("react");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { useCenterTabs, isDraftSession } = await import("../../../lib/tabs/center-tabs-store.ts");
const { useSendQueue, enqueueMessage, forgetQueuedSends } = await import("../../../lib/chat/send/send-queue.ts");
const { useWaitingMessages, waitingIn } = await import("../../../lib/chat/send/waiting-messages.ts");
const { sendRefusalNotice } = await import("../../../lib/chat/send/send-refusal-notice.ts");
const { draftTab } = await import("../../../lib/tabs/center-tabs-persistence.ts");
const { newSession } = await import("../../../lib/runtime-bridge/session/conversations.ts");
const { useWS } = await import("../../../lib/net/ws/use-ws.ts");
const { useChatSubmit } = await import("../../../components/chat/composer/submit/use-chat-submit.ts");

const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 5)); };
const store = () => useSessionStore.getState();
const wire = () => connections.at(-1);
const frames = (action) => connections.flatMap((socket) => socket.frames).filter((frame) => frame.action === action);
const chats = () => frames("chat").slice(before);
const rows = () => (store().messageOrder[sid] ?? []).map((id) => store().rowsByView[sid][id]);
const queue = () => useSendQueue.getState().queues[sid] ?? [];
const waiting = () => waitingIn(sid)(useWaitingMessages.getState());
const row = () => queue().map((r) => [r.text, r.deliveryReason ?? null, r.request.outcome])[0];
const retry = () => act(() => useSendQueue.getState().retryDraft(sid, queue()[0].id));
const draft = () => store().composerDrafts[sid] ?? "";
const { cases: refusalCases, cases_after_repeat: repeatCases } = JSON.parse(readFileSync(new URL("../../../../../tests/fixtures/sending/refusal_frames.json", import.meta.url)));
/** The frames of a case as the Worker answers this send with. */
const answersTo = (frame, { frames: templates }, earlier = "earlier-transmission") => {
  const values = { $session: frame.session_id, $logical: frame.client_request_id, $transport: frame.request_id,
    $earlier: earlier, $other_session: "another-conversation", $other_logical: "another-send" };
  return JSON.parse(JSON.stringify(templates), (_key, value) => values[value] ?? value);
};
let sid, before, count = 0, view, socketView, attachments, files;

const doc = { id: "d1", filename: "a.txt", ext: "txt", sizeBytes: 3, content: "abc", dataB64: "YWJj", order: 0 };
const queued = (text) => ({ text, thinking: "medium", webSearchEnabled: false, background: false });
const running = () => ({ session_id: sid, msg_id: "m", execution_id: "e", status_version: 1 });

function Socket() { useWS(); return null; }
function Composer() {
  const input = useSessionStore((s) => s.composerDrafts[sid] ?? "");
  const isRunning = useSessionStore((s) => Boolean(s.runningTasks[sid]));
  const hook = useChatSubmit({
    bound: sid, input, activeChatKey: sid, currentSessionId: sid, isRunning,
    noEnabledModels: false, promptNeedModel() {}, send: () => true,
    setComposerInputFor: store().setComposerInputFor, setHistoryIndex() {},
    slash: { close() {}, runCommand: (text, { sendCommand, sendChat }) =>
      text.startsWith("/goal") ? (sendCommand(text) ? "ran" : "blocked")
        : text.startsWith("/task") ? (sendChat(text) ? "ran" : "blocked") : null },
    pendingImages: [], pendingDocs: attachments, ...files,
    thinking: "medium", webSearchEnabled: false, fastEnabled: false, fastSupported: false,
    dispatchFunction: () => false,
  });
  Composer.submit = hook.submit;
  return null;
}
async function act(run) { await view.act(async () => { await run(); await settle(); }); }
async function type(text) { await act(() => store().setComposerInputFor(sid, text)); }
async function submit(mode) {
  await view.rerender(createElement(Composer, { tick: count += 1 }));
  await act(() => Composer.submit(mode));
}
/** Type `text` and submit it, as Enter does. */
async function send(text, mode) { await type(text); await submit(mode); }

const both = ["repeat_send", "waiting_messages"];
const capabilities = (...names) => ({ type: "worker_capabilities", data: { protocol: 1 }, server: { capabilities: names } });
const chatFrame = (data) => ({ type: "chat_response", data: { session_id: sid, ...data } });
const refusal = (code, requestId, extra) => chatFrame({ type: "error", code, content: "refused",
  msg_id: `reply_${count += 1}`, client_request_id: requestId, ...extra });
const serverRow = (requestId, content) => ({ id: `m_${requestId}`, role: "user", content,
  status: "done", timestamp: 1, clientRequestId: requestId });
const announce = (...names) => act(() => wire().receive(capabilities(...names)));
/** The connection closes and, with `offline` false, a new one opens. */
async function drop({ offline = false } = {}) {
  const previous = wire();
  await act(() => previous.close());
  if (!offline) await reconnect(previous);
}
async function reconnect(previous) {
  await act(() => window.dispatchEvent(new Event("online")));
  assert.notEqual(wire(), previous, "the page reconnects");
  await act(() => { wire().readyState = 1; wire().onopen(); });
}
/** Answer the session read the client asked for last. */
async function read(...messages) {
  const request = wire().frames.findLast((frame) => frame.action === "load_session" && frame.session_id === sid);
  assert.ok(request, "the client read the conversation");
  await act(() => wire().receive({ type: "session_loaded",
    data: { id: sid, title: "chat", turns: messages.map((row) => ({ id: row.id, rows: [row] })),
      window: { head_id: messages.at(-1)?.id ?? null, revision: count += 1, before: null, after: null, start: 0, total: messages.length },
      run_active: false, request_id: request.request_id } }));
}
const update = (...list) => act(async () => {
  const { applyReadToView } = await import("../../../lib/chat/transcript/apply-read.ts");
  applyReadToView(sid, list);
});

beforeEach(async () => {
  sid = `s${count += 1}`;
  attachments = [];
  files = {
    clearAttachmentsAfterSubmit: (_owner, ids) => { attachments = attachments.filter((d) => !ids.docIds.includes(d.id)); },
  };
  if (!socketView) {
    socketView = await render(createElement(Socket));
    await socketView.act(async () => { await settle(); wire().readyState = 1; wire().onopen(); await settle(); });
  }
  store().upsertConversation({ id: sid, title: "chat" });
  store().setCurrentConv(sid);
  view = await render(createElement(Composer));
  await announce(...both);
  before = frames("chat").length;
});
afterEach(async () => {
  await view.unmount();
  forgetQueuedSends([sid]);
  store().setRunningTaskFor(sid, null);
  store().removeConversation(sid);
});
after(async () => { await socketView?.unmount(); });

const taken = (frame, extra) => act(() => wire().receive({ type: "chat_ack", data: { session_id: sid,
  client_request_id: frame.client_request_id, msg_id: `m_${frame.client_request_id}`, execution_id: `e_${count += 1}`, status_version: 1, ...extra } }));

test("the composer is free at once; the message leaves the queue with the Worker's answer", async () => {
  attachments = [doc];
  await send("hello");
  assert.equal(draft(), "");
  assert.deepEqual(attachments, []);
  const [frame] = chats();
  assert.equal(frame.wait, true);
  assert.equal(frame.attachments.length, 1);
  assert.deepEqual(queue().map((r) => [r.text, r.sending, r.request.requestId]), [["hello", true, frame.client_request_id]]);
  await taken(frame);
  assert.equal(queue().length, 0);
  assert.deepEqual(rows().filter((r) => r.role === "user").map((r) => r.content.includes("hello")), [true]);
});

test("during a run the message goes to the Worker, which keeps it: Enter for the running turn, the queue mode for its turn", async () => {
  await act(() => store().setRunningTaskFor(sid, running()));
  for (const [text, mode, now] of [["soon", "steer", true], ["later", "queue", undefined]]) {
    await send(text, mode);
    const frame = chats().at(-1);
    assert.deepEqual([frame.text, frame.wait, frame.now], [text, true, now]);
    const message = { id: `w_${text}`, client_request_id: frame.client_request_id, branch_id: null, text, state: "waiting" };
    await act(() => wire().receive({ type: "waiting_messages", data: { session_id: sid, revision: count += 1, messages: [...waiting(), message] } }));
    await act(() => wire().receive({ type: "chat_waiting", data: { session_id: sid, client_request_id: frame.client_request_id, message } }));
    assert.equal(queue().length, 0);
  }
  assert.deepEqual(waiting().map((message) => message.text), ["soon", "later"]);
  assert.deepEqual(rows(), [], "a message that waits has no bubble");
  assert.equal(store().runningTasks[sid].execution_id, "e");
});

test("accepted before the connection closed: the repeat names the same request and one row stays", async () => {
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  assert.deepEqual(row(), ["hello", "unconfirmed", "unanswered"]);
  assert.equal(draft(), "", "the text is in the queue, not back in the composer");
  await announce(...both);
  assert.deepEqual(chats().map((frame) => frame.client_request_id), [id, id]);
  await act(() => wire().receive(refusal("request_admitted", id, {
    execution_id: "e1", original_msg_id: `m_${id}`, status: "completed", status_version: 3, admitted_branch_id: "b1",
  })));
  assert.equal(queue().length, 0);
  await read(serverRow(id, "hello"));
  await act(() => store().setRunningTaskFor(sid, null));
  assert.deepEqual(rows().map((r) => [r.id, r.status]), [[`m_${id}`, "done"]]);
  await send("next");
  assert.equal(chats().at(-1).text, "next");
});

test("the server's row takes a message without an answer out of the queue", async () => {
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop({ offline: true });
  await update(serverRow(id, "hello"));
  assert.equal(queue().length, 0);
  await reconnect(connections.at(-1));
  await announce(...both);
  assert.equal(chats().length, 1);
});

test("a command without an answer is not sent again by itself, and Try again repeats its id", async () => {
  await send("/goal ship it");
  await drop();
  await announce(...both);
  assert.equal(chats().length, 1);
  assert.deepEqual(row(), ["/goal ship it", "unconfirmed", "unanswered"]);
  await retry();
  assert.equal(chats()[1].client_request_id, chats()[0].client_request_id);
});

test("a message written while there is no connection goes when the Worker is known", async () => {
  await drop({ offline: true });
  await send("hello");
  assert.equal(draft(), "");
  assert.equal(chats().length, 0);
  assert.deepEqual(row(), ["hello", null, "unsent"]);
  const id = queue()[0].request.requestId;
  await reconnect(connections.at(-1));
  assert.equal(chats().length, 0);
  await announce(...both);
  assert.deepEqual(chats().map((frame) => frame.client_request_id), [id]);
});

for (const answer of refusalCases) test(`an answer that is no acknowledgement: ${answer.name}`, async () => {
  attachments = [doc];
  const toasts = [];
  const note = (event) => toasts.push(event.detail.message);
  window.addEventListener("op:toast", note);
  try {
    await send("hello");
    await type("typed since");
    const frame = chats()[0];
    const ack = { execution_id: "e-sent" };
    if (answer.after_ack) await taken(frame, ack);
    for (const reply of answersTo(frame, answer)) await act(() => wire().receive(reply));
    assert.equal(chats().length, 1, "nothing is sent again by itself");
    assert.equal(draft(), "typed since");
    assert.doesNotMatch(JSON.stringify([store().rowsByView[sid], toasts]), /missing scope|not connected|Action failed/);
    if (answer.expect === "ignored") {
      if (answer.name !== "no action") assert.deepEqual(toasts, [], "nothing is said about a message that still waits");
      assert.ok(store().runningTasks[sid], "the send still waits, or runs");
      if (!answer.after_ack) {
        assert.equal(queue()[0].sending, true);
        await taken(frame, ack);
      }
      assert.equal(store().runningTasks[sid].execution_id, "e-sent");
      assert.equal(queue().length, 0);
      return;
    }
    assert.equal(store().runningTasks[sid], undefined);
    assert.deepEqual(queue().map((r) => [r.text, r.docs.map((d) => d.id), r.deliveryError]), [["hello", ["d1"], true]]);
    assert.equal(queue()[0].deliveryReason, answer.expect === "refused" ? answer.code : "unconfirmed");
    if (answer.expect === "refused") assert.ok(sendRefusalNotice(answer.code, (en) => en), "the queue says why in fixed words");
    assert.deepEqual(rows(), [], "the message is shown in the queue only");
    await retry();
    assert.equal(chats()[1].client_request_id === frame.client_request_id, answer.expect === "unknown",
      "only a send that may have run keeps its id");
    assert.notEqual(chats()[1].request_id, frame.request_id);
  } finally { window.removeEventListener("op:toast", note); }
});

test("each transmission of a send has its own request_id: a late answer to one before it says nothing", async () => {
  await send("hello");
  const first = chats()[0];
  assert.notEqual(first.request_id, first.client_request_id);
  await act(() => wire().receive(refusal("request_pending", first.client_request_id, { retry_after_ms: 100 })));
  await act(() => new Promise((resolve) => setTimeout(resolve, 150)));
  const second = chats()[1];
  assert.equal(chats().length, 2);
  assert.notEqual(second.request_id, first.request_id);
  assert.deepEqual({ ...second, request_id: 0 }, { ...first, request_id: 0 }, "the same message under the same id");
  const failed = (request_id) => act(() => wire().receive({ type: "operation_error",
    data: { action: "chat", session_id: sid, code: "handler_error", request_id } }));
  await failed(first.request_id);
  assert.equal(queue()[0].sending, true, "the repeat still waits for its own answer");
  await failed(second.request_id);
  assert.deepEqual(row(), ["hello", "unconfirmed", "unanswered"]);
});

for (const answer of repeatCases) for (const after of ["request_pending", "a lost connection"])
test(`a repeat after ${after}: ${answer.name}`, async () => {
  await send("hello");
  const first = chats()[0];
  if (after === "request_pending") {
    await act(() => wire().receive(refusal("request_pending", first.client_request_id, { retry_after_ms: 100 })));
    await act(() => new Promise((resolve) => setTimeout(resolve, 150)));
  } else {
    await drop();
    await announce(...both);
  }
  const second = chats()[1];
  assert.equal(second.client_request_id, first.client_request_id);
  for (const reply of answersTo(second, answer, first.request_id)) await act(() => wire().receive(reply));
  assert.equal(chats().length, 2, "nothing is sent again by itself");
  if (answer.expect === "ignored") {
    assert.equal(queue()[0].sending, true, "the repeat still waits for its own answer");
  } else {
    assert.deepEqual(row(), ["hello", "unconfirmed", "unanswered"], "the attempt before it may be running");
    await retry();
    assert.equal(chats()[2].client_request_id, first.client_request_id, "so the message keeps its id");
  }
});

test("an earlier Worker that keeps no messages: a repeat is a new request", async () => {
  await announce("other");
  await send("hello");
  const { client_request_id: id, request_id: _wire, ...fields } = chats()[0];
  assert.deepEqual(fields, { action: "chat", text: "hello", session_id: sid, wait: true, expected_branch_id: null,
    permission_mode: "inherit", service_tier: "default" });
  await drop();
  await announce("other");
  assert.equal(chats().length, 1, "it could run a second time there");
  await retry();
  assert.notEqual(chats()[1].client_request_id, id);
});

test("until the Worker says what it supports nothing goes; an answer without an announcement says it does not", async () => {
  await drop();
  await send("hello");
  // Sent to every client, so it says nothing about this socket's Worker.
  await act(() => wire().receive({ type: "run_state", broadcast: true, data: { session_id: sid, run_active: false } }));
  assert.equal(chats().length, 0);
  await act(() => wire().receive({ type: "run_state", data: { session_id: sid, run_active: false } }));
  assert.equal(chats().length, 1);
});

test("the first message of a New chat is sent again and its row is shown once", async () => {
  const local = sid = `local_${sid}`;
  await act(() => {
    const tab = draftTab(local);
    useCenterTabs.setState({ tabs: [tab], activeId: tab.id });
    newSession(local);
  });
  assert.equal(isDraftSession(local), true);
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce(...both);
  assert.equal(chats()[1].client_request_id, id);
  await act(() => wire().receive({ type: "sessions_list", data: [{ id: local, title: "chat", created_at: 1 }] }));
  await taken(chats()[1]);
  assert.equal(isDraftSession(local), false);
  await update(serverRow(id, "hello"));
  assert.equal(queue().length, 0);
  assert.deepEqual(rows().filter((r) => r.role === "user").map((r) => r.id), [`m_${id}`]);
});

test("the message is stored under its id before its first write", async () => {
  const { parseQueues } = await import("../../../lib/chat/send/queue-storage.ts");
  await send("hello");
  const [{ request }] = queue();
  const stored = Array.from({ length: localStorage.length }, (_, i) => localStorage.getItem(localStorage.key(i)));
  assert.ok(stored.some((text) => text.includes(request.requestId)));
  const [again] = parseQueues({ [sid]: JSON.parse(JSON.stringify(queue())) })[sid];
  assert.deepEqual([again.request, again.deliveryReason], [request, "unconfirmed"], "a reloaded page repeats it");
});

test("a conversation the server does not know now keeps its typed text, and only Try again sends its queue", async () => {
  await drop({ offline: true });
  await send("later");
  await type("half written");
  await reconnect(connections.at(-1));
  await act(() => wire().receive({ type: "operation_error", data: { action: "load_session", code: "session_not_found", session_id: sid } }));
  await announce(...both);
  assert.equal(draft(), "half written");
  assert.deepEqual(chats(), []);
  assert.deepEqual(queue().map((r) => [r.text, r.deliveryError]), [["later", true]]);
});

for (const where of ["here", "in another window"]) test(`deleting a conversation ${where} drops what is waiting, and nothing is sent to it`, async () => {
  const { forgetSessionAndRefocus } = await import("../../../lib/tabs/navigation/open-session.ts");
  await act(() => {
    store().setRunningTaskFor(sid, running());
    wire().receive({ type: "waiting_messages", data: { session_id: sid, revision: count += 1, messages: [{ id: "w1", text: "kept", state: "waiting" }] } });
    for (const text of ["one", "two"]) enqueueMessage(sid, queued(text));
  });
  const [frame] = chats();
  assert.equal(waiting().length, 1);
  await act(async () => {
    if (where === "here") forgetSessionAndRefocus(sid);
    else wire().receive({ type: "session_deleted", session_id: sid });
    wire().receive({ type: "running_task_clear", data: { session_id: sid, msg_id: "m", execution_id: "e" } });
  });
  await act(() => wire().receive(refusal("session_deleted", frame.client_request_id)));
  assert.equal(useSendQueue.getState().queues[sid], undefined);
  assert.deepEqual(waiting(), []);
  assert.equal(store().runningTasks[sid], undefined);
  assert.deepEqual(chats(), [frame]);
});
