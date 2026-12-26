// Every tool block the page holds has the state of its call.
import assert from "node:assert/strict";
import { test } from "node:test";
import { rowsOfTurns } from "../../../../lib/chat/transcript/model/turn-rows.ts";

const call = (fields) => ({ type: "tool", tool: "x", tool_call_id: "c", ...fields });
const statesOf = (status, ...calls) => rowsOfTurns([{ id: "t", rows: [{ id: "r", status, blocks: calls.map(call) }] }])[0].blocks.map((block) => block.state);

test("a state the server sent stays, whatever else the block says", () => {
  assert.deepEqual(statesOf("done", { state: "not_run", reason: "declined", is_error: true, outcome: "failed" }), ["not_run"]);
});

test("a call of an older computer gets its state from its outcome, its result or its reply", () => {
  assert.deepEqual(statesOf("done", { outcome: "not_started", is_error: true }, { outcome: "cancelled", is_error: true }, { outcome: "unknown" },
    { outcome: "completed", is_error: true }, { is_error: true }, { result: "" }, {}), ["not_run", "stopped", "unknown", "failed", "failed", "done", "done"]);
  assert.deepEqual(["running", "paused", "cancelled", "error"].map((status) => statesOf(status, {})[0]), ["running", "running", "stopped", "unknown"]);
  assert.deepEqual(statesOf("running", { provider_executed: true }), ["done"]);
});

test("a row with nothing to add passes through, and the turns stay as sent", () => {
  const plain = { id: "plain", content: "hello" };
  const turns = [{ id: "t", rows: [plain, { id: "r", blocks: [call({ result: "out" })] }] }];
  const before = JSON.stringify(turns);
  assert.equal(rowsOfTurns(turns)[0], plain);
  assert.equal(JSON.stringify(turns), before, "a history window counts the bytes that travelled");
});
