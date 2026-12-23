import { test } from "node:test";
import assert from "node:assert/strict";
import { applyTranscriptChanges } from "../../../lib/chat/transcript/model/apply-transcript-update.ts";

const view = (...rows) => ({ order: rows.map((r) => r.id), rows: Object.fromEntries(rows.map((r) => [r.id, r])) });
const context = { holdsTurn: () => true, atLatest: true };

test("a tool call that arrives after a retry ends the retry notice", () => {
  const start = view({ id: "r", role: "assistant", content: "", status: "streaming", blocks: [], retryStatus: { attempt: 2, receivedAt: 1 } });
  const change = { kind: "item_upsert", turnId: "t", rowId: "r", list: "blocks", index: 0, item: { type: "tool", id: "b1", tool: "bash" } };
  const next = applyTranscriptChanges(start, [change], context);
  assert.equal(next.rows.r.blocks.length, 1);
  assert.equal(next.rows.r.retryStatus, undefined);
});

test("a card added to the reply leaves the retry notice alone", () => {
  const start = view({ id: "r", role: "assistant", content: "", status: "streaming", retryStatus: { attempt: 2, receivedAt: 1 } });
  const change = { kind: "item_upsert", turnId: "t", rowId: "r", list: "attachCards", item: { id: "c", attach: { status: "running" } } };
  assert.equal(applyTranscriptChanges(start, [change], context).rows.r.retryStatus.attempt, 2);
});
