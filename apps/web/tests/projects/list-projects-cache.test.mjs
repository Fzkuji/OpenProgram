// Every reader of a conversation's project list shares one answer: one on
// its way, or one already settled, until a project change drops it.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

installLoader({
  replace: {
    "/lib/net/ws/ws-request.ts": [
      "export const wsRequest = async (action, payload) => { globalThis.listRequests.push([action, payload]); return globalThis.listReply(payload); };",
      "export const wsListen = () => () => {};",
      "export const wsFire = () => true;",
    ].join("\n"),
  },
});
installDom();

const { listSessionProjects, peekSessionProjects, forgetProjectLists } = await import("../../lib/projects/list-projects.ts");

beforeEach(() => {
  forgetProjectLists();
  globalThis.listRequests = [];
  globalThis.listReply = (payload) => ({ projects: [], session_id: payload.session_id || null });
});

test("readers mounting after the answer arrived reuse it: a new conversation costs one request", async () => {
  await listSessionProjects("s1");
  await listSessionProjects("s1"); // the user row's reader
  await listSessionProjects("s1"); // the reply's reader, after the first transcript update
  await Promise.all([listSessionProjects(""), listSessionProjects("")]); // the sidebar on a new session id
  assert.deepEqual(globalThis.listRequests.map(([, p]) => p.session_id), ["s1"], "the plain list has the same projects");
});

test("the plain list asked for in the same moment as a conversation's is taken from that one answer", async () => {
  globalThis.listReply = (payload) => ({ projects: [{ id: "a" }], session_id: payload.session_id, current_project_id: "a" });
  const [plain, own] = await Promise.all([listSessionProjects(""), listSessionProjects("s1")]);
  assert.deepEqual(globalThis.listRequests.map(([, p]) => p.session_id), ["s1"]);
  assert.equal(own.current_project_id, "a");
  assert.deepEqual(plain, { projects: [{ id: "a" }], session_id: null, current_project_id: null });
});

test("a project change or a reconnect drops the kept answer; its age does not", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1000 });
  await listSessionProjects("s1");
  t.mock.timers.tick(24 * 3_600_000);
  await listSessionProjects("s1");
  assert.equal(globalThis.listRequests.length, 1, "an old answer is still the answer");
  window.dispatchEvent(new Event("project-changed"));
  await listSessionProjects("s1");
  window.dispatchEvent(new Event("op:browser-connection"));
  await listSessionProjects("s1");
  assert.equal(globalThis.listRequests.length, 3);
});

test("reconnecting after a disconnect emits project-changed while initial connect does not", async () => {
  let events = 0;
  const onChange = () => { events += 1; };
  window.addEventListener("project-changed", onChange);
  try {
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
    assert.equal(events, 0);
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: false } }));
    assert.equal(events, 0);
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
    assert.equal(events, 1);
    window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
    assert.equal(events, 1);
  } finally {
    window.removeEventListener("project-changed", onChange);
  }
});

test("no answer is not kept", async () => {
  globalThis.listReply = () => null;
  assert.equal(await listSessionProjects("s1"), null);
  assert.equal(peekSessionProjects("s1"), null);
  globalThis.listReply = (payload) => ({ projects: [{ id: "a" }], session_id: payload.session_id });
  assert.deepEqual((await listSessionProjects("s1")).projects, [{ id: "a" }]);
  assert.deepEqual(peekSessionProjects("s1").projects, [{ id: "a" }]);
  assert.equal(globalThis.listRequests.length, 2);
  window.dispatchEvent(new Event("project-changed"));
  assert.equal(peekSessionProjects("s1"), null);
});
