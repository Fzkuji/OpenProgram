// Settings opening reads every page ahead at idle, a few reads per slice,
// so none of them run in the task that draws the page.
import assert from "node:assert/strict";
import { test } from "node:test";

const { runInIdleSlices, runPrefetchQueue } = await import("../../lib/settings/idle-slices.ts");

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

test("runPrefetchQueue bounds concurrency, logs failures without stopping, and supports stop()", async () => {
  let active = 0;
  let maxActive = 0;
  const started = [];
  const gates = [];
  const realWarn = console.warn;
  const warned = [];
  console.warn = (...args) => warned.push(args);

  try {
    const tasks = [0, 1, 2, 3, 4].map((n) => () => {
      started.push(n);
      active += 1;
      maxActive = Math.max(maxActive, active);
      return new Promise((resolve, reject) => {
        gates.push({ n, resolve, reject });
      }).finally(() => {
        active -= 1;
      });
    });

    const stop = runPrefetchQueue(tasks, { concurrency: 2, initialDelayMs: 0, gapMs: 0, scope: {} });
    assert.deepEqual(started, [], "nothing starts synchronously");

    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.deepEqual(started, [0, 1], "at most 2 tasks start initially");
    assert.equal(maxActive, 2);

    gates[0].reject(new Error("network"));
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(warned.length, 1);
    assert.deepEqual(started, [0, 1, 2], "next task starts after failure");
    assert.equal(maxActive, 2);

    stop();
    gates[1].resolve();
    gates[2].resolve();
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.deepEqual(started, [0, 1, 2], "stop() cancels queued tasks 3 and 4");
  } finally {
    console.warn = realWarn;
  }
});
