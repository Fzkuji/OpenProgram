// Real wsRequest and shared socket dispatcher. Two requests for the same
// project list have identical session IDs even after a project change.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader();

class ProjectSocket extends EventTarget {
  static OPEN = 1;
  readyState = ProjectSocket.OPEN;
  sent = [];
  /** Which fields of a project the page reads is in no answer. */
  send(raw) {
    const { fields, ...request } = JSON.parse(raw);
    assert.ok(fields.includes("machine_id"));
    this.sent.push(request);
  }
  reply(data) {
    this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "projects_list", data }) }));
  }
}

globalThis.WebSocket = ProjectSocket;
const { setSocket } = await import("../../lib/net/ws/socket.ts");
const { REPLY_WAIT_MS, wsDispatcherAttached } = await import("../../lib/net/ws/ws-request.ts");
const lists = await import("../../lib/projects/list-projects.ts");
const { listSessionProjects, peekSessionProjects, forgetProjectLists } = lists;

afterEach(() => { setSocket(null); forgetProjectLists(); });

test("list_projects accepts only the current request, action and session, excluding broadcasts and late replies", async () => {
  const socket = new ProjectSocket();
  setSocket(socket);
  try {
    const earlier = listSessionProjects("same");
    forgetProjectLists();
    const current = listSessionProjects("same");
    const [old, request] = socket.sent;
    assert.equal(typeof request.request_id, "string");
    assert.notEqual(request.request_id, old.request_id);
    const local = { session_id: "same", projects: [{ id: "p", machine_id: "local" }] };
    socket.reply(local);
    socket.reply({ ...local, ...old });
    socket.reply({ ...local, ...request, action: "create_project" });
    socket.reply({ ...local, ...request, session_id: "other" });
    await Promise.resolve();
    assert.equal(peekSessionProjects("same"), null);
    const remote = { session_id: "same", projects: [{ id: "p", machine_id: "ssh" }] };
    socket.reply({ ...request, ...remote });
    assert.deepEqual(await current, remote);
    assert.equal(await earlier, null);
    socket.reply({ ...old, ...local });
    assert.deepEqual(peekSessionProjects("same"), remote);
    assert.equal(wsDispatcherAttached(socket), false);
  } finally { socket.dispatchEvent(new Event("close")); }
});

test("publication follows successful reads, ignores unchanged values and expires stale state after the last pane leaves", async () => {
  const socket = new ProjectSocket();
  setSocket(socket);
  const events = [];
  const offA = lists.subscribeSessionProjects("chat", () => events.push(peekSessionProjects("chat")));
  const offB = lists.subscribeSessionProjects("chat", () => events.push("second"));
  const offOther = lists.subscribeSessionProjects("other", () => events.push("unrelated"));
  const read = async (data) => {
    forgetProjectLists();
    const answer = listSessionProjects("chat");
    socket.reply({ ...socket.sent.at(-1), ...data });
    return answer;
  };
  const original = { session_id: "chat", projects: [{ id: "p", machine_id: "local" }] };
  const updated = { session_id: "chat", projects: [{ id: "p", machine_id: "ssh" }] };
  try {
    const first = await read(original);
    assert.deepEqual(events, [original, "second"]);
    assert.equal(events[0], first);
    assert.equal(await read(original), first);
    assert.deepEqual(events, [original, "second"]);
    await read({ projects: null, status: "error" });
    assert.equal(peekSessionProjects("chat"), first);
    offB();
    await read(updated);
    assert.deepEqual(events, [original, "second", updated]);
    forgetProjectLists();
    assert.deepEqual(peekSessionProjects("chat"), updated);
    offA();
    assert.equal(peekSessionProjects("chat"), null);
    assert.equal(wsDispatcherAttached(socket), false);
  } finally {
    offA(); offB(); offOther();
    socket.dispatchEvent(new Event("close"));
  }
});

test("a timed-out reply for the same chat cannot satisfy the retry", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const socket = new ProjectSocket();
  setSocket(socket);
  try {
    const timedOut = listSessionProjects("same");
    t.mock.timers.tick(REPLY_WAIT_MS);
    assert.equal(await timedOut, null);
    const retry = listSessionProjects("same");
    const [old, request] = socket.sent;
    socket.reply({ ...old, projects: [{ id: "stale" }] });
    await Promise.resolve();
    assert.equal(peekSessionProjects("same"), null);
    socket.reply({ ...request, projects: [{ id: "current" }] });
    assert.deepEqual((await retry).projects, [{ id: "current" }]);
    assert.equal(wsDispatcherAttached(socket), false);
  } finally { socket.dispatchEvent(new Event("close")); }
});
