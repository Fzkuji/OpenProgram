import { test } from "node:test";
import assert from "node:assert/strict";
import { holdOrder } from "../../../components/sidebar/sessions/held-order.ts";
const ids = (rows) => rows.map((r) => r.id);
const rows = (...names) => names.map((id) => ({ id }));
test("rows keep their held order when activity re-sorts them", () => {
  assert.deepEqual(ids(holdOrder(["a", "b", "c"], rows("c", "a", "b"))), ["a", "b", "c"]);
});
test("a new conversation takes its sorted place and a gone one is dropped", () => {
  assert.deepEqual(ids(holdOrder(["a", "b", "c"], rows("n", "c", "a"))), ["n", "a", "c"]);
});
