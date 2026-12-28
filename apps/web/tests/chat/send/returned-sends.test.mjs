/**
 * A send whose connection closes before its answer, over the real socket
 * hook, submit hook, sender, queue, frame handlers, transcript read and
 * store: the content comes back, the server's row takes it away again, and an
 * unchanged resend keeps the request id. The WebSocket and the attachment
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
const { sendStops } = await import("../../../lib/chat/run/stop-records.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { useCenterTabs, isDraftSession } = await import("../../../lib/tabs/center-tabs-store.ts");
const { useSendQueue, enqueueMessage, forgetQueuedSends } = await import("../../../lib/chat/send/send-queue.ts");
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
const draft = () => store().composerDrafts[sid] ?? "";
const { cases: refusalCases, cases_after_repeat: repeatCases } = JSON.parse(readFileSync(new URL("../../../../../tests/fixtures/sending/refusal_frames.json", import.meta.url)));
/** The frames of a case as the Worker answers this send with. */
const answersTo = (frame, { frames: templates }, earlier = "earlier-transmission") => {
  const values = { $session: frame.session_id, $logical: frame.client_request_id, $transport: frame.request_id,
    $earlier: earlier, $other_session: "another-conversation", $other_logical: "another-send" };
  return JSON.parse(JSON.stringify(templates), (_key, value) => values[value] ?? value);
};
let sid, before, count = 0, view, socketView, attachments, options, files;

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
    dispatchFunction: () => false, ...options,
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
  attachments = []; options = {};
  files = {
    clearAttachmentsAfterSubmit: (_owner, ids) => { attachments = attachments.filter((d) => !ids.docIds.includes(d.id)); },
    detachAttachmentsForSubmit: (_owner, ids) => {
      const taken = attachments.filter((d) => ids.docIds.includes(d.id));
      attachments = attachments.filter((d) => !ids.docIds.includes(d.id));
      return { release() {}, restore: () => { attachments = [...taken, ...attachments]; } };
    },
    attachmentIds: () => attachments.map((d) => d.id),
  };
  if (!socketView) {
    socketView = await render(createElement(Socket));
    await socketView.act(async () => { await settle(); wire().readyState = 1; wire().onopen(); await settle(); });
  }
  store().upsertConversation({ id: sid, title: "chat" });
  store().setCurrentConv(sid);
  view = await render(createElement(Composer));
  await announce("repeat_send");
  before = frames("chat").length;
});
afterEach(async () => {
  await view.unmount();
  forgetQueuedSends([sid]);
  store().setRunningTaskFor(sid, null, "always");
  store().removeConversation(sid);
});
after(async () => { await socketView?.unmount(); });

test("accepted before the connection closed: after the reconnect one row, an empty composer and an empty queue", async () => {
  attachments = [doc];
  await send("hello");
  const id = chats()[0].client_request_id;
  assert.equal(draft(), "");
  await drop();
  assert.equal(draft(), "hello");
  assert.deepEqual(attachments.map((d) => d.id), ["d1"]);
  await announce("repeat_send");
  await read(serverRow(id, "hello"));
  assert.equal(draft(), "");
  assert.deepEqual(attachments, []);
  assert.equal(queue().length, 0);
  assert.deepEqual(rows().filter((row) => row.role === "user").map((row) => row.id), [`m_${id}`]);
  assert.equal(chats().length, 1);
});

test("closed before acceptance: text and files stay, the unedited resend repeats the id, an edited one has its own", async () => {
  attachments = [doc];
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce("repeat_send");
  await read(serverRow("other", "earlier"));
  assert.equal(draft(), "hello");
  assert.deepEqual(attachments, [doc]);
  await submit();
  assert.equal(chats()[1].client_request_id, id);
  assert.deepEqual(chats()[1].attachments, chats()[0].attachments);
  assert.equal(rows().filter((row) => row.localAnchor).length, 1, "the resend replaces the row that said Not sent");
  await drop();
  await announce("repeat_send");
  await send("hello, and more");
  assert.notEqual(chats()[2].client_request_id, id);
  await update(serverRow("other", "earlier"), serverRow(id, "hello"));
  await drop();
  assert.equal(draft(), "hello, and more");
});

test("an edited draft survives the server's row", async () => {
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await type("hello, and more");
  await announce("repeat_send");
  await read(serverRow(id, "hello"));
  assert.equal(draft(), "hello, and more");
});

test("editing the payload or controls makes a new send, switching branches alone cannot move a returned message", async () => {
  const ids = new Set();
  const again = async (change, repeats) => {
    await drop();
    await announce("repeat_send");
    const previous = chats().at(-1).client_request_id;
    await act(change);
    await submit();
    const next = chats().at(-1).client_request_id;
    assert.equal(next === previous, repeats);
    ids.add(next);
  };
  store().setComposerSettings({ active_branch_id: "b1" }, sid);
  await send("hello");
  await again(() => { store().setComposerSettings({ permission_mode: "ask" }, sid); }, true);
  await again(() => { store().setComposerSettings({ permission_mode: "bypass" }, sid); }, false);
  await again(() => { options = { thinking: "high" }; }, false);
  await again(() => { attachments = [doc]; }, false);
  await drop();
  await announce("repeat_send");
  const beforeSwitch = chats().length;
  const last = chats().at(-1).client_request_id;
  await act(() => { store().setComposerSettings({ active_branch_id: "b2", permission_mode: "ask" }, sid); });
  await submit();
  assert.equal(chats().length, beforeSwitch, "branch selection cannot move the original request");
  assert.equal(draft(), "hello");
  await send("hello on b2");
  assert.equal(chats().length, beforeSwitch + 1);
  assert.equal(chats().at(-1).expected_branch_id, "b2");
  assert.notEqual(chats().at(-1).client_request_id, last);
  ids.add(chats().at(-1).client_request_id);
  assert.equal(ids.size, 5);
});

test("a definite refusal gives the text back for a new send; an internal error keeps the id", async () => {
  await send("hello");
  const first = chats()[0].client_request_id;
  await act(() => wire().receive(refusal("send_not_saved", first, {
    execution_id: "e-unsaved", original_msg_id: "m-unsaved", status: "failed", status_version: 2,
  })));
  assert.equal(chats().length, 1, "the rejected request does not automatically repeat");
  assert.equal(queue().length, 0);
  assert.equal(draft(), "hello");
  await submit();
  const second = chats()[1].client_request_id;
  assert.notEqual(second, first);
  await act(() => wire().receive({ type: "operation_error", data: { action: "chat", session_id: sid,
    code: "handler_error", error: "failed", request_id: chats()[1].request_id, client_request_id: second } }));
  assert.equal(draft(), "hello");
  await submit();
  assert.equal(chats()[2].client_request_id, second);
});

for (const answer of refusalCases) test(`an answer that is no acknowledgement: ${answer.name}`, async () => {
  attachments = [doc];
  const toasts = [];
  const note = (event) => toasts.push(event.detail.message);
  window.addEventListener("op:toast", note);
  try {
    await send("hello");
    const frame = chats()[0];
    const ack = { session_id: sid, client_request_id: frame.client_request_id, msg_id: `m_${frame.client_request_id}`,
      execution_id: "e-sent", status_version: 1 };
    if (answer.after_ack) await act(() => wire().receive({ type: "chat_ack", data: ack }));
    for (const reply of answersTo(frame, answer)) await act(() => wire().receive(reply));
    const row = rows().find((item) => item.role === "user");
    assert.equal(chats().length, 1, "nothing is sent again by itself");
    assert.equal(queue().length, 0);
    assert.doesNotMatch(JSON.stringify([store().rowsByView[sid], toasts]), /missing scope|not connected|Action failed/);
    if (answer.expect === "ignored") {
      if (answer.name !== "no action") assert.deepEqual(toasts, [], "nothing is said about a message that still waits");
      assert.equal(draft(), "");
      assert.deepEqual(attachments, []);
      assert.notEqual(row.status, "error");
      assert.ok(store().runningTasks[sid], "the send still waits, or runs");
      if (!answer.after_ack) await act(() => wire().receive({ type: "chat_ack", data: ack }));
      assert.equal(store().runningTasks[sid].execution_id, "e-sent");
      await act(() => store().setRunningTaskFor(sid, null, "always"));
      return;
    }
    assert.equal(draft(), "hello");
    assert.deepEqual(attachments, [doc], "every file comes back once");
    assert.equal(store().runningTasks[sid], undefined);
    assert.deepEqual([row.status, row.errorReason], ["error", answer.expect === "refused" ? answer.code : "unconfirmed"]);
    if (answer.expect === "refused") {
      const { sendRefusalNotice } = await import("../../../lib/chat/send/send-refusal-notice.ts");
      assert.ok(sendRefusalNotice(row.errorReason, (en) => en), "the row says why in fixed words");
    }
    await submit();
    assert.equal(chats()[1].client_request_id === frame.client_request_id, answer.expect === "unknown",
      "only a send that may have run keeps its id");
    assert.notEqual(chats()[1].request_id, frame.request_id);
    await act(() => store().setRunningTaskFor(sid, null, "always"));
  } finally { window.removeEventListener("op:toast", note); }
});

test("a send refused after the user typed on comes back beside the new draft, as an item to edit", async () => {
  attachments = [doc];
  await send("hello");
  const later = { ...doc, id: "d2", filename: "b.txt" };
  attachments = [later];
  await type("something new");
  const [refused] = answersTo(chats()[0], refusalCases.find((item) => item.code === "forbidden"));
  await act(() => wire().receive(refused));
  await act(() => wire().receive(refused));
  assert.equal(draft(), "something new");
  assert.deepEqual(attachments, [later], "the refused files do not join the new message");
  assert.deepEqual(queue().map((row) => [row.text, row.docs.map((d) => d.id), row.deliveryError]), [["hello", ["d1"], true]]);
  assert.equal(chats().length, 1);
  assert.equal(useSendQueue.getState().beginEdit(sid, queue()[0].id), true);
});

test("a refused command without a message row is told in a notice, and returns to the composer", async () => {
  const toasts = [];
  const note = (event) => toasts.push(event.detail.message);
  window.addEventListener("op:toast", note);
  try {
    await send("/goal status");
    await act(() => wire().receive(answersTo(chats()[0], refusalCases.find((item) => item.code === "worker_stopping"))[0]));
    assert.equal(draft(), "/goal status");
    assert.equal(toasts.length, 1);
    assert.match(toasts[0], /restarting/);
  } finally { window.removeEventListener("op:toast", note); }
});

for (const [name, code] of [["access does not cover sending", "forbidden"], ["the Worker is stopping", "worker_stopping"]])
test(`a command given beside a running turn is told of its refusal and keeps its text (${code})`, async () => {
  const toasts = [];
  const note = (event) => toasts.push(event.detail.message);
  window.addEventListener("op:toast", note);
  try {
    await act(() => store().setRunningTaskFor(sid, running()));
    await send("/goal status");
    assert.equal(draft(), "");
    const frame = chats()[0];
    assert.equal(frame.client_request_id, undefined, "it does not take the place of a waiting send");
    const [reply] = answersTo({ ...frame, client_request_id: undefined }, refusalCases.find((item) => item.name === name));
    if (reply.data) delete reply.data.client_request_id;
    await act(() => wire().receive(reply));
    assert.equal(draft(), "/goal status");
    assert.equal(toasts.length, 1);
    assert.match(toasts[0], /^The message was not sent: /);
    assert.equal(store().runningTasks[sid].execution_id, "e", "the turn goes on");
  } finally { window.removeEventListener("op:toast", note); }
});

test("each transmission of a send has its own request_id: a late answer to one before it says nothing", async (t) => {
  await send("hello");
  const first = chats()[0];
  assert.notEqual(first.request_id, first.client_request_id);
  await act(() => wire().receive(refusal("request_pending", first.client_request_id, { retry_after_ms: 100 })));
  await act(() => new Promise((resolve) => setTimeout(resolve, 150)));
  const second = chats()[1];
  assert.equal(chats().length, 2);
  assert.notEqual(second.request_id, first.request_id);
  assert.deepEqual({ ...second, request_id: 0 }, { ...first, request_id: 0 }, "the same message under the same id");
  await act(() => wire().receive({ type: "operation_error",
    data: { action: "chat", session_id: sid, code: "handler_error", request_id: first.request_id } }));
  assert.equal(draft(), "", "the repeat still waits for its own answer");
  await act(() => wire().receive({ type: "operation_error",
    data: { action: "chat", session_id: sid, code: "handler_error", request_id: second.request_id } }));
  assert.equal(draft(), "hello");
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
    await announce("repeat_send");
    await submit();
  }
  const second = chats()[1];
  assert.equal(second.client_request_id, first.client_request_id);
  for (const reply of answersTo(second, answer, first.request_id)) await act(() => wire().receive(reply));
  assert.equal(chats().length, 2, "nothing is sent again by itself");
  if (answer.expect === "ignored") {
    assert.equal(draft(), "");
    assert.ok(store().runningTasks[sid], "the repeat still waits for its own answer");
  } else {
    assert.equal(draft(), "hello");
    assert.equal(rows().filter((row) => row.role === "user").at(-1).errorReason, "unconfirmed",
      "the attempt before it may be running");
    await submit();
    assert.equal(chats()[2].client_request_id, first.client_request_id, "so the message keeps its id");
  }
  await act(() => store().setRunningTaskFor(sid, null, "always"));
});

test("a send stopped before its answer is a new send when made again", async () => {
  await send("hello");
  sendStops[sid] = true;
  await drop();
  await announce("repeat_send");
  await submit();
  assert.notEqual(chats()[1].client_request_id, chats()[0].client_request_id);
});

test("request_admitted settles the resend: no error row, no returned text, no send left waiting", async () => {
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce("repeat_send");
  await submit();
  await act(() => wire().receive(refusal("request_admitted", id, {
    execution_id: "e1", original_msg_id: `m_${id}`, status: "completed", status_version: 3, admitted_branch_id: "b1",
  })));
  assert.equal(draft(), "");
  assert.deepEqual(rows().filter((row) => row.localAnchor), []);
  await read(serverRow(id, "hello"));
  await act(() => store().setRunningTaskFor(sid, null, "always"));
  assert.deepEqual(rows().map((row) => [row.id, row.status]), [[`m_${id}`, "done"]]);
  await send("next");
  assert.equal(chats().at(-1).text, "next", "the next message is not held behind the repeated one");
});

test("a Worker without repeat_send gets a new id each time and today's frame", async () => {
  await announce("other");
  await send("hello");
  const first = chats()[0];
  await drop();
  await announce("other");
  await submit();
  const second = chats()[1];
  assert.notEqual(second.client_request_id, first.client_request_id);
  const { client_request_id: firstId, request_id: firstWireId, ...fields } = first;
  const { client_request_id: secondId, request_id: secondWireId, ...sameFields } = second;
  assert.equal(new Set([firstWireId, firstId, secondWireId, secondId]).size, 4, "a transmission has an id of its own");
  assert.deepEqual(sameFields, fields);
  assert.deepEqual(fields, { action: "chat", text: "hello", session_id: sid, expected_branch_id: null,
    permission_mode: "inherit", service_tier: "default" });
  await act(() => store().setRunningTaskFor(sid, null, "always"));
});

test("until the Worker says what it supports a resend waits; an answer without an announcement says it does not", async () => {
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await submit();
  assert.equal(chats().length, 1);
  assert.deepEqual(queue().map((row) => [row.text, row.request.requestId]), [["hello", id]]);
  // Sent to every client, so it says nothing about this socket's Worker.
  await act(() => wire().receive({ type: "run_state", broadcast: true, data: { session_id: sid, run_active: false } }));
  assert.equal(chats().length, 1);
  assert.ok(wire().frames.some((frame) => frame.action === "get_run_state" && frame.session_id === sid));
  await act(() => wire().receive({ type: "run_state", data: { session_id: sid, run_active: false } }));
  assert.equal(chats().length, 2);
  assert.notEqual(chats()[1].client_request_id, id);
  await drop();
  await act(() => useSendQueue.getState().retryDraft(sid, queue()[0].id));
  assert.equal(chats().length, 2);
  await announce("repeat_send");
  await act(() => wire().receive({ type: "run_state", data: { session_id: sid, run_active: false } }));
  assert.equal(chats()[2].client_request_id, chats()[1].client_request_id);
});

for (const capability of ["repeat_send", "other"]) test(`a resend made while the reloaded turn runs waits in the queue under its id and is never steered (${capability})`, async () => {
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce(capability);
  await act(() => store().setRunningTaskFor(sid, running()));
  await submit("steer");
  assert.equal(chats().length, 1);
  assert.deepEqual(queue().map((row) => [row.text, row.request.requestId, Boolean(row.injecting)]), [["hello", id, false]]);
  await update(serverRow(id, "hello"));
  assert.equal(queue().length, 0, "the running turn was that send");
});

for (const capability of ["repeat_send", "other"]) test(
  `a returned send cannot be used as a reply to an open decision (${capability})`, async () => {
    await send("hello");
    const id = chats()[0].client_request_id;
    await drop();
    await announce(capability);
    const wait = { id: `wait-${sid}`, sessionId: sid, kind: "approval", prompt: "Allow?",
      options: [], allowedScopes: ["once"], executionId: "e", expectedVersion: 3, waitGeneration: 1 };
    await act(() => store().enqueueDecision(wait));
    const original = globalThis.fetch;
    const posted = [];
    globalThis.fetch = window.fetch = async (url, init) => {
      if (init?.body) posted.push(JSON.parse(init.body));
      return original(url, init);
    };
    try {
      await submit();
      assert.equal(posted.some((command) => command.action === "execution.wait.decline"), false);
      assert.equal(chats().length, 1, "no replacement is sent while a decision is open");
      assert.equal(draft(), "hello");
      await update(serverRow(id, "hello"));
      assert.equal(draft(), "", "the original receipt still owns this draft");
    } finally {
      globalThis.fetch = window.fetch = original;
      await act(() => store().dequeueDecision(wait.id));
    }
  },
);

test("a queued send that came back leaves the queue with the server's row, and Retry repeats its id until it is edited", async () => {
  const retry = () => act(() => useSendQueue.getState().retryDraft(sid, queue()[0].id));
  const edit = (text) => act(() => {
    useSendQueue.getState().beginEdit(sid, queue()[0].id);
    useSendQueue.getState().updateDraft(sid, queue()[0].id, { text });
  });
  await act(() => { enqueueMessage(sid, queued("queued")); useSendQueue.getState().drain(sid); });
  const id = chats()[0].client_request_id;
  await drop();
  await announce("repeat_send");
  assert.deepEqual(queue().map((row) => [row.text, row.deliveryError]), [["queued", true]]);
  await edit("queued");
  if (chats().length === 1) await retry();
  assert.equal(chats()[1].client_request_id, id);
  await drop();
  await announce("repeat_send");
  await act(() => { useSendQueue.getState().beginEdit(sid, queue()[0].id); });
  await act(() => { useSendQueue.getState().updateDraft(sid, queue()[0].id, { text: "queued, edited" }); });
  assert.notEqual(queue()[0]?.request.requestId ?? chats()[2].client_request_id, id);
  await update(serverRow(id, "queued"));
  assert.ok(queue().length === 1 || chats()[2].text === "queued, edited", "the edited message is kept");
});

test("the Retry button of a Not sent row repeats its id and takes the returned draft along", async () => {
  const { resendReturned } = await import("../../../lib/chat/send/send-queue.ts");
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce("repeat_send");
  await act(() => resendReturned(sid, "hello", id));
  assert.equal(chats()[1].client_request_id, id);
  assert.equal(draft(), "");
  assert.equal(queue().length, 0);
});

test("a slash command whose connection closed comes back and repeats its id", async () => {
  for (const command of ["/goal ship it", "/task count"]) {
    const from = chats().length;
    await send(command);
    assert.equal(draft(), "");
    await drop();
    assert.equal(draft(), command);
    await announce("repeat_send");
    await submit();
    assert.equal(chats()[from + 1].client_request_id, chats()[from].client_request_id);
    await act(() => wire().receive({ type: "chat_ack", data: { session_id: sid, msg_id: `m${from}`,
      client_request_id: chats()[from].client_request_id } }));
    await act(() => store().setRunningTaskFor(sid, null, "always"));
  }
});

test("a slash command comes back after what was typed since", async () => {
  await send("/goal ship it");
  await type("newer");
  await drop();
  assert.equal(draft(), "newer\n\n/goal ship it");
});

test("the first message of a New chat: the listed conversation is read and its row takes the draft away", async () => {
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
  assert.equal(draft(), "hello");
  await announce("repeat_send");
  await act(() => wire().receive({ type: "sessions_list", data: [{ id: local, title: "chat", created_at: 1 }] }));
  assert.equal(isDraftSession(local), false);
  await read(serverRow(id, "hello"));
  assert.equal(draft(), "");
  assert.deepEqual(rows().map((row) => row.id), [`m_${id}`]);
});

test("an unanswered draft keeps its id across a page reload", async () => {
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce("repeat_send");
  const stored = localStorage.getItem("openprogram.returned-sends.v1");
  assert.ok(stored.includes(id));
  const reloaded = await import("../../../lib/chat/send/returned-sends.ts?reloaded");
  const found = reloaded.unansweredDraft(sid, null, { text: "hello", fileIds: [], recording: null,
    settings: { thinking: "medium", webSearch: false, serviceTier: "default", permission: "ask", sandbox: null, agent: null } });
  assert.deepEqual(found, { requestId: id, branchId: null, outcome: "unanswered" });
  await submit();
  assert.equal(localStorage.getItem("openprogram.returned-sends.v1"), null, "sent again, the draft is gone");
});

test("settlement and Retry require the same session, branch and request across reloads", async () => {
  const returned = await import("../../../lib/chat/send/returned-sends.ts");
  const sameId = "shared-id";
  const other = sid + "-other";
  const record = (sessionId, branchId, text) => ({
    sessionId, branchId, requestId: sameId, outcome: "unanswered",
    draft: { text, fileIds: [], recording: null,
      settings: { thinking: "medium", webSearch: false, serviceTier: "default", permission: null, sandbox: null, agent: null } },
  });
  try {
    const one = record(sid, "first", "same");
    const two = record(sid, "second", "same");
    const three = record(other, "first", "same");
    for (const item of [one, two, three]) returned.noteReturnedSend(item);
    const reload = await import("../../../lib/chat/send/returned-sends.ts?scope");
    const cleared = [];
    const drafts = { read: () => "same", clear: (id) => cleared.push(id) };
    assert.equal(reload.unansweredDraft(sid, "first", one.draft).branchId, "first");
    assert.equal(reload.unansweredDraft(sid, "second", two.draft).branchId, "second");
    assert.equal(reload.settleReturnedSend(sid, null, sameId, drafts), false);
    assert.equal(reload.takeReturnedSend(other, "second", sameId, drafts), undefined);
    assert.deepEqual(cleared, []);
    assert.equal(reload.settleReturnedSend(sid, "first", sameId, drafts), true);
    assert.equal(reload.takeReturnedSend(sid, "second", sameId, drafts).requestId, sameId);
    assert.equal(reload.settleReturnedSend(sid, "second", sameId, drafts), false);
    assert.deepEqual(cleared, [sid, sid]);
    assert.equal(reload.settleReturnedSend(other, "first", sameId, drafts), true);
    assert.deepEqual(cleared, [sid, sid, other]);
  } finally {
    returned.forgetReturnedSends([sid, other]);
  }
});

test("a transcript on a different branch cannot consume the returned draft or queued request", async () => {
  const { settleDelivered } = await import("../../../lib/chat/send/send-queue.ts");
  store().setComposerSettings({ active_branch_id: "original" }, sid);
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce("repeat_send");
  await act(() => {
    store().setComposerSettings({ active_branch_id: "other" }, sid);
    settleDelivered(sid, id);
  });
  assert.equal(draft(), "hello");
  await act(() => {
    store().setComposerSettings({ active_branch_id: "original" }, sid);
    store().setRunningTaskFor(sid, running());
  });
  await submit("queue");
  assert.deepEqual(queue().map(row => row.request.requestId), [id]);
  await act(() => {
    store().setComposerSettings({ active_branch_id: "other" }, sid);
    settleDelivered(sid, id);
  });
  assert.deepEqual(queue().map(row => row.request.requestId), [id]);
  await act(() => {
    store().setComposerSettings({ active_branch_id: "original" }, sid);
    settleDelivered(sid, id);
  });
  assert.equal(queue().length, 0);
  assert.equal(chats().length, 1);
});

for (const [when, settings] of [["selected", { active_branch_id: "made-by-the-turn" }],
  ["still loading", { active_branch_id: "made-by-the-turn", branchSettingsPending: true }]]) {
  test(`a conversation's first message leaves the composer once its row arrives, its branch ${when}`, async () => {
    const { settleDelivered } = await import("../../../lib/chat/send/send-queue.ts");
    await send("hello");
    const id = chats()[0].client_request_id;
    await drop();
    await announce("repeat_send");
    assert.equal(draft(), "hello");
    await act(() => {
      store().setComposerSettings(settings, sid);
      settleDelivered(sid, "another-request");
    });
    assert.equal(draft(), "hello");
    await act(() => settleDelivered(sid, id));
    assert.equal(draft(), "");
    assert.equal(chats().length, 1);
  });
}

test("Retry without a verifiable origin keeps the row unowned", async () => {
  const { resendReturned } = await import("../../../lib/chat/send/send-queue.ts");
  store().setComposerSettings({ active_branch_id: "selected" }, sid);
  await act(() => resendReturned(sid, "missing", "unknown-id"));
  assert.equal(chats().length, 0);
  assert.deepEqual(queue().map(row => [row.text, row.branchId, row.request.requestId]), [["missing", undefined, "unknown-id"]]);
  await act(() => useSendQueue.getState().retryDraft(sid, queue()[0].id));
  assert.equal(chats().length, 0);
});

test("a queued message has its id from the first submit and keeps it across a page reload", async () => {
  const { parseQueues } = await import("../../../lib/chat/send/queue-storage.ts");
  await act(() => store().setRunningTaskFor(sid, running()));
  await send("later", "queue");
  const { request } = queue()[0];
  assert.equal(request.outcome, "unsent");
  const stored = Array.from({ length: localStorage.length }, (_, i) => localStorage.getItem(localStorage.key(i)));
  assert.ok(stored.some((text) => text.includes(request.requestId)));
  assert.deepEqual(parseQueues({ [sid]: JSON.parse(JSON.stringify(queue())) })[sid][0].request, request);
  await act(() => { store().setRunningTaskFor(sid, null, "always"); useSendQueue.getState().drain(sid); });
  assert.equal(chats()[0].client_request_id, request.requestId);
});

const leavePage = () => act(() => window.dispatchEvent(new Event("pagehide")));
const storedDraft = async () => {
  const { readSessionDraftState } = await import("../../../lib/chat/send/session-draft-persistence.ts");
  return readSessionDraftState().composerDrafts[sid];
};

test("a page that goes away before the answer stores the message under its id, and the next read settles it", async () => {
  attachments = [doc];
  await send("hello");
  const id = chats()[0].client_request_id;
  assert.equal(await storedDraft() ?? "", "");
  await leavePage();
  assert.equal(await storedDraft(), "hello");
  assert.deepEqual(attachments.map((d) => d.id), ["d1"]);
  const stored = Object.values(JSON.parse(localStorage.getItem("openprogram.returned-sends.v1")));
  assert.deepEqual(stored.map(row => [row.sessionId, row.branchId, row.requestId, row.outcome]), [[sid, null, id, "unanswered"]]);
  await update(serverRow(id, "hello"));
  assert.equal(draft(), "");
  assert.deepEqual(attachments, []);
});

test("a page that goes away keeps an unanswered message beside newer text", async () => {
  await send("hello");
  await type("newer");
  await leavePage();
  assert.equal(await storedDraft(), "newer\n\nhello");
});

test("a page that goes away puts an unanswered queue row back and sends nothing more", async () => {
  await act(() => { for (const text of ["one", "two"]) enqueueMessage(sid, queued(text)); useSendQueue.getState().drain(sid); });
  await leavePage();
  assert.deepEqual(chats().map((frame) => frame.text), ["one"]);
  assert.deepEqual(queue().map((row) => [row.text, Boolean(row.deliveryError), row.request.outcome]),
    [["one", true, "unanswered"], ["two", false, "unsent"]]);
  assert.equal(queue()[0].request.requestId, chats()[0].client_request_id);
});

test("a returned draft whose files are still being read leaves the composer once they are", async () => {
  attachments = [doc];
  let reading = true;
  files.attachmentIds = () => reading ? null : attachments.map((d) => d.id);
  await view.rerender(createElement(Composer, { tick: count += 1 }));
  await send("hello");
  const id = chats()[0].client_request_id;
  await drop();
  await announce("repeat_send");
  await read(serverRow(id, "hello"));
  assert.equal(draft(), "hello");
  reading = false;
  attachments = [...attachments];
  await view.rerender(createElement(Composer, { tick: count += 1 }));
  await act(() => {});
  assert.equal(draft(), "");
  assert.deepEqual(attachments, []);
});

for (const capability of ["repeat_send", "other"]) test(`a message that may be the running turn is not added to that turn (${capability})`, async () => {
  const { steerQueuedMessage } = await import("../../../lib/chat/send/steer-message.ts");
  await send("hello");
  await drop();
  await announce(capability);
  await act(() => store().setRunningTaskFor(sid, running()));
  await submit("queue");
  await act(() => steerQueuedMessage(sid, queue()[0].id));
  assert.equal(queue()[0].steerCommand, undefined);
  assert.equal(queue()[0].steerError, undefined);
});

test("a conversation the server does not know now keeps its typed text, and only a retry sends its queue", async () => {
  await act(() => { store().setRunningTaskFor(sid, running()); enqueueMessage(sid, queued("later")); });
  await type("half written");
  await act(() => wire().receive({ type: "operation_error", data: { action: "load_session", code: "session_not_found", session_id: sid } }));
  await act(() => wire().receive({ type: "run_state", data: { session_id: sid, run_active: false } }));
  assert.equal(draft(), "half written");
  assert.deepEqual(chats(), []);
  assert.deepEqual(queue().map((row) => [row.text, row.deliveryError]), [["later", true]]);
});

for (const listed of [true, false]) test(`deleting a conversation ${listed ? "" : "missing from the list "}drops its queue, and a run clear sends nothing to it`, async () => {
  const { forgetSessionAndRefocus } = await import("../../../lib/tabs/navigation/open-session.ts");
  await act(() => {
    if (!listed) store().removeConversation(sid);
    store().setRunningTaskFor(sid, running());
    for (const text of ["one", "two"]) enqueueMessage(sid, queued(text));
  });
  await act(() => {
    forgetSessionAndRefocus(sid);
    wire().receive({ type: "running_task_clear", data: { session_id: sid, msg_id: "m", execution_id: "e" } });
  });
  assert.equal(useSendQueue.getState().queues[sid], undefined);
  assert.equal(store().runningTasks[sid], undefined);
  assert.deepEqual(chats(), []);
});

const deletedElsewhere = async () => {
  wire().receive({ type: "session_deleted", session_id: sid });
  // The frame loads this module before it forgets the conversation.
  await import("../../../lib/tabs/navigation/open-session.ts");
};

test("a deletion made in another window releases a direct send's detached files once", async () => {
  const events = [];
  attachments = [doc];
  files.detachAttachmentsForSubmit = () => {
    events.push("detached");
    attachments = [];
    return { release: () => events.push("released"), restore: () => events.push("restored") };
  };
  await send("with files");
  assert.deepEqual(events, ["detached"]);
  await act(deletedElsewhere);
  assert.deepEqual(events, ["detached", "released"]);
  await act(() => wire().receive(refusal("session_deleted", chats()[0].client_request_id)));
  assert.deepEqual(events, ["detached", "released"]);
  assert.equal(draft(), "");
  assert.deepEqual(attachments, []);
});

test("a deletion made in another window drops the queue before it clears the run", async () => {
  await act(() => { store().setRunningTaskFor(sid, running()); enqueueMessage(sid, queued("one")); });
  await act(deletedElsewhere);
  assert.deepEqual(chats(), []);
  assert.equal(useSendQueue.getState().queues[sid], undefined);
});

test("a send refused because the conversation is deleted does not go back to its queue", async () => {
  await act(() => {
    enqueueMessage(sid, queued("late"));
    enqueueMessage(sid, queued("follows"));
    useSendQueue.getState().drain(sid);
  });
  await act(() => wire().receive(refusal("session_deleted", chats()[0].client_request_id)));
  assert.equal(queue().length, 0);
  assert.deepEqual(chats().map(frame => frame.text), ["late"], "a deleted chat must not drain the next send");
});

for (const code of ["forbidden", "worker_stopping"])
test(`an unconfirmed command stays uncertain if only its repeat is refused (${code})`, async t => {
  const toasts = [];
  const note = event => toasts.push(event.detail.message);
  window.addEventListener("op:toast", note);
  t.after(() => window.removeEventListener("op:toast", note));
  await send("/goal status");
  const first = chats()[0];
  await act(() => wire().receive(refusal("request_pending", first.client_request_id, { retry_after_ms: 100 })));
  await act(() => new Promise(resolve => setTimeout(resolve, 150)));
  const repeated = chats()[1];
  assert.equal(repeated.client_request_id, first.client_request_id);
  const [reply] = answersTo(repeated, refusalCases.find(item => item.code === code));
  await act(() => wire().receive(reply));
  assert.deepEqual(toasts, ["Delivery unconfirmed"]);
  assert.equal(draft(), "/goal status");
  assert.equal(chats().length, 2);
  await submit();
  assert.equal(chats()[2].client_request_id, first.client_request_id);
});
