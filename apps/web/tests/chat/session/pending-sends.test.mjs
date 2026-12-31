import assert from "node:assert/strict";
import test from "node:test";
import { settlePendingSends } from "../../../lib/session-store/messages/pending-sends.ts";

const now = 1_800_000_000_000;
const user = (id, content, status, timestamp = now) => ({ id, role: "user", content, status, timestamp });

test("a send the load holds is replaced by the loaded turn", () => {
  const loaded = user("u1", "hello", "done", now + 800);
  assert.deepEqual(settlePendingSends([loaded, user("pending_1", "hello", "pending")], "pending_1"), [loaded]);
});

test("the send in flight keeps its row; the row of one that has ended goes", () => {
  const waiting = user("pending_2", "hello", "pending");
  assert.deepEqual(settlePendingSends([user("pending_1", "hello", "pending"), waiting], "pending_2"), [waiting]);
});

test("an earlier turn with the same words does not stand in for the send in flight", () => {
  const rows = [user("u0", "ok", "done", now - 60_000), user("pending_1", "ok", "pending")];
  assert.deepEqual(settlePendingSends(rows, "pending_1"), rows);
});
