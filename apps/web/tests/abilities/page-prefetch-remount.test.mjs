// The idle read-ahead of the left-nav pages survives the sidebar mounting
// again halfway: the next mount goes on with the pages not yet read, and a
// finished run is not repeated.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";

const reads = [];
const gates = [];
const page = (name) => `export const ${name} = () => { globalThis.__reads.push(${JSON.stringify(name)}); return new Promise((resolve) => globalThis.__gates.push(resolve)); };`;
globalThis.__reads = reads;
globalThis.__gates = gates;
installLoader({
  stubs: {
    "@/lib/agents/agents-query": page("prefetchAgents"),
    "@/lib/agents/agent-models": "export const prefetchAgentModels = async () => {};",
    "@/lib/abilities/plugins-store": page("prefetchPlugins"),
    "@/lib/abilities/skills-store": page("prefetchSkills"),
    "@/lib/projects/history-projects": page("prefetchHistory"),
    "@/lib/net/application-list": page("refreshApplications"),
    "@/components/mcp/mcp-reads": page("prefetchMcp"),
    "@/components/programs/programs-reads": page("prefetchPrograms"),
    "@/components/scheduler/scheduler-reads": page("prefetchScheduler"),
    "@/components/memory/data/reads": page("prefetchMemory"),
    "@/components/capabilities/capabilities-page": "export default null;",
    "@/components/applications/applications-page": "export default null;",
    "@/components/history/history-page": "export default null;",
    "@/components/tasks/tasks-page": "export default null;",
  },
});

let idle = [];
globalThis.window = {
  requestIdleCallback: (callback) => { idle.push(callback); return idle.length; },
  cancelIdleCallback: () => {},
};

const { prefetchPagesWhenIdle } = await import("../../lib/abilities/page-prefetch.ts");
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

async function release() {
  while (gates.length) {
    gates.shift()();
    await tick();
  }
}

test("a remount halfway goes on with the rest, and a finished run is not repeated", async () => {
  const stop = prefetchPagesWhenIdle();
  idle.shift()();
  await tick();
  assert.deepEqual(reads, ["prefetchAgents"]);
  stop();
  gates.shift()();
  await tick();
  assert.deepEqual(reads, ["prefetchAgents"], "a stopped run reads nothing more");

  prefetchPagesWhenIdle();
  assert.equal(idle.length, 1, "the next mount schedules the rest");
  idle.shift()();
  await tick();
  await release();
  assert.deepEqual(reads, ["prefetchAgents", "prefetchPrograms", "prefetchPlugins", "prefetchSkills",
    "prefetchMcp", "refreshApplications", "prefetchHistory", "prefetchMemory", "prefetchScheduler"],
    "pages already started within 15 s are not read again");

  prefetchPagesWhenIdle();
  assert.equal(idle.length, 0, "a finished run is not scheduled again");
});
