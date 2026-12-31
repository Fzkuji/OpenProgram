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
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { useSendQueue, enqueueMessage, forgetQueuedSends, selectedSendBranch } = await import("../../../lib/chat/send/send-queue.ts");
const { useWS } = await import("../../../lib/net/ws/use-ws.ts");
await import("../../../components/chat/composer/submit/send-chat-message.ts");
const { requestSessionLoad } = await import("../../../lib/runtime-bridge/session/session-load.ts");
const { checkoutBranch } = await import("../../../lib/runtime-bridge/session/checkout.ts");
const { forkAndEditNode } = await import("../../../lib/runtime-bridge/dag/interaction/node/inspector.ts");

const settle = async () => { for (let i = 0; i < 4; i += 1) await new Promise((resolve) => setTimeout(resolve, 2)); };
const store = () => useSessionStore.getState();
const wire = () => connections.at(-1);
const sentBy = (action) => connections.flatMap((socket) => socket.frames).filter((frame) => frame.action === action && frame.session_id === sid);
const chats = () => sentBy("chat").map((frame) => [frame.text, frame.expected_branch_id, frame.permission_mode]);
const reads = () => sentBy("load_session");
const queue = () => (useSendQueue.getState().queues[sid] ?? []).filter((row) => !row.sending).map((row) => row.text);
const draft = (text) => ({ text, thinking: "medium", webSearchEnabled: false, background: false });
/** As the composer does: refused while the selected branch is not read. */
const send = (text) => selectedSendBranch(sid) !== undefined && Boolean(enqueueMessage(sid, draft(text)));
const enqueue = (text) => useSendQueue.getState().enqueue(sid, draft(text));
/** A Worker of an earlier version takes a message only for the branch selected there. */
const announce = (...capabilities) => receive({ type: "worker_capabilities", data: { protocol: 1 }, server: { capabilities } });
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
  await announce("repeat_send");
  sid = `branch-${count += 1}`;
  sequence = 0;
  store().upsertConversation({ id: sid, title: "chat" });
  store().setCurrentConv(sid);
  requestSessionLoad({ action: "load_session", session_id: sid });
  await receive(loaded("A", reads()[0]));
  assert.deepEqual(shown(), ["A", "ask", 9]);
});
afterEach(() => {
  forgetQueuedSends([sid]);
  store().setRunningTaskFor(sid, null);
  store().removeConversation(sid);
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

test("a Worker that keeps messages gets one for its own branch, whichever is shown", async () => {
  await switches.WebSocket("B");
  await receive(loaded("B", reads().at(-1)));
  useSendQueue.getState().enqueue(sid, { ...draft("for A"), branchId: "A" });
  await announce("waiting_messages", "repeat_send");
  assert.deepEqual(chats(), [["for A", "A", "inherit"]]);
  assert.deepEqual(text(), ["text of B"], "nothing of it is drawn on the branch shown");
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
  await announce("repeat_send");
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual(shown(), ["B", "bypass", 1]);
  assert.deepEqual(chats(), []);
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

for (const how of Object.keys(switches))
test(`${how}: a current read of a different checkout target holds the queue until explicitly accepted`, async (t) => {
  const notices = [];
  const note = event => notices.push(event.detail);
  window.addEventListener("op:toast", note);
  t.after(() => window.removeEventListener("op:toast", note));
  enqueue("for A");
  store().setRunningTaskFor(sid, { session_id: sid, msg_id: "m-A", execution_id: "e-A", branch_id: "A" });
  await switches[how]("B");
  await receive(loaded("A", reads().at(-1)));
  assert.deepEqual(chats(), []);
  assert.deepEqual(queue(), ["for A"]);
  assert.equal(selectedSendBranch(sid), undefined);
  assert.equal(store().transcriptReadStatus[sid], "error");
  assert.equal(send("too early"), false);
  const action = notices.find(item => item.sessionId === sid && item.action).action;
  const count = reads().length;
  action.run();
  assert.equal(reads().length, count + 1);
  assert.equal(selectedSendBranch(sid), undefined);
  assert.deepEqual(chats(), []);
  await receive(loaded("A", reads().at(-1)));
  assert.deepEqual(chats(), [["for A", "A", "ask"]]);
  assert.deepEqual(queue(), []);
  action.run();
  assert.equal(reads().length, count + 1, "the old notice no longer owns the switch");
});

for (const [name, settings] of Object.entries({
  omitted: undefined, empty: {}, missingMode: { permission_version: 1 }, missingVersion: { permission_mode: "ask" },
  invalidMode: { permission_mode: "unknown", permission_version: 1 }, invalidVersion: { permission_mode: "ask", permission_version: -1 },
}))
test(`unconfirmed checkout holds sends until a valid read, including version zero (${name})`, async () => {
  await switches.WebSocket("B");
  await receive(loaded("B", reads().at(-1), { settings }));
  assert.equal(store().transcriptReadStatus[sid], "error");
  assert.equal(send("too early"), false);
  assert.deepEqual(chats(), []);
  requestSessionLoad({ action: "load_session", session_id: sid });
  await receive(loaded("B", reads().at(-1), { settings: { permission_mode: "ask", permission_version: 0 } }));
  assert.equal(send("for B"), true);
  assert.deepEqual(chats(), [["for B", "B", "inherit"]]);
});

test("a normal refresh follows a branch selected on another device", async () => {
  requestSessionLoad({ action: "load_session", session_id: sid });
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual(shown(), ["B", "bypass", 1]);
});

test("a stale transcript cannot leave an unconfirmed checkout marked ready", async () => {
  await switches.WebSocket("B");
  const stale = loaded("B", reads().at(-1));
  stale.data.window.revision = 0;
  await receive(stale);
  assert.equal(selectedSendBranch(sid), undefined);
  assert.equal(store().transcriptReadStatus[sid], "error");
  requestSessionLoad({ action: "load_session", session_id: sid });
  await receive(loaded("B", reads().at(-1)));
  assert.equal(selectedSendBranch(sid), "B");
});

test("a permission broadcast without a branch cannot override the checkout reply", async () => {
  await switches.WebSocket("B");
  await receive({ type: "permission_changed", data: { session_id: sid, mode: "bypass", version: 10 } });
  await receive(loaded("B", reads().at(-1), { settings: { permission_mode: "ask", permission_version: 1 } }));
  assert.equal(send("hello"), true);
  assert.deepEqual(chats(), [["hello", "B", "ask"]]);
});

test("a permission broadcast without a branch cannot confirm an empty checkout reply", async () => {
  await switches.WebSocket("B");
  await receive({ type: "permission_changed", data: { session_id: sid, mode: "bypass", version: 10 } });
  await receive(loaded("B", reads().at(-1), { settings: {} }));
  assert.equal(selectedSendBranch(sid), undefined);
  assert.equal(send("too early"), false);
  assert.deepEqual(chats(), []);
});

test("a legacy permission broadcast applies normally and can name a checkout by active branch", async () => {
  await receive({ type: "permission_changed", data: { session_id: sid, mode: "plan", version: 10 } });
  assert.deepEqual(shown(), ["A", "plan", 10]);
  await switches.WebSocket("B");
  await receive({ type: "permission_changed", data: { session_id: sid, active_branch_id: "B", mode: "plan", version: 2 } });
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual(shown(), ["B", "plan", 2]);
});

for (const how of Object.keys(switches))
test(`${how}: a same branch checkout cannot silently release another branch's queue`, async () => {
  await switches[how]("B");
  await receive(loaded("B", reads().at(-1)));
  enqueue("for B");
  store().setRunningTaskFor(sid, { session_id: sid, msg_id: "m-B", execution_id: "e-B", branch_id: "B" });
  await switches[how]("A");
  await receive(loaded("A", reads().at(-1)));
  await switches[how]("A");
  await receive(loaded("B", reads().at(-1)));
  assert.deepEqual(chats(), []);
  assert.deepEqual(queue(), ["for B"]);
  assert.equal(selectedSendBranch(sid), undefined);
  assert.equal(store().transcriptReadStatus[sid], "error");
});

test("a same branch checkout requires fresh settings and keeps local Fast choices and newer permissions", async () => {
  store().setComposerSettings({ fastByModel: { m: true } }, sid);
  await switches.WebSocket("A");
  await receive(loaded("A", reads().at(-1), { settings: {} }));
  assert.equal(selectedSendBranch(sid), undefined);
  requestSessionLoad({ action: "load_session", session_id: sid });
  await receive(loaded("A", reads().at(-1), { settings: { permission_mode: "bypass", permission_version: 2 } }));
  assert.equal(selectedSendBranch(sid), "A");
  assert.deepEqual(shown(), ["A", "ask", 9]);
  assert.deepEqual(store().composerSettingsBySession[sid].fastByModel, { m: true });
});

for (const repeat of [true, false])
test(`checkout notice after ${repeat ? "another checkout of the same target" : "a permission update"}`, async (t) => {
  const notices = [];
  const note = event => notices.push(event.detail);
  window.addEventListener("op:toast", note);
  t.after(() => window.removeEventListener("op:toast", note));
  enqueue("for A");
  await switches.WebSocket("B");
  await receive(loaded("A", reads().at(-1)));
  const action = notices.find(item => item.sessionId === sid && item.action).action;
  const count = reads().length;
  if (repeat) await switches.WebSocket("B");
  else await receive({ type: "permission_changed", data: {
    session_id: sid, branch_id: "B", active_branch_id: "A", mode: "ask", version: 2,
  } });
  action.run();
  action.run();
  assert.equal(reads().length, count + 1);
  assert.deepEqual(chats(), []);
  await receive(loaded(repeat ? "B" : "A", reads().at(-1)));
  assert.deepEqual(chats(), repeat ? [] : [["for A", "A", "ask"]]);
  assert.equal(selectedSendBranch(sid), repeat ? "B" : "A");
});

for (const [total, refresh] of [[2, false], [3, false], [4, false], [4, true]]) for (const runtime of [false, true])
test(`${runtime ? "run" : "message"} version arrows work again when recovery keeps the same row (${total} versions${refresh ? ", refresh during POST" : ""})`, async (t) => {
  const { selectRow } = await import("../../../lib/session-store/index.ts");
  const Row = runtime
    ? (await import("../../../components/chat/messages/runtime/runtime-block.tsx")).RuntimeBlock
    : (await import("../../../components/chat/messages/bubbles/message-actions.tsx")).MessageActions;
  const index = total === 4 ? 2 : 1;
  const posts = [];
  const firstPost = Promise.withResolvers();
  const fetch = globalThis.fetch;
  globalThis.fetch = window.fetch = async (url, init) => {
    if (!String(url).endsWith("/api/chat/checkout")) return fetch(url, init);
    posts.push(JSON.parse(init.body));
    if (posts.length === 1) await firstPost.promise;
    return Response.json({ active_branch_id: "B" });
  };
  const notices = [];
  const note = (event) => { if (event.detail.sessionId === sid) notices.push(event.detail); };
  window.addEventListener("op:toast", note);
  t.after(() => {
    window.removeEventListener("op:toast", note);
    globalThis.fetch = window.fetch = fetch;
  });
  const readA = () => {
    const frame = loaded("A", reads().at(-1));
    Object.assign(frame.data.turns[0].rows[0], {
      siblingTotal: total, siblingIndex: index, nextSiblingId: "row-B",
      ...(index > 1 ? { prevSiblingId: "row-Z" } : {}),
      ...(runtime ? { role: "assistant", display: "runtime", function: "demo",
        contextTree: { name: "demo", status: "done", output: "Answer A", children: [] } } : {}),
    });
    return receive(frame);
  };
  requestSessionLoad({ action: "load_session", session_id: sid });
  await readA();
  const row = await render(createElement(function VersionRow() {
    const msg = useSessionStore(selectRow(sid, "row-A"));
    return msg && createElement(Row, { msg, sessionIdOverride: sid });
  }));
  const next = () => row.container.querySelector('[data-nav="next"]');
  const prev = () => row.container.querySelector('[data-nav="prev"]');
  async function checkArrowsLocked() {
    assert.equal(next().disabled, true);
    assert.equal(prev().disabled, true);
    await row.act(async () => { prev().click(); next().click(); await settle(); });
    assert.equal(posts.length, 1);
  }
  try {
    assert.equal(next().disabled, false);
    await row.act(async () => { next().click(); await settle(); });
    assert.deepEqual(posts, [{ session_id: sid, msg_id: "row-B" }]);
    await checkArrowsLocked();
    if (refresh) {
      await row.act(async () => {
        requestSessionLoad({ action: "load_session", session_id: sid });
        await readA();
        await settle();
      });
      await checkArrowsLocked();
    }
    await row.act(async () => { firstPost.resolve(); await settle(); });
    await row.act(readA);
    assert.equal(selectedSendBranch(sid), undefined);
    await checkArrowsLocked();
    await row.act(async () => { notices.find((item) => item.action).action.run(); await readA(); });
    assert.equal(selectedSendBranch(sid), "A");
    assert.equal(!!row.container.querySelector("#runtime_pending"), false);
    assert.equal(row.container.querySelector(".message-nav-label").textContent.trim(), `${index} / ${total}`);
    assert.equal(next().disabled, false);
    await row.act(async () => { next().click(); await settle(); });
    assert.equal(posts.length, 2);
    await row.act(() => receive(loaded("B", reads().at(-1))));
    assert.equal(selectedSendBranch(sid), "B");
    assert.deepEqual(chats(), []);
  } finally { await row.unmount(); }
});
