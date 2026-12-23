import assert from "node:assert/strict";
import { test } from "node:test";

const { readAhead, SLOW_CONNECTION_MS } = await import("../../lib/net/read-ahead.ts");

function parts(count) {
  const open = [];
  let most = 0;
  const loads = Array.from({ length: count }, () => () => new Promise((resolve, reject) => {
    open.push({ resolve, reject });
    most = Math.max(most, open.length);
  }));
  return { open, loads, most: () => most };
}
const settle = () => new Promise((resolve) => setImmediate(resolve));

test("the next batch is asked for only when the one before has arrived", async () => {
  const { open, loads, most } = parts(5);
  let clock = 0;
  const done = readAhead(loads, { later: (next) => next(), spacing: 0, now: () => clock });
  await settle();
  assert.equal(open.length, 2);
  open.shift().resolve();
  await settle();
  assert.equal(open.length, 1, "one of the batch is still on its way");
  while (open.length) { open.shift().resolve(); await settle(); }
  assert.equal(most(), 2);
  clock = 1;
  assert.equal(await done, true);
});

test("a slow connection is said to be slow, and a part that fails does not end the reading", async (t) => {
  t.mock.method(console, "warn", () => {});
  const { open, loads } = parts(3);
  let clock = 0;
  const done = readAhead(loads, { later: (next) => next(), spacing: 0, now: () => clock });
  await settle();
  open.shift().reject(new Error("offline"));
  clock = SLOW_CONNECTION_MS;
  open.shift().resolve();
  await settle();
  open.shift().resolve();
  assert.equal(await done, false);
  assert.equal(console.warn.mock.callCount(), 1);
});

test("the time between batches does not count as the connection's", async () => {
  let clock = 0;
  const later = (next) => { clock += SLOW_CONNECTION_MS; next(); };
  assert.equal(await readAhead([async () => {}, async () => {}, async () => {}], { later, spacing: 0, now: () => clock }), true);
});
