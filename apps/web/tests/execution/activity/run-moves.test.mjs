// A move of a run reads again only the lists it changed.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const asked = [];
globalThis.answers = {
  roster: async () => { asked.push("roster"); return { agents: {}, outgoing: [], costs: {} }; },
  runs: async (_session, { head }) => { asked.push(`runs ${head}`); return { runs: [{ execution_id: `run_${head}` }], total: 1 }; },
  processes: async () => { asked.push("processes"); return { items: [], calls: [{ id: "c1", execution_id: "run_a" }, { id: "c2", execution_id: "run_b" }] }; },
};
installLoader({
  replace: {
    "/lib/net/execution/activity-roster-client.ts": "export const getActivityRoster = (...a) => globalThis.answers.roster(...a);",
    "/lib/net/execution/activity-runs-client.ts": "export const getActivityRuns = (...a) => globalThis.answers.runs(...a);",
    "/lib/net/execution/process-client.ts": "export const getSessionProcesses = (...a) => globalThis.answers.processes(...a); export const getProcess = async () => null;",
  },
});
installDom({ pathname: "/chat" });
document.visibilityState = "visible";
const { createElement: h } = await import("react");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { activityReadStart, forgetActivityReads, openExecutionsKey, rememberActivityRead } = await import("../../../lib/execution/activity-reads.ts");
const { useAgentRoster } = await import("../../../components/right-sidebar/running/use-agent-roster.ts");
const { useWorkRuns } = await import("../../../components/right-sidebar/running/runs/use-work-runs.ts");
const { useManagedProcesses } = await import("../../../lib/execution/use-managed-processes.ts");

const run = (id, extra = {}) => ({ execution_id: id, session_id: "s", status: "running", status_version: 1, capabilities: {}, ...extra });
const list = (...runs) => rememberActivityRead("executions", openExecutionsKey("s"), { snapshots: Object.fromEntries(runs.map((one) => [one.execution_id, one])) }, activityReadStart("s"));
const move = (execution, extra = {}) => window.dispatchEvent(new CustomEvent("op:execution-update", { detail: { execution: { ...execution, status_version: 2 }, conversations: ["s"], open_calls: ["c1"], ...extra } }));
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
afterEach(() => { forgetActivityReads(); asked.length = 0; });

async function shown(hook, check) {
  useSessionStore.setState({ wsStatus: "open" });
  let value;
  const Probe = () => { value = hook(); return null; };
  const view = await render(h(Probe));
  try {
    await view.act(() => wait(5));
    asked.length = 0;
    await check((change) => view.act(async () => { change(); await wait(1100); }), () => value);
  } finally { await view.unmount(); }
}

const NO_BRANCHES = [];
test("the roster is read for a helper's step, also one working in this conversation, not for the conversation's own", async () => {
  const [own, helper] = [run("run_a"), run("j_1")];
  list(own, helper);
  await shown(() => useAgentRoster(true, "s", NO_BRANCHES), async (after) => {
    await after(() => move(own));
    assert.deepEqual(asked, []);
    await after(() => move(helper));
    assert.deepEqual(asked, ["roster"]);
    await after(() => move(helper, { conversations: ["elsewhere"] }));
    assert.deepEqual(asked, ["roster"]);
  });
});

const HEADS = ["a", "b"];
test("the chart reads the branch that shows the run, and every branch for a run it does not know", async () => {
  list(run("run_a"), run("run_new"));
  await shown(() => useWorkRuns("s", HEADS, true), async (after) => {
    await after(() => move(run("run_a")));
    assert.deepEqual(asked, ["runs a"]);
    await after(() => move(run("run_new")));
    assert.deepEqual(asked.slice(1), ["runs a", "runs b"]);
  });
});

test("a call that returned leaves the list without a read; a new one is read", async () => {
  list(run("run_a"), run("run_b"));
  await shown(() => useManagedProcesses(true, "s", null), async (after, value) => {
    await after(() => move(run("run_a"), { open_calls: [] }));
    assert.deepEqual([asked.length, value().calls.map((call) => call.id)], [0, ["c2"]]);
    await after(() => move(run("run_a"), { open_calls: ["c3"] }));
    assert.deepEqual([asked.length, value().calls.length], [1, 2]);
  });
});
