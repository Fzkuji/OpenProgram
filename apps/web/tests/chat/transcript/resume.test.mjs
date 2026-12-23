/** What a client says of the rows it holds, and the rows it has after the answer. */
import assert from "node:assert/strict";
import { test } from "node:test";
import { positionOf, wholeTurns } from "../../../lib/chat/transcript/model/resume.ts";
import { rowsOfTurns } from "../../../lib/chat/transcript/model/turn-rows.ts";

const call = (id, result) => ({ id, type: "tool", tool: "lookup", tool_call_id: id, input: "{}", ...(result ? { result } : {}) });
const tool = (id, status) => ({ id, tool: "lookup", status });
const user = { id: "u", role: "user", content: "go", status: "done", siblingIndex: 2, siblingTotal: 2, prevSiblingId: "v" };
const reply = {
  id: "a", role: "assistant", status: "running", content: "One \u{1F642}", blocks: [call("k1"), { id: "text:0", type: "text", text: "One \u{1F642}" }],
  tools: [tool("k1", "running")], usage: { input: 1 },
};
const held = Object.fromEntries(rowsOfTurns([{ id: "u", rows: [user, reply] }]).map((row) => [row.id, row]));
const turns = (...rows) => [{ id: "u", rows }];

test("a position names what the client has of each reply still written, in UTF-16 units", () => {
  assert.deepEqual(positionOf("r:1", "u", "u", Object.values(held)), {
    stamp: "r:1", first: "u", last: "u", replies: { a: { blocks: 2, last: "text:0", text: 6, content: 6, thinking: 0 } },
  });
  assert.deepEqual(positionOf("r:1", "u", "u", [{ ...held.a, status: "done" }, { ...held.a, localAnchor: "tail" }, { ...held.a, blocks: [] }]).replies, {});
});

test("a row named as the same keeps what it has and takes what the rows around it say now", () => {
  const [turn] = wholeTurns(turns({ id: "u", same: true, siblingIndex: 1, siblingTotal: 1 }), held);
  assert.deepEqual(turn.rows, [{ id: "u", role: "user", content: "go", status: "done", siblingIndex: 1, siblingTotal: 1 }]);
});

test("a reply that went on is the part the client has and what follows, its changed calls in their place", () => {
  const sent = {
    id: "a", role: "assistant", status: "running", content: " more",
    blocks: [{ id: "text:0", type: "text", text: " more" }, call("k2")], tools: [tool("k2", "running")],
    kept: { blocks: 1, tools: 1, text: 6, content: 6, changed: [{ index: 0, block: call("k1", "found"), toolIndex: 0, tool: tool("k1", "done") }] },
  };
  const whole = {
    id: "a", role: "assistant", status: "running", content: "One \u{1F642} more",
    blocks: [call("k1", "found"), { id: "text:0", type: "text", text: "One \u{1F642} more" }, call("k2")],
    tools: [tool("k1", "done"), tool("k2", "running")],
  };
  assert.deepEqual(wholeTurns(turns(sent), held)[0].rows, rowsOfTurns(turns(whole)));
  assert.equal(held.a.blocks[0].result, undefined, "what is held is not written to");
});

test("an answer that names more than the client holds is not taken", () => {
  assert.equal(wholeTurns(turns({ id: "x", same: true }), held), undefined);
  assert.equal(wholeTurns(turns({ id: "a", blocks: [], kept: { blocks: 5, tools: 0, changed: [] } }), held), undefined);
  assert.equal(wholeTurns(turns({ id: "a", blocks: [{ text: "x" }], kept: { blocks: 1, tools: 0, text: 99, changed: [] } }), held), undefined);
});
