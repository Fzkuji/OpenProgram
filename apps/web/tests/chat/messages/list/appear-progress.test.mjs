import assert from "node:assert/strict";
import { test } from "node:test";
import {
  appearProgress, noteMessageArrival, notePendingIndicator,
} from "../../../../lib/session-store/messages/message-arrivals.ts";

test("a row that takes the indicator's place goes on from where the indicator was", () => {
  const now = performance.now();
  noteMessageArrival("reply");
  notePendingIndicator(false);
  assert.equal(appearProgress("reply", 1000, now + 5), 0);
  notePendingIndicator(true, now - 120);
  assert.equal(appearProgress("reply", 1000, now + 5), 125);
  notePendingIndicator(true, now - 400);
  assert.equal(appearProgress("reply", 1000, now + 5), null);
  notePendingIndicator(true, now - 120);
  assert.equal(appearProgress("server-reply", 1000, now), 120);
  notePendingIndicator(false);
  assert.equal(appearProgress("old", 1000, now), null);
  assert.equal(appearProgress("reply", 1000, now + 2000), null);
});
