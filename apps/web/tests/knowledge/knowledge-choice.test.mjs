/** The composer's choice of collections: a stored conversation keeps it on the branch, a draft until its first message. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";
import { settle } from "../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/chat/top-bar/bound-chat": "export const useBoundChat = () => globalThis.__chat;",
    "@/lib/net/ws/changes": "export const useChanged = () => {};",
    "@/lib/format-utils/toast": "export const showToast = (message) => { (globalThis.__toasts ??= []).push(message); };",
    "@/lib/agents/settle-agent-invocation": "export const conversationAgentId = () => 'main';",
    "@/lib/session-store": "const state = () => ({ conversations: { c1: {}, far: { machine_id: 'ssh1' } }, pendingProjectsByChat: { draft: 'p1' } }); export const useSessionStore = (read) => read(state());",
    "@/lib/files/files-here": "export const useChatFilesHere = () => globalThis.__here !== false;",
    "@/lib/session-store/session-scope": [
      "import { useSyncExternalStore } from 'react';",
      "const patchSettings = (patch) => { globalThis.__settings = { ...globalThis.__settings, ...patch }; for (const run of globalThis.__runs) run(); };",
      "globalThis.__runs = new Set();",
      "export const useSessionScope = (read) => { const settings = useSyncExternalStore((run) => { globalThis.__runs.add(run); return () => globalThis.__runs.delete(run); }, () => globalThis.__settings); return read({ settings, patchSettings }); };",
    ].join("\n"),
  },
});
installDom({ pathname: "/chat" });
const { createElement } = await import("react");
const { useKnowledgeChoice } = await import("../../components/chat/composer/controls/toggles/use-knowledge-choice.ts");

let stored = null, refuse = false;
const calls = [];
globalThis.fetch = async (url, init = {}) => {
  calls.push([init.method ?? "GET", String(url), init.body ? JSON.parse(init.body) : undefined]);
  const reply = (body, status = 200) => new Response(JSON.stringify(body), { status });
  if (init.method === "PUT") {
    if (refuse) return reply({ error: "gone", code: "branch_not_found" }, 409);
    stored = JSON.parse(init.body).choice;
    return reply({ choice: stored });
  }
  return reply({ choice: String(url).includes("session_id=c1") ? stored : null, default: ["a"],
    collections: ["a", "b"].map((id) => ({ id, name: id, description: "", status: "ready", documents: 1, everywhere: id === "a" })) });
};
let now;
const Probe = ({ open }) => { now = useKnowledgeChoice(open); return null; };
const names = () => now.used.map((item) => item.id);

test("nothing is read until the menu opens; a change is stored on the branch, and a refused one goes back", async () => {
  globalThis.__chat = { sessionId: "c1", chatKey: null };
  globalThis.__settings = { active_branch_id: "b1" };
  const view = await render(createElement(Probe, { open: false }));
  await settle(view);
  assert.equal(calls.length, 0);
  await view.unmount();
  const opened = await render(createElement(Probe, { open: true }));
  await settle(opened);
  assert.deepEqual([names(), now.choice], [["a"], null], "without a choice: those of the project and the Agent");
  await opened.act(() => now.toggle("b"));
  await settle(opened);
  assert.deepEqual(calls.at(-1), ["PUT", "/api/knowledge/use", { session_id: "c1", branch_id: "b1", choice: ["a", "b"] }]);
  refuse = true;
  await opened.act(() => now.choose([]));
  await settle(opened);
  assert.deepEqual(names(), ["a", "b"]);
  assert.equal(globalThis.__toasts.length, 1);
  refuse = false;
  await opened.unmount();
});

test("a draft keeps its choice for the first message", async () => {
  globalThis.__chat = { sessionId: null, chatKey: "draft" };
  globalThis.__settings = {};
  calls.length = 0;
  const view = await render(createElement(Probe, { open: true }));
  await settle(view);
  assert.ok(calls[0][1].includes("project_id=p1") && calls[0][1].includes("agent_id=main"));
  await view.act(() => now.toggle("a"));
  await settle(view);
  assert.deepEqual([globalThis.__settings.knowledge, calls.length], [[], 1], "nothing is sent, and none is a choice of its own");
  await view.unmount();
});

test("the choice is offered where the conversation can search", async () => {
  globalThis.__settings = {};
  const offered = async (sessionId, here = true) => {
    globalThis.__chat = { sessionId, chatKey: null };
    globalThis.__here = here;
    const view = await render(createElement(Probe, { open: false }));
    const answers = [now.available(null), now.available("claude-code"), now.available("cursor")];
    await view.unmount();
    return answers;
  };
  assert.deepEqual(await offered("c1"), [true, true, false], "Cursor takes no tools");
  assert.deepEqual(await offered("far"), [true, false, false], "an outside agent on another machine gets none");
  assert.deepEqual(await offered("c1", false), [false, false, false], "another computer's OpenProgram keeps the conversation");
});
