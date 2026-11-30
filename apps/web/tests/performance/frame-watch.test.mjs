/**
 * Long animation frames for the performance log (lib/performance/frame-watch.ts):
 * only frames over 50 ms, their longest scripts, capped per minute and sent
 * in idle batches; nothing else.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

const {
  createFrameRecorder, toRecord, routeOf, observableType, LONG_FRAME_MS, MAX_SCRIPTS,
} = await import("../../lib/performance/frame-watch.ts");

const frame = (duration, scripts = []) => ({
  entryType: "long-animation-frame", startTime: 1000, duration, blockingDuration: duration - 50,
  renderStart: 1000 + duration - 10, scripts,
});

test("only frames over the long-task line become records", () => {
  assert.equal(toRecord(frame(LONG_FRAME_MS - 1), "/chat", 0), null);
  const record = toRecord(frame(120), "/chat", 1_700_000_000_000);
  assert.equal(record.ms, 120);
  assert.equal(record.blocking, 70);
  assert.equal(record.render, 110);
  assert.equal(record.at, 1_700_000_001_000);
  assert.equal(record.route, "/chat");
  assert.equal(record.scripts, undefined);
});

test("a record keeps the longest scripts with their source position", () => {
  const scripts = [5, 40, 12, 30, 1].map((duration, index) => ({
    duration, sourceURL: `http://127.0.0.1:18200/_next/static/chunks/c${index}.js?v=1`,
    sourceFunctionName: index === 1 ? "renderList" : "", sourceCharPosition: 100 + index,
    invoker: "BUTTON.onclick", invokerType: "event-listener",
  }));
  const record = toRecord(frame(90, scripts), "/chat", 0);
  assert.equal(record.scripts.length, MAX_SCRIPTS);
  assert.deepEqual(record.scripts.map((script) => script.ms), [40, 30, 12]);
  assert.deepEqual(record.scripts[0], {
    ms: 40, url: "/_next/static/chunks/c1.js", fn: "renderList", pos: 101,
    invoker: "BUTTON.onclick", type: "event-listener",
  });
});

test("routes fold their ids", () => {
  assert.equal(routeOf("/s/3f9a0c2b7e6d4a1f9b2c/files"), "/s/:id/files");
  assert.equal(routeOf("/settings/providers"), "/settings/providers");
  assert.equal(routeOf("/"), "/");
});

test("long-animation-frame is preferred, longtask is the fallback", () => {
  assert.equal(observableType(["longtask", "long-animation-frame"]), "long-animation-frame");
  assert.equal(observableType(["longtask", "paint"]), "longtask");
  assert.equal(observableType(["paint"]), null);
  assert.equal(observableType(undefined), null);
});

function harness(options = {}) {
  let now = 0;
  const sent = [];
  const timers = [];
  const idle = [];
  const recorder = createFrameRecorder({
    send: (records) => sent.push(records),
    now: () => now,
    later: (callback, ms) => timers.push({ callback, ms }),
    whenIdle: (callback) => idle.push(callback),
    ...options,
  });
  return {
    recorder, sent, timers, idle,
    setNow: (value) => { now = value; },
    runTimers: () => timers.splice(0).forEach(({ callback }) => callback()),
    runIdle: () => idle.splice(0).forEach((callback) => callback()),
  };
}

const record = (ms) => ({ at: 0, ms, route: "/chat", entry: "long-animation-frame" });

test("records are batched and sent once the page is idle", () => {
  const h = harness();
  h.recorder.add(record(60));
  h.recorder.add(record(70));
  assert.equal(h.timers.length, 1, "one pending send for the whole batch");
  assert.equal(h.sent.length, 0);
  h.runTimers();
  assert.equal(h.sent.length, 0, "waits for idle");
  h.runIdle();
  assert.deepEqual(h.sent, [[record(60), record(70)]]);
  h.recorder.add(record(80));
  assert.equal(h.timers.length, 1, "a new batch schedules again");
});

test("each minute holds at most its cap", () => {
  const h = harness({ perMinute: 2 });
  assert.deepEqual([60, 61, 62].map((ms) => h.recorder.add(record(ms))), [true, true, false]);
  h.setNow(60_000);
  assert.equal(h.recorder.add(record(63)), true);
  h.recorder.flush();
  assert.deepEqual(h.sent[0].map((r) => r.ms), [60, 61, 63]);
});

test("a large batch is split and a hidden page sends at once", () => {
  const h = harness({ maxBatch: 2, perMinute: 10 });
  for (const ms of [51, 52, 53, 54, 55]) h.recorder.add(record(ms));
  h.recorder.flush();
  assert.deepEqual(h.sent.map((batch) => batch.length), [2, 2, 1]);
  assert.equal(h.recorder.held(), 0);
  h.runTimers();
  h.runIdle();
  assert.equal(h.sent.length, 3, "the scheduled send finds nothing left");
});
