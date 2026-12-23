import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && !/\.[a-z]+$/.test(specifier)) return nextResolve(`${specifier}.ts`, context);
    return nextResolve(specifier, context);
  },
});

const { BOT_SHAPES } = await import("../../components/avatar/bot/catalog.ts");
const { resetWarming, shapeReady, startWarming, wantShape, warmShapes, watchShapes } = await import("../../components/avatar/bot/warm.ts");
const { loadBotRuntime } = await import("../../components/avatar/bot/runtime.ts");

/** Timers and idle callbacks that run only when told, in order. */
function fakeScheduler() {
  const tasks = [];
  const realSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (run) => { tasks.push({ run, kind: "task" }); return tasks.length; };
  globalThis.requestIdleCallback = (run) => { tasks.push({ run, kind: "idle" }); return tasks.length; };
  return {
    tasks,
    step() { const next = tasks.shift(); next.run(); return next.kind; },
    restore() { globalThis.setTimeout = realSetTimeout; delete globalThis.requestIdleCallback; },
  };
}

function fakeRuntime() {
  const prepared = [];
  return { prepared, runtime: { prepare: (shape) => prepared.push(shape) } };
}

/** Runs what is scheduled until nothing is; answers the kinds that ran. */
function drain(clock) {
  const kinds = [];
  while (clock.tasks.length) kinds.push(clock.step());
  return kinds;
}

test("a page prepares the shapes of the characters it shows, one per task, and no others", () => {
  resetWarming();
  const clock = fakeScheduler();
  try {
    const { runtime, prepared } = fakeRuntime();
    wantShape("rocket");
    wantShape("ghost");
    assert.equal(clock.tasks.length, 0, "nothing runs before the renderer is in");
    startWarming(runtime);
    assert.equal(clock.tasks.length, 1, "one shape at a time");
    assert.deepEqual(drain(clock), ["task", "task"]);
    assert.deepEqual(prepared, ["rocket", "ghost"]);
    assert.deepEqual(BOT_SHAPES.filter(shapeReady).sort(), ["ghost", "rocket"]);
  } finally {
    clock.restore();
  }
});

test("a page that shows no character prepares nothing", () => {
  resetWarming();
  const clock = fakeScheduler();
  try {
    const { runtime, prepared } = fakeRuntime();
    startWarming(runtime);
    drain(clock);
    assert.deepEqual(prepared, []);
  } finally {
    clock.restore();
  }
});

test("what a control will show is prepared in idle time, once, after what a character waits for", () => {
  resetWarming();
  const clock = fakeScheduler();
  try {
    const { runtime, prepared } = fakeRuntime();
    wantShape("rocket");
    startWarming(runtime);
    drain(clock);
    warmShapes(["cat", "rocket", "cat", "mug", "star"]);
    warmShapes(["star", "cat"]);
    assert.equal(clock.step(), "idle");
    assert.equal(clock.tasks.length, 1, "one shape at a time");
    // A shape wanted meanwhile jumps the idle queue, wherever it stood in it.
    wantShape("star");
    drain(clock);
    assert.deepEqual(prepared, ["rocket", "cat", "star", "mug"]);
    warmShapes(["cat", "mug"]);
    assert.equal(clock.tasks.length, 0, "ready ones are not asked for again");
  } finally {
    clock.restore();
  }
});

test("a prepared shape tells its watchers, and a failing one does not hold its glyph up", () => {
  resetWarming();
  const clock = fakeScheduler();
  try {
    let told = 0;
    const stop = watchShapes(() => { told += 1; });
    warmShapes(["chat", "mug"]);
    startWarming({ prepare: (shape) => { if (shape === "chat") throw new Error("bad"); } });
    clock.step();
    assert.equal(shapeReady("chat"), true);
    assert.equal(told, 1);
    stop();
    clock.step();
    assert.equal(told, 1);
  } finally {
    clock.restore();
  }
});

test("preparing a shape is what makes the renderer's first drawing of it cheap", async () => {
  const runtime = await loadBotRuntime();
  const { renderAvatarSvg } = await import("open-bot-avatar");
  const definition = runtime.definition("barbell");
  const t0 = performance.now();
  runtime.prepare("barbell");
  const cold = performance.now() - t0;
  const t1 = performance.now();
  renderAvatarSvg(definition, { reducedMotion: true });
  const warm = performance.now() - t1;
  assert.ok(warm < cold / 3, `cold ${cold.toFixed(1)} ms, warm ${warm.toFixed(1)} ms`);
});
