/**
 * Long animation frames for the performance log (lib/performance/frame-watch.ts):
 * only frames over 50 ms, their longest scripts, capped per minute and sent
 * in idle batches; nothing else.
 */
import assert from "node:assert/strict";
import { readdirSync } from "node:fs";
import { test } from "node:test";

const {
  controlOf, createFrameRecorder, toRecord, routeOf, observableType, FORMAT, LONG_FRAME_MS, MAX_SCRIPTS,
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
  assert.equal(record.style, 10);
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

test("the parts of a frame are durations", () => {
  // The numbers Chromium gave for a click that added 20,000 lines: a script before the rendering, two in it.
  const scripts = [
    { startTime: 1005, duration: 73, forcedStyleAndLayoutDuration: 4 },
    { startTime: 1190.9, duration: 40 }, { startTime: 1231.3, duration: 29 },
  ];
  const entry = { ...frame(261.3, scripts), renderStart: 1153.4, styleAndLayoutStart: 1231, paintTime: 1261.3, presentationTime: 1270.2 };
  const record = toRecord(entry, "/chat", 0);
  assert.equal(record.v, FORMAT);
  assert.deepEqual([record.script, record.forced, record.style, record.paint], [142, 4, 38.9, 8.9]);
  const bare = toRecord({ entryType: "longtask", startTime: 0, duration: 130 }, "/chat", 0);
  assert.deepEqual(bare, { v: FORMAT, at: 0, ms: 130, blocking: 80, route: "/chat", entry: "longtask" });
});

test("a development build is marked and the product's is not", () => {
  assert.equal(toRecord(frame(90), "/chat", 0, { dev: true }).dev, true);
  assert.equal("dev" in toRecord(frame(90), "/chat", 0, { dev: false }), false);
});

test("a frame names the control that was used in it, by its name in the code", () => {
  const uses = [{ at: 900, control: "earlier" }, { at: 1005, control: "model" }, { at: 1050, control: "later" }];
  const entry = (firstUIEventTimestamp) => ({ ...frame(90), firstUIEventTimestamp });
  assert.equal(toRecord(entry(1004.9), "/chat", 0, { uses }).control, "model");
  assert.equal(toRecord(entry(0), "/chat", 0, { uses }).control, undefined, "no input in the frame");
  assert.equal(toRecord(entry(1080), "/chat", 0, { uses }).control, undefined, "an input that used no control");
});

const element = (attributes) => ({
  closest: (selector) => {
    const name = selector.slice(1, -1);
    return name in attributes ? { getAttribute: () => attributes[name] } : null;
  },
});

test("a control is known by data-control, then by its component, and never by data", () => {
  assert.equal(controlOf(element({ "data-control": "model", "data-slot": "select-trigger" })), "model");
  assert.equal(controlOf(element({ "data-slot": "select-trigger" })), "select-trigger");
  assert.equal(controlOf(element({ "data-slot": "Holiday plans" })), undefined);
  assert.equal(controlOf(element({ "data-slot": "3f9a0c2b7e6d" })), undefined);
  assert.equal(controlOf(null), undefined);
});

test("no name in a record comes from what a person wrote", () => {
  const script = (fields) => toRecord(frame(90, [{ duration: 40, ...fields }]), "/chat", 0).scripts[0];
  assert.equal(script({ invoker: "IMG[src=http://127.0.0.1/files/Holiday%20plans.png].onload" }).invoker, "IMG.onload");
  assert.equal(script({ invoker: "BUTTON#open-Holiday.plans.onclick" }).invoker, "BUTTON.onclick");
  assert.equal(script({ invoker: "http://127.0.0.1:18200/_next/static/chunks/c1.js?dpl=1" }).invoker, "/_next/static/chunks/c1.js");
  assert.equal(script({ invoker: "TimerHandler:setTimeout" }).invoker, "TimerHandler:setTimeout");
  assert.equal(script({ sourceURL: "http://127.0.0.1/files/Holiday%20plans.js" }).url, "(other)");
  assert.equal(script({ sourceURL: "chrome-extension://abcdef/Holiday plans.js" }).url, "chrome-extension:");
  assert.equal(script({ sourceFunctionName: "Holiday plans" }).fn, undefined);
  assert.equal(script({ sourceFunctionName: "get isOpen" }).fn, "get isOpen");
  assert.equal(routeOf("/programs/Holiday%20plans"), "/programs/:id");
  assert.equal(routeOf("/skills/holiday-plans/packing"), "/skills/:id/:id");
  assert.equal(routeOf("/s/holiday"), "/s/:id");
});

test("every page of the app keeps its own route", () => {
  const app = new URL("../../app/", import.meta.url);
  const pages = readdirSync(app, { recursive: true })
    .filter((file) => /(?:^|[\\/])page\.tsx$/.test(file))
    .map((file) => `/${file.split(/[\\/]/).slice(0, -1).filter((part) => !part.startsWith("(")).join("/")}`);
  assert.ok(pages.length > 30);
  assert.deepEqual(pages.map(routeOf), pages);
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
