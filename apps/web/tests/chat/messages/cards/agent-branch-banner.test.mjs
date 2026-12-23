/**
 * On a sub-agent branch the way back comes from the load, not the graph: a
 * bounded load ships graph: [], so the banner reads the server's
 * spawned_branch and returns to the conversation's newest turn rather than to
 * the spawning reply. The Spawned-from card would repeat it and goes away.
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/runtime-bridge/session/conversations":
      "export const openSessionAtBranch = async (id, head) => { globalThis.__opened.push([id, head]); };",
    "../list/transcript-view-scope": "export const useRowSessionId = () => 's1';",
  },
});
installDom({ pathname: "/s/s1" });
globalThis.__opened = [];

const { createElement: h } = await import("react");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");
const { runtimeState } = await import("../../../../lib/runtime-bridge/state.ts");
const { AgentBranchBanner } = await import("../../../../components/chat/messages/cards/agent-branch-banner.tsx");
const { SpawnedFromCard } = await import("../../../../components/chat/messages/cards/spawned-from-card.tsx");

const SPAWNED = {
  root_id: "agent-root", caller_id: "spawn-reply", caller_head_id: "caller-head",
  back_target: "newest-turn", first_reply: "agent-reply", label: "Reviewer",
};
// A graph that would name another way back, were it read.
const GRAPH = [
  { id: "spawn-reply", role: "assistant" },
  { id: "agent-root", role: "user", source: "agent_spawn", caller: "spawn-reply", branch_name: "from the graph" },
];

let view;
afterEach(async () => {
  await view?.unmount(); view = undefined;
  globalThis.__opened = [];
  delete runtimeState.conversations.s1;
});

async function banner(conversation) {
  runtimeState.conversations.s1 = { id: "s1", head_id: "agent-root", ...conversation };
  useSessionStore.setState({ currentSessionId: "s1" });
  view = await render(h(AgentBranchBanner));
  return view.container;
}

test("the banner names the agent and goes back to the conversation's newest turn", async () => {
  const container = await banner({ graph: [], spawned_branch: SPAWNED });
  assert.match(container.textContent, /Reviewer/);
  await view.act(async () => container.querySelector("button").click());
  assert.deepEqual(globalThis.__opened, [["s1", "newest-turn"]]);
});

test("a load that names no spawned branch draws no banner, whatever the graph says", async () => {
  assert.equal((await banner({ graph: GRAPH, spawned_branch: null })).textContent, "");
});

test("a spawn from the conversation's root has no turn to go back to", async () => {
  assert.equal((await banner({ graph: GRAPH, spawned_branch: { ...SPAWNED, caller_id: "ROOT" } })).textContent, "");
});

test("the Spawned-from card leaves the way back to the banner once the load names the branch", async () => {
  runtimeState.conversations.s1 = { id: "s1" };
  const msg = { id: "agent-root", role: "user", content: "", spawnedFrom: { callerId: "spawn-reply", label: "Main" } };
  view = await render(h(SpawnedFromCard, { msg }));
  const button = view.container.querySelector("button");
  await view.act(async () => button.click());
  assert.deepEqual(globalThis.__opened, [["s1", "spawn-reply"]]);
  runtimeState.conversations.s1 = { id: "s1", spawned_branch: SPAWNED };
  // The load publishes its rows with the branch it names.
  await view.act(async () => useSessionStore.setState({ messageOrder: { s1: ["agent-root"] } }));
  assert.equal(view.container.querySelector("button"), null);
});
