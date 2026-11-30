// Settings opening reads every page ahead at idle, a few reads per slice,
// so none of them run in the task that draws the page.
import assert from "node:assert/strict";
import { test } from "node:test";

const { runInIdleSlices } = await import("../../lib/settings/idle-slices.ts");

function idleScope() {
  const pending = [];
  return {
    pending,
    requestIdleCallback: (callback) => { pending.push(callback); return pending.length; },
    cancelIdleCallback: (handle) => { pending[handle - 1] = null; },
    /** Run the oldest slice with `ms` of idle time left in it. */
    slice(ms) {
      const callback = pending.shift();
      let left = ms;
      callback?.({ timeRemaining: () => { const now = left; left -= 1; return Math.max(0, now); } });
    },
  };
}

test("nothing runs at once; each slice runs what fits, one at least, in order", () => {
  const scope = idleScope();
  const ran = [];
  runInIdleSlices([1, 2, 3, 4, 5].map((n) => () => ran.push(n)), scope);
  assert.deepEqual(ran, [], "the opening task runs none of them");
  scope.slice(0);
  assert.deepEqual(ran, [1], "a slice with no time left still runs one");
  scope.slice(3.5);
  assert.deepEqual(ran, [1, 2, 3, 4], "the rest of the slice runs more");
  scope.slice(0);
  assert.deepEqual(ran, [1, 2, 3, 4, 5]);
  assert.equal(scope.pending.length, 0, "nothing scheduled once the queue is empty");
});

test("a failing task is logged and the rest still run; stopping drops what is left", () => {
  const scope = idleScope();
  const ran = [];
  const realWarn = console.warn;
  const warned = [];
  console.warn = (...args) => warned.push(args);
  try {
    const stop = runInIdleSlices([() => { throw new Error("boom"); }, () => ran.push("b"), () => ran.push("c")], scope);
    scope.slice(2.5);
    assert.deepEqual(ran, ["b"]);
    assert.equal(warned.length, 1);
    stop();
    scope.slice(10);
    assert.deepEqual(ran, ["b"], "stopped: the rest never runs");
  } finally {
    console.warn = realWarn;
  }
});

test("without requestIdleCallback it runs one task per timer turn", async () => {
  const ran = [];
  runInIdleSlices([() => ran.push(1), () => ran.push(2)], {});
  assert.deepEqual(ran, []);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(ran, [1]);
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.deepEqual(ran, [1, 2]);
});
