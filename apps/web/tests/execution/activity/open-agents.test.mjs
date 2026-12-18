// What Activity knows of each agent from what is open: counts of what waits
// for the reader, how a sub-agent stands, and what a stop reaches.
import assert from "node:assert/strict";
import test from "node:test";
import { openAgents } from "../../../lib/execution/activity-model.ts";
import { openExecutions } from "./fixtures/open-executions.mjs";

const caps = { pause: false, step: false, steer: false, retry: false, fork: false };
const run = (execution_id, status, parent_execution_id = null, extra = {}) => ({
  execution_id, status, parent_execution_id, started_at: 100, capabilities: caps, ...extra,
  ...(execution_id.startsWith("j_") ? { display: { kind: "job_agent" } } : {}),
});
const on = (branches, ...ids) => item => ids.includes(item.execution_id) ? { ...item, branches } : item;
const read = (executions, extra = {}) => openAgents({ executions: openExecutions(executions).executions, programs: [], calls: [], facts: {}, approvals: new Set(), ...extra });
const facts = (agent_status, extra = {}) => ({ agent_status, queued: false, usage: null, ...extra });

test("a question deep in a tree counts once on the main agent for each sub-agent above it, and once on each of them", () => {
  const agents = read([run("turn", "running"), run("j_a", "running", "turn"), run("j_b", "running", "j_a"), run("tool", "paused", "j_b")]);
  assert.equal(agents.mainAgent(null).waiting, 2);
  assert.deepEqual(["j_a", "j_b"].map(agents.waitsUnder), [1, 1]);
  assert.equal(agents.statusOf("j_a", null, "rest"), "input");
  assert.equal(read([run("turn", "paused")]).mainAgent(null).waiting, 1);
});

test("an approval, a server's word and an ended sub-agent each read as themselves", () => {
  const executions = [run("turn", "running"), run("j_ask", "paused", "turn"), run("j_run", "running", "turn"), run("j_slow", "running", "turn")];
  const agents = read(executions, { approvals: new Set(["j_ask"]), facts: { j_run: facts("needs input"), j_slow: facts("stalled") } });
  assert.equal(agents.statusOf("j_ask", null, "rest"), "approval");
  assert.equal(agents.statusOf("j_slow", facts("stalled"), "rest"), "stalled");
  assert.equal(agents.mainAgent(null).waiting, 2);
  // Nothing of it is open: how the runs say it came out.
  assert.equal(agents.statusOf("j_gone", facts("idle"), "err"), "failed");
  assert.equal(agents.statusOf("j_gone", facts("running"), "rest"), "idle");
});

test("a program or a call keeps the sub-agents above it running after their own execution ended", () => {
  const call = { id: "c", execution_id: "tool", name: "bash", description: "", command: "", started_at: 1, status: "running" };
  const agents = read([run("turn", "completed"), run("j_a", "completed", "turn"), run("tool", "paused", "j_a")],
    { programs: [{ id: "p", execution_id: "gone", status: "running", sub_agents: ["j_p"] }], calls: [call, { ...call, id: "cut", status: "unknown" }] });
  assert.equal(agents.statusOf("j_p", null, "rest"), "running");
  // Cut short with its call still out, a pause is history and the call says it runs.
  assert.equal(agents.statusOf("j_a", null, "rest"), "running");
  assert.equal(agents.mainAgent(null).waiting, 0);
});

test("a stop goes to the topmost sub-agents still going, and reaches a scheduled run's only when it waits", () => {
  const agents = read([run("turn", "running"), run("j_a", "running", "turn"), run("j_b", "running", "j_a"), run("j_c", "running", "j_old"), run("j_old", "completed", "turn"),
    run("timed", "running", null, { scheduled_task_id: "t" }), run("j_task", "running", "timed"), run("j_wait", "paused", "timed")]);
  const main = agents.mainAgent(null);
  assert.deepEqual(main.stoppable.map(item => item.execution_id).sort(), ["j_a", "j_c", "j_wait"]);
  assert.equal(main.waiting, 1);
});

test("each branch holds the runs on it, with what they started", () => {
  const open = openExecutions([run("turn_a", "running"), run("j_a", "running", "turn_a", { started_at: 101 }), run("turn_b", "paused"), run("j_b", "paused", "turn_b")])
    .executions.map(on(["a"], "turn_a", "j_a")).map(on(["b"], "turn_b", "j_b"));
  const call = { id: "c", execution_id: "turn_a", name: "agent", description: "", command: "", started_at: 120, status: "running" };
  const agents = openAgents({ executions: open, programs: [], calls: [call], facts: {}, approvals: new Set() });
  const [a, b] = [agents.mainAgent("a"), agents.mainAgent("b")];
  assert.deepEqual([a.waiting, b.waiting], [0, 2]);
  assert.deepEqual([a.stoppable, b.stoppable].map(list => list.map(item => item.execution_id)), [["j_a"], ["j_b"]]);
  assert.deepEqual([a.since, a.call?.id, b.since, b.call], [100, "c", null, null]);
});
