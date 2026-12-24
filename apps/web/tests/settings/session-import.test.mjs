// Importing conversations of other agents: a few in each request, and what is said of the results.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader();
const I = await import("../../lib/settings/session-import.ts");

test("every conversation is asked for once, a few at a time", () => {
  assert.deepEqual(I.batches([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]]);
  assert.deepEqual(I.batches([]), []);
});

test("one that was made or went on counts as imported; one without a reply does not", () => {
  const rows = ["created", "appended", "unchanged", "empty", "failed"].map((status) => ({ status }));
  assert.deepEqual(I.countResults(rows), { done: 2, failed: 1 });
});
