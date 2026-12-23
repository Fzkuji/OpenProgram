/**
 * A page that changed to another branch of its conversation, over the real
 * socket hook, session reads, sender, queue and store: nothing that answers
 * for the branch it left may send a message, change a permission or be shown,
 * and one read is written for each switch. The WebSocket is a test double;
 * the frames have the Worker's shapes (openprogram/interfaces/server).
 */
import assert from "node:assert/strict";
import { after, afterEach, beforeEach, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({ transpileTs: true, stubs: {
  "@/components/ui/confirm-dialog": "export const confirmAction = async () => true; export const ConfirmDialog = () => null; export const ConfirmDialogHost = () => null;",
} });
installDom({ pathname: "/chat" });
globalThis.fetch = window.fetch = async () => new Response("{}", { status: 200 });
const connections = [];
globalThis.WebSocket = window.WebSocket = class FakeSocket extends window.EventTarget {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  readyState = 0;
  frames = [];
  constructor(url) { super(); this.url = url; connections.push(this); }
  send(wire) { if (wire !== "ping") this.frames.push(JSON.parse(wire)); }
  close() { this.readyState = 3; this.onclose?.({}); this.dispatchEvent(new Event("close")); }
  receive(frame) {
    const event = Object.assign(new Event("message"), { data: JSON.stringify(frame) });
    this.onmessage?.(event);
    this.dispatchEvent(event);
  }
};
globalThis.CloseEvent ??= class extends Event {};

const { createElement } = await import("react");
const { runtimeState } = await import("../../../lib/runtime-bridge/state.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { useSendQueue, forgetQueuedSends, selectedSendBranch } = await import("../../../lib/chat/send/send-queue.ts");
const { useWS } = await import("../../../lib/net/ws/use-ws.ts");
const { sendChatMessage } = await import("../../../components/chat/composer/submit/send-chat-message.ts");
const { requestSessionLoad } = await import("../../../lib/runtime-bridge/session/session-load.ts");
const { checkoutBranch } = await import("../../../lib/runtime-bridge/session/checkout.ts");
const { forkAndEditNode } = await import("../../../lib/runtime-bridge/dag/interaction/node/inspector.ts");

const settle = async () => { for (let i = 0; i < 4; i += 1) await new Promise((resolve) => setTimeout(resolve, 2)); };
const store = () => useSessionStore.getState();
const wire = () => connections.at(-1);
const sentBy = (action) => connections.flatMap((socket) => socket.frames).filter((frame) => frame.action === action && frame.session_id === sid);
const chats = () => sentBy("chat").map((frame) => [frame.text, frame.expected_branch_id, frame.permission_mode]);
const reads = () => sentBy("load_session");
const queue = () => (useSendQueue.getState().queues[sid] ?? []).map((row) => row.text);
const send = (text) => sendChatMessage({ sessionId: sid, text, thinking: "medium", webSearchEnabled: false });
const enqueue = (text) => useSendQueue.getState().enqueue(sid, { text, thinking: "medium", webSearchEnabled: false, background: false });
const shown = () => {
  const { active_branch_id: branch, permission_mode: mode, permission_version: version } = store().composerSettingsBySession[sid];
  return [branch, mode, version];
};
const PERMISSIONS = { A: ["ask", 9, true], B: ["bypass", 1, false] };
let sid, count = 0, sequence, view;

const loaded = (branch, request, extra = {}) => {
  const [permission_mode, permission_version, sandbox] = PERMISSIONS[branch];
  return { type: "session_loaded", data: { id: sid, title: "chat", request_id: request.request_id, active_branch_id: branch,
    settings: { permission_mode, permission_version, sandbox }, branches: { session_id: sid, branches: [] },
    turns: [{ id: `t-${branch}`, rows: [{ id: `row-${branch}`, role: "user", content: `text of ${branch}`, status: "done", timestamp: 1 }] }],
    window: { head_id: `row-${branch}`, revision: sequence += 1, before: null, after: null, start: 0, total: 1 },
    run_seq: sequence, run_active: false, ...extra } };
};
const text = () => (store().messageOrder[sid] ?? []).map((id) => store().rowsByView[sid][id].content);
async function receive(...frames) { for (const frame of frames) wire().receive(frame); await settle(); }

/** The ways the page learns of a switch it made. Each returns once it did. */
const switches = {
  WebSocket: async (branch) => {
    const done = checkoutBranch(sid, `msg-${branch}`);
    await settle();
    const { request_id } = sentBy("checkout_branch").at(-1);
    await receive({ type: "branch_checked_out", data: { ok: true, session_id: sid, request_id, action: "checkout_branch",
      active_branch_id: branch, head_msg_id: `msg-${branch}` } });
    assert.equal((await done).ok, true);
  },
  HTTP: async (branch) => {
    const fetch = globalThis.fetch;
    globalThis.fetch = window.fetch = async (url) => String(url).endsWith("/api/chat/checkout")
      ? Response.json({ active_branch_id: branch }) : fetch(url);
    try { await forkAndEditNode({ id: "u", predecessor: `msg-${branch}`, content: "", role: "user" }); }
    finally { globalThis.fetch = window.fetch = fetch; }
    store().setComposerInputFor(sid, "");
    await settle();
  },
};

beforeEach(async () => {
  if (!view) {
    view = await render(createElement(function Socket() { useWS(); return null; }));
    await settle(); wire().readyState = 1; wire().onopen(); await settle();
  }
  sid = `branch-${count += 1}`;
  sequence = 0;
  store().upsertConversation({ id: sid, title: "chat" });
  runtimeState.conversations[sid] = { id: sid, title: "chat", messages: [] };
  runtimeState.currentSessionId = sid;
  store().setCurrentConv(sid);
  requestSessionLoad({ action: "load_session", session_id: sid });
  await receive(loaded("A", reads()[0]));
  assert.deepEqual(shown(), ["A", "ask", 9]);
});
afterEach(() => {
  forgetQueuedSends([sid]);
  store().setRunningTaskFor(sid, null, "always");
  store().removeConversation(sid);
  delete runtimeState.conversations[sid];
});
after(async () => { await view?.unmount(); });

for (const how of Object.keys(switches)) for (const late of ["idle", "error", "not found"])
test(`${how}: a read of the branch left cannot bring it back or send for it (${late})`, async () => {
  requestSessionLoad({ action: "load_session", session_id: sid });
  const old = reads().at(-1);
  enqueue("for A");
  store().setRunningTaskFor(sid, { session_id: sid, msg_id: "m-A", execution_id: "e-A", branch_id: "A" });
  await switches[how]("B");
  assert.equal(reads().length, 3, "the switch reads at once, whether or not the old read is answered");
  assert.equal(selectedSendBranch(sid), undefined);
  assert.equal(send("too early"), false, "nothing is sent before the branch and its permission are read");
  await receive(late === "idle" ? loaded("A", old) : { type: "operation_error", data: { action: "load_session", session_id: sid,
    request_id: old.request_id, code: late === "error" ? "handler_error" : "session_not_found" } });
  assert.equal(selectedSendBranch(sid), undefined);
  assert.equal(store().transcriptReadStatus[sid], "loading");
  assert.deepEqual(chats(), []);
  assert.deepEqual(queue(), ["for A"]);
  assert.ok(store().conversations[sid]);
  assert.equal(useSendQueue.getState().queues[sid][0].deliveryError, undefined);
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual(shown(), ["B", "bypass", 1]);
  assert.deepEqual(text(), ["text of B"]);
  await receive(loaded("A", old), { type: "permission_changed", data: { session_id: sid, branch_id: "A", active_branch_id: "B", mode: "ask", version: 10 } });
  assert.deepEqual(shown(), ["B", "bypass", 1]);
  assert.deepEqual(text(), ["text of B"]);
  assert.equal(send("for B"), true);
  assert.deepEqual(chats(), [["for B", "B", "bypass"]]);
  assert.deepEqual(queue(), ["for A"], "the waiting message of A stays to be edited or removed");
  assert.equal(reads().length, 3);
  assert.equal(useSendQueue.getState().beginEdit(sid, useSendQueue.getState().queues[sid][0].id), true);
});

test("a queued message goes out once, when its branch is shown again", async () => {
  enqueue("for A");
  store().setRunningTaskFor(sid, { session_id: sid, msg_id: "m-A", execution_id: "e-A", branch_id: "A" });
  await switches.WebSocket("B");
  const first = reads().at(-1);
  await switches.WebSocket("A");
  await receive(loaded("B", first));
  assert.equal(selectedSendBranch(sid), undefined, "the read of B cannot end the wait for A");
  await receive(loaded("A", reads().at(-1)));
  assert.deepEqual(shown(), ["A", "ask", 9]);
  assert.deepEqual(chats(), [["for A", "A", "ask"]]);
  await receive(loaded("A", first), loaded("A", reads().at(-1)), { type: "run_state", data: { session_id: sid, run_seq: 99, run_active: false } });
  assert.equal(chats().length, 1);
  assert.equal(reads().length, 3, "one read for each switch");
});

test("a page of history of the branch left is dropped without an error", async () => {
  const { loadSessionHistoryWindow } = await import("../../../lib/runtime-bridge/session/session-history-loader.ts");
  const { useSessionHistory } = await import("../../../lib/chat/history/session-history.ts");
  const page = loadSessionHistoryWindow(sid, "latest");
  await settle();
  const old = reads().at(-1);
  await switches.WebSocket("B");
  assert.equal(await page, false);
  assert.equal(useSessionHistory.getState().pages[sid].error, false);
  await receive(loaded("B", reads().at(-1)));
  await receive({ type: "session_history_page", data: { ...loaded("A", old).data, action: "load_session" } });
  assert.deepEqual(text(), ["text of B"]);
});

test("rows of the branch left are not drawn while the new branch is read", async () => {
  await switches.WebSocket("B");
  await receive({ type: "transcript_update", data: { session_id: sid, view: sid, previous: 1, revision: 2, changes: [
    { kind: "row_added", turn_id: "t-A", row: { id: "late-A", role: "assistant", content: "late text of A", status: "done", timestamp: 2 } },
  ] } });
  assert.deepEqual(text(), ["text of A"]);
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual(text(), ["text of B"]);
});

test("a switch whose read failed keeps the sends back until it is read again", async () => {
  await switches.WebSocket("B");
  await receive({ type: "operation_error", data: { action: "load_session", session_id: sid, code: "handler_error", request_id: reads().at(-1).request_id } });
  assert.equal(store().transcriptReadStatus[sid], "error");
  assert.equal(send("too early"), false);
  requestSessionLoad({ action: "load_session", session_id: sid });
  await receive(loaded("B", reads().at(-1)));
  assert.equal(send("for B"), true);
  assert.deepEqual(chats(), [["for B", "B", "bypass"]]);
});

test("a read refused for want of access ends at once", async () => {
  await switches.WebSocket("B");
  await receive({ type: "error", error: "forbidden", action: "load_session", session_id: sid, request_id: reads().at(-1).request_id });
  assert.equal(store().transcriptReadStatus[sid], "error");
});

test("a connection lost during a switch: the next one reads the branch, and the old read is gone", async () => {
  enqueue("for A");
  await switches.WebSocket("B");
  const previous = wire(), old = reads().at(-1);
  previous.close();
  window.dispatchEvent(new Event("online"));
  await settle();
  wire().readyState = 1; wire().onopen(); await settle();
  assert.equal(selectedSendBranch(sid), undefined);
  previous.receive(loaded("A", old));
  await receive(loaded("A", old));
  assert.equal(selectedSendBranch(sid), undefined);
  assert.deepEqual(chats(), []);
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual(shown(), ["B", "bypass", 1]);
  assert.deepEqual(queue(), ["for A"]);
});

test("a permission written on the new branch while it is read is not replaced by an older one", async () => {
  await switches.WebSocket("B");
  await receive({ type: "permission_changed", data: { session_id: sid, branch_id: "B", active_branch_id: "B", mode: "plan", version: 2 } });
  assert.deepEqual([...shown(), selectedSendBranch(sid)], ["B", "plan", 2, undefined], "the version of A does not hide it");
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual([...shown(), selectedSendBranch(sid)], ["B", "plan", 2, "B"]);
});

test("a switch without an answer reads what the Worker shows", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const done = checkoutBranch(sid, "msg-B");
  await Promise.resolve(); await Promise.resolve();
  t.mock.timers.tick(8_000);
  assert.equal((await done).ok, false);
  assert.equal(reads().length, 2);
});
