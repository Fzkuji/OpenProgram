// A sub-agent's transcript is read in whole turns under its own view key.
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader();
installDom({ pathname: "/s/main" });
globalThis.WebSocket ??= { OPEN: 1 };
const { createElement: h } = await import("react");
const { SubAgentTranscript, useBranchRows } = await import("../../components/chat/messages/cards/sub-agent-transcript.tsx");
const { selectRow, useSessionStore } = await import("../../lib/session-store/index.ts");
const { closeSubAgentView, forgetSubAgentCursor, loadSubAgentTranscript, subAgentChatKey, subAgentCursor } = await import("../../lib/chat/transcript/sub-agent-transcripts.ts");
const { setSocket } = await import("../../lib/net/ws/socket.ts");
const { transcriptRows } = await import("../_support/transcript-rows.mjs");
const rows = transcriptRows(useSessionStore, selectRow);

const MAIN = "main";
const SUB = subAgentChatKey(MAIN, "j_a");
const row = (id, content, fields = {}) => ({ id, role: "assistant", rowKind: "assistant", content, status: "done", timestamp: 1, ...fields });
const store = () => useSessionStore.getState();
const held = (view, id) => selectRow(view, id)(store());

beforeEach(() => {
  useSessionStore.setState({ rowsByView: {}, overlaysByView: {}, messageOrder: {}, executionUpdateOrders: {} });
});
afterEach(() => { forgetSubAgentCursor(SUB); setSocket(null); });

class Socket {
  readyState = 1;
  sent = [];
  listeners = new Set();
  addEventListener(type, listener) { if (type === "message") this.listeners.add(listener); }
  removeEventListener(type, listener) { if (type === "message") this.listeners.delete(listener); }
  send(payload) {
    const command = JSON.parse(payload);
    this.sent.push(command);
    if (command.action === "list_projects") {
      const reference = command.request_id ? { request_id: command.request_id, action: command.action } : {};
      queueMicrotask(() => this.reply({ session_id: command.session_id, projects: [], ...reference }, "projects_list"));
    }
  }
  reply(data, type = "sub_agent_transcript") {
    const event = { data: JSON.stringify({ type, data }) };
    for (const listener of [...this.listeners]) listener(event);
  }
}

async function read(turns, window = { head_id: "tip", revision: 1, before: null, after: null, start: 0, end: turns.length, total: turns.length }) {
  const socket = new Socket();
  setSocket(socket);
  const pending = loadSubAgentTranscript(MAIN, "j_a", { jobId: "j_a" });
  await Promise.resolve();
  socket.reply({ request_id: socket.sent[0].request_id, action: "load_sub_agent_transcript", session_id: MAIN, job_id: "j_a", view: SUB, head_id: "tip", turns, window });
  return { tip: await pending, sent: socket.sent[0] };
}

test("an agent's read fills its view from whole turns and leaves the main view alone", async () => {
  rows.putRows(MAIN, [row("j_a_user_reply", "main copy")]);
  const { tip, sent } = await read([{ id: "j_a_user", rows: [
    { id: "j_a_user", role: "user", content: "the task", status: "done", timestamp: 1 },
    row("j_a_user_reply", "agent reply", { tools: [{ id: "c1", tool: "read" }],
      blocks: [{ type: "tool", tool: "read", tool_call_id: "c1", input: "{}", result: "seen" }] }),
  ] }]);
  assert.equal(sent.action, "load_sub_agent_transcript");
  assert.equal(tip, "tip");
  assert.deepEqual(store().messageOrder[SUB], ["j_a_user", "j_a_user_reply"]);
  assert.equal(held(SUB, "j_a_user_reply").content, "agent reply");
  assert.equal(held(SUB, "j_a_user_reply").tools[0].result, "seen", "the read's tool body reaches the row");
  assert.equal(held(MAIN, "j_a_user_reply").content, "main copy");
});

test("a turn that started after the server read the branch stays at the end of the view", async () => {
  rows.putRows(MAIN, [row("late", "the main view's row")]);
  rows.putRows(SUB, [row("late", "the agent's newer row", { status: "streaming" })]);
  await read([{ id: "j_a_user", rows: [{ id: "j_a_user", role: "user", content: "the task", status: "done", timestamp: 1 }] }]);
  assert.deepEqual(store().messageOrder[SUB], ["j_a_user", "late"]);
  assert.equal(held(SUB, "late").content, "the agent's newer row");
});

test("an empty or failed read leaves the view as it was", async () => {
  rows.putRows(SUB, [row("kept", "kept")]);
  const { tip } = await read([], null);
  assert.equal(tip, null);
  assert.deepEqual(store().messageOrder[SUB], ["kept"]);
});

function delayed() {
  const socket = new Socket();
  setSocket(socket);
  const pending = loadSubAgentTranscript(MAIN, "j_a", { jobId: "j_a" });
  const reply = (text, revision, view = SUB) => socket.reply({
    action: "load_sub_agent_transcript", request_id: socket.sent[0].request_id,
    session_id: MAIN, job_id: "j_a", view, turns: [{ id: "turn", rows: [row("reply", text)] }],
    window: { head_id: text, revision, before: null, after: null, start: 0, end: 1, total: 1 },
  });
  return { socket, pending, reply };
}

test("closing a sub-agent view during its first read keeps it closed", async () => {
  const { socket, pending, reply } = delayed();
  closeSubAgentView(MAIN, "j_a");
  reply("late", 3);
  assert.equal(await pending, null);
  assert.equal(socket.sent.at(-1).action, "close_view");
  assert.equal(socket.listeners.size, 0);
  assert.equal(subAgentCursor(SUB), undefined);
  assert.equal(held(SUB, "reply"), undefined);
});

test("removing a session retires even an agent with no cursor yet", async () => {
  store().upsertConversation({ id: MAIN, title: "Main" });
  const { pending, reply } = delayed();
  const { forgetSessionAndRefocus } = await import("../../lib/tabs/navigation/open-session.ts");
  forgetSessionAndRefocus(MAIN);
  reply("late", 3);
  assert.equal(await pending, null);
  assert.equal(subAgentCursor(SUB), undefined);
  assert.equal(held(SUB, "reply"), undefined);
});

test("a late read cannot overwrite a newer branch reply after a reconnect", async () => {
  const old = delayed();
  const current = delayed();
  current.reply("current", 5);
  assert.equal(await current.pending, "current");
  old.reply("old", 2);
  assert.equal(await old.pending, null);
  assert.equal(subAgentCursor(SUB), 5);
  assert.equal(held(SUB, "reply").content, "current");
});

test("a reply for another view cannot install rows or move its cursor", async () => {
  const { pending, reply } = delayed();
  const peer = subAgentChatKey(MAIN, "j_b");
  reply("other", 7, peer);
  assert.equal(await pending, null);
  assert.equal(subAgentCursor(peer), undefined);
  assert.equal(held(SUB, "reply"), undefined);
});

test("two readers of the same sub-agent view share its active page request", async () => {
  const { socket, pending, reply } = delayed();
  const other = loadSubAgentTranscript(MAIN, "j_a", { jobId: "j_a" });
  reply("shared", 9);
  if (socket.sent[1]) socket.reply({ request_id: socket.sent[1].request_id, error: "duplicate" });
  assert.equal(socket.sent.length, 1);
  assert.deepEqual(await Promise.all([pending, other]), ["shared", "shared"]);
});

function mount() {
  const card = { id: "card", role: "assistant", rowKind: "sub_agent_step", content: "", attach: { job_id: "j_a", status: "completed" } };
  return render(h(SubAgentTranscript, { card, sessionId: MAIN }));
}

test("closing one of two expanded panels keeps their shared read and cursor active", async () => {
  const socket = new Socket();
  setSocket(socket);
  useSessionStore.setState({ wsStatus: "open" });
  const first = await mount();
  const second = await mount();
  await first.unmount();
  try {
    assert.deepEqual(socket.sent.map(m => m.action), ["load_sub_agent_transcript"]);
    await second.act(() => socket.reply({
      action: "load_sub_agent_transcript", request_id: socket.sent[0].request_id,
      session_id: MAIN, job_id: "j_a", view: SUB, turns: [{ id: "turn", rows: [row("reply", "still visible")] }],
      window: { head_id: "reply", revision: 4, before: null, after: null, start: 0, end: 1, total: 1 },
    }));
    assert.equal(subAgentCursor(SUB), 4);
    assert.match(second.container.textContent, /still visible/);
  } finally {
    await second.unmount();
    useSessionStore.setState({ wsStatus: "closed" });
  }
  assert.deepEqual(socket.sent.filter(m => m.action !== "list_projects").map(m => m.action), ["load_sub_agent_transcript", "close_view"]);
  assert.equal(socket.listeners.size, 0);
  assert.equal(subAgentCursor(SUB), undefined);
});

test("a panel from the old connection cannot close the replacement connection's read", async () => {
  const old = new Socket();
  setSocket(old);
  useSessionStore.setState({ wsStatus: "open" });
  const first = await mount();
  let next;
  await first.act(() => { next = delayed(); });
  await first.unmount();
  useSessionStore.setState({ wsStatus: "closed" });
  next.reply("new", 10);
  assert.equal(await next.pending, "new");
  assert.deepEqual(next.socket.sent.map(m => m.action), ["load_sub_agent_transcript"]);
  assert.equal(subAgentCursor(SUB), 10);
});

test("a branch whose reply is awaited is read again until its first row is there", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const socket = new Socket();
  setSocket(socket);
  useSessionStore.setState({ wsStatus: "open" });
  const Branch = ({ awaited }) => h("p", null, useBranchRows(MAIN, "j_a", { headId: "j_a", awaited }) ? "read" : "waiting");
  const reads = () => socket.sent.filter((sent) => sent.action === "load_sub_agent_transcript");
  const view = await render(h(Branch, { awaited: true }));
  const answer = (turns) => view.act(async () => {
    socket.reply({
      action: "load_sub_agent_transcript", request_id: reads().at(-1).request_id, session_id: MAIN, job_id: "", view: SUB, turns,
      window: turns.length ? { head_id: "reply", revision: 4, before: null, after: null, start: 0, end: 1, total: 1 } : null,
    });
    for (let step = 0; step < 5; step++) await Promise.resolve();
  });
  try {
    await answer([]);
    assert.equal(view.container.textContent, "waiting", "an empty branch is no answer while its reply is on its way");
    await view.act(() => t.mock.timers.tick(1000));
    assert.equal(reads().length, 2);
    await answer([]);
    // It ended meanwhile: one more read finds the row that came with its end.
    await view.rerender(h(Branch, { awaited: false }));
    await view.act(() => t.mock.timers.tick(1000));
    await answer([{ id: "turn", rows: [row("reply", "the reply")] }]);
    assert.equal(view.container.textContent, "read");
    assert.equal(held(SUB, "reply").content, "the reply");
    assert.equal(subAgentCursor(SUB), 4, "from here its updates are followed");
    await view.act(() => t.mock.timers.tick(5000));
    assert.equal(reads().length, 3);
  } finally {
    await view.unmount();
    useSessionStore.setState({ wsStatus: "closed" });
  }
});
