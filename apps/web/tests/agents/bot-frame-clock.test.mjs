// The frame loop of live characters (components/avatar/bot/frame-clock.ts):
// it draws a small character thirty times a second and asks for no other
// frame, so an idle chat with the composer in view lets the page rest.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync, readdirSync, realpathSync } from "node:fs";
import { createRequire, registerHooks } from "node:module";
import { dirname, join, matchesGlob, relative, resolve } from "node:path";
import { after, beforeEach, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseHTML } from "linkedom";


const clockFile = new URL("../../components/avatar/bot/frame-clock.ts", import.meta.url);
const packageDom = new URL("../../../../node_modules/open-bot-avatar/dist/dom/", import.meta.url);
// As Node names the module: a worktree's node_modules can be a link to another checkout's.
const packageClock = pathToFileURL(realpathSync(new URL("clock.js", packageDom))).href;

/** A display of `hz`: timers and animation frames run in order of their time, nothing else passes. */
const real = { setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout, performance: globalThis.performance };
const display = {
  now: 0, hz: 120, frames: 0, waiting: new Map(), last: 0,
  /** At rest Chromium answers a request at once, with the time of the refresh before it. */
  atRest: false,
  reset(hz) { Object.assign(this, { hz, frames: 0, atRest: false }); this.waiting.clear(); },
  add(kind, at, run) { this.waiting.set(++this.last, { kind, at, run }); return this.last; },
  run(ms) {
    const end = this.now + ms;
    for (;;) {
      const next = [...this.waiting].filter(([, item]) => item.at <= end).sort(([a, x], [b, y]) => x.at - y.at || a - b)[0];
      if (!next) break;
      const [id, { kind, at, run, stamp }] = next;
      this.waiting.delete(id);
      this.now = Math.max(this.now, at);
      if (kind === "frame") { this.frames += 1; this.shown = stamp ?? this.now; run(this.shown); } else run();
    }
    this.now = end;
  },
};
globalThis.setTimeout = (run, ms = 0) => display.add("timer", display.now + ms, run);
globalThis.clearTimeout = (id) => { display.waiting.delete(id); };
Object.defineProperty(globalThis, "performance", { configurable: true, value: { now: () => display.now } });
globalThis.requestAnimationFrame = (run) => {
  const every = 1000 / display.hz;
  const before = Math.floor(display.now / every + 1e-6) * every;
  if (display.atRest && !(display.shown >= before - 1e-6)) {
    const id = display.add("frame", display.now, run);
    display.waiting.get(id).stamp = before;
    return id;
  }
  return display.add("frame", (Math.floor(display.now / every + 1e-6) + 1) * every, run);
};
globalThis.cancelAnimationFrame = (id) => { display.waiting.delete(id); };
after(() => {
  Object.assign(globalThis, { setTimeout: real.setTimeout, clearTimeout: real.clearTimeout });
  Object.defineProperty(globalThis, "performance", { configurable: true, value: real.performance });
});

// The renderer as the app's build has it: its loop is ours.
registerHooks({
  resolve(specifier, context, nextResolve) {
    const found = nextResolve(specifier, context);
    return found.url === packageClock ? nextResolve(clockFile.href, context) : found;
  },
});
const { window, document } = parseHTML("<html><body></body></html>");
Object.assign(globalThis, { window, document, getComputedStyle: () => ({ position: "static" }) });
const { requestFrame, setPointer, subscribeFrames } = await import(clockFile.href);
const { mountAvatar, subscribeFrames: mounted } = await import("open-bot-avatar/dom");
const { getExample } = await import("open-bot-avatar");

/** What the renderer answers for a small character: again in a thirtieth, less a little slack. */
const small = 1 / 30 - 0.004;

beforeEach(() => display.reset(120));

test("the renderer runs this loop", () => {
  assert.equal(mounted, subscribeFrames);
});

for (const hz of [60, 120]) {
  test(`a waiting character costs one frame a drawing on a ${hz} Hz display`, () => {
    display.reset(hz);
    let drawings = 0;
    const stop = subscribeFrames({ draw: () => { drawings += 1; return small; } });
    display.run(10_000);
    stop();
    assert.ok(drawings >= 295 && drawings <= 301, `${drawings} drawings in 10 s`);
    assert.equal(display.frames, drawings);
    assert.equal(display.waiting.size, 0, "nothing is left behind");
  });
}

for (const hz of [60, 120]) {
  test(`on a page at rest, whose frames carry the refresh before, it still costs one, at ${hz} Hz`, () => {
    display.reset(hz);
    display.atRest = true;
    const times = [];
    const stop = subscribeFrames({ draw: (time) => { times.push(time); return small; } });
    display.run(10_000);
    stop();
    assert.ok(times.length >= 295 && times.length <= 301, `${times.length} drawings in 10 s`);
    assert.equal(display.frames, times.length);
    assert.ok(times.every((time, index) => !index || time > times[index - 1]), "its time only goes forward");
  });
}

test("a first frame from before the loop was loaded starts the character", () => {
  const request = globalThis.requestAnimationFrame;
  globalThis.requestAnimationFrame = (run) => {
    globalThis.requestAnimationFrame = request;
    return display.add("frame", display.now, () => run(-5));
  };
  let drawings = 0;
  const stop = subscribeFrames({ draw: () => { drawings += 1; return small; } });
  display.run(1000);
  stop();
  assert.ok(drawings >= 29, `${drawings} drawings in 1 s`);
});

test("a mounted live character, at 120 Hz, asks for thirty frames a second", () => {
  const host = document.createElement("span");
  Object.defineProperty(host, "clientWidth", { value: 20 });
  document.body.append(host);
  const avatar = mountAvatar(host, { definition: getExample("mug"), label: "", reducedMotion: false });
  display.run(10_000);
  assert.ok(display.frames >= 295 && display.frames <= 305, `${display.frames} frames in 10 s`);
  assert.match(host.innerHTML, /data-avatar-scene/);
  avatar.destroy();
  assert.equal(display.waiting.size, 0);
});

test("characters that wait for different times are each drawn on time", () => {
  const drawn = { quick: 0, slow: 0 };
  const stops = [
    subscribeFrames({ draw: () => { drawn.quick += 1; return small; } }),
    subscribeFrames({ draw: () => { drawn.slow += 1; return 0.5; } }),
  ];
  display.run(10_000);
  for (const stop of stops) stop();
  assert.ok(drawn.quick >= 295 && drawn.slow >= 19 && drawn.slow <= 21, JSON.stringify(drawn));
});

test("a character that asks for every frame gets every frame", () => {
  const stops = [subscribeFrames({ draw: () => true }), subscribeFrames({ draw: () => small })];
  display.run(1000);
  for (const stop of stops) stop();
  assert.ok(display.frames >= 119, `${display.frames}`);
});

test("a change, the pointer and a new character are drawn in the next frame, not when the timer ends", () => {
  const next = 1000 / 120 + 0.001;
  let drawn = 0;
  const stops = [subscribeFrames({ draw: () => 1 }), subscribeFrames({ draw: () => { drawn += 1; return false; } })];
  display.run(next);
  assert.equal(drawn, 1);
  display.run(100);
  assert.equal(drawn, 1);
  requestFrame();
  display.run(next);
  assert.equal(drawn, 2);
  setPointer(null);
  display.run(next);
  assert.equal(drawn, 3);
  let first = 0;
  stops.push(subscribeFrames({ draw: () => { first += 1; return false; } }));
  display.run(next);
  assert.equal(first, 1);
  for (const stop of stops) stop();
  assert.equal(display.waiting.size, 0);
});

test("a hidden page pauses the loop and visibility resumes it", () => {
  let state = "visible";
  const prevDesc = Object.getOwnPropertyDescriptor(document, "visibilityState");
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  try {
    let drawings = 0;
    const stop = subscribeFrames({ draw: () => { drawings += 1; return small; } });
    display.run(200);
    const beforeHide = drawings;
    assert.ok(beforeHide >= 4, `expected drawings while visible, got ${beforeHide}`);

    state = "hidden";
    document.dispatchEvent(new window.Event("visibilitychange"));
    display.run(500);
    assert.equal(drawings, beforeHide, "hidden page must not schedule or draw frames");
    assert.equal(display.waiting.size, 0, "no pending timer or rAF while hidden");

    state = "visible";
    document.dispatchEvent(new window.Event("visibilitychange"));
    display.run(200);
    assert.ok(drawings > beforeHide, "visible page resumes drawing");
    stop();
  } finally {
    if (prevDesc) Object.defineProperty(document, "visibilityState", prevDesc);
    else delete document.visibilityState;
  }
});

test("the loop ends once every character is still", () => {
  const stop = subscribeFrames({ draw: () => false });
  display.run(1000);
  assert.deepEqual([display.frames, display.waiting.size], [1, 0]);
  stop();
});

test("the package's own loop is the one this was written from", () => {
  const source = readFileSync(new URL("clock.js", packageDom), "utf8").replace(/\r\n/g, "\n");
  assert.equal(createHash("sha256").update(source).digest("hex").slice(0, 16), "818ad29b8f72762f",
    "open-bot-avatar has another loop now: read it, bring frame-clock.ts in line with it or drop ours, then change this value");
  assert.match(readFileSync(new URL("mount.js", packageDom), "utf8"), /const FRAME_SLACK = 0\.004;/, "SLACK in frame-clock.ts is this value");
  const own = readFileSync(clockFile, "utf8");
  for (const name of readdirSync(packageDom).filter((file) => file.endsWith(".js") && file !== "clock.js")) {
    for (const [, names] of readFileSync(new URL(name, packageDom), "utf8").matchAll(/(?:import|export) \{([^}]*)\} from '\.\/clock\.js'/g)) {
      for (const used of names.split(",").map((one) => one.trim())) assert.match(own, new RegExp(`export function ${used}\\b`), `${name} uses ${used}`);
    }
  }
});

test("the build's loader puts it in the renderer's place, by a path that names no folder of this computer", () => {
  const require = createRequire(import.meta.url);
  const loader = require("../../scripts/runtime/bot-frame-clock.cjs");
  const file = join(fileURLToPath(packageDom), "clock.js");
  // The bundler matches the path from the repository, whatever folder holds that.
  const repository = fileURLToPath(new URL("../../../../", import.meta.url));
  assert.ok(matchesGlob(relative(repository, file).replaceAll("\\", "/"), loader.PACKAGE_CLOCK));
  const [, path] = /^export \* from "(\.[^"]+)";\n$/.exec(loader.call({ resourcePath: file }));
  assert.equal(resolve(dirname(file), path), fileURLToPath(clockFile));
});
