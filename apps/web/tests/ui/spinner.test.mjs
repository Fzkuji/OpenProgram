// Every working mark turns by components/ui/spinner.tsx: thirty steps a turn
// made by the compositor, all in the same position, and only while somebody
// can see the mark. Out of view, or in a hidden window, it is paused; with
// reduced motion it has no animation.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { afterEach, beforeEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader({});
const { turnWhileSeen } = await import("../../components/ui/spinner.tsx");

let seen, saved, reduced, visibility, events;
/** An element that counts the animations it has, as the browser would: a
 *  start time runs one, a pause holds it. */
const mark = () => {
  const running = [];
  return { running, animate(keyframes, options) {
    let start = null, state = "running";
    const turn = {
      keyframes, options,
      get startTime() { return start; }, set startTime(at) { start = at; state = "running"; },
      get playState() { return state; },
      pause: () => { start = null; state = "paused"; },
      cancel: () => { running.splice(running.indexOf(turn), 1); },
    };
    running.push(turn);
    return turn;
  } };
};
const turning = (element) => element.running.map((turn) => turn.playState === "running" && turn.startTime === 0);
const show = (element, isIntersecting) => seen.get(element)([{ isIntersecting }]);

beforeEach(() => {
  seen = new Map(); visibility = "visible";
  saved = Object.fromEntries(["IntersectionObserver", "window", "document"]
    .map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  // The module listens once, to the first window it meets.
  events ??= {}; reduced ??= { matches: false, addEventListener: (_, run) => { events.reduced = run; } };
  const set = (key, value) => Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  set("IntersectionObserver", class {
    constructor(callback) { this.callback = callback; }
    observe(element) { this.element = element; seen.set(element, this.callback); }
    disconnect() { seen.delete(this.element); }
  });
  set("window", { matchMedia: () => reduced });
  set("document", { get visibilityState() { return visibility; }, addEventListener: (name, run) => { events[name] = run; } });
});
afterEach(() => { for (const [key, value] of Object.entries(saved)) value ? Object.defineProperty(globalThis, key, value) : delete globalThis[key]; });

test("marks on screen turn in thirty steps, all in the same position", () => {
  const a = mark(), b = mark();
  const ends = [turnWhileSeen(a), turnWhileSeen(b)];
  show(a, true); show(a, true); show(b, true);
  assert.equal(a.running.length, 1);
  const [turn] = a.running;
  assert.deepEqual(turn.keyframes.map((frame) => Object.keys(frame)), [["transform"], ["transform"]], "the compositor turns it");
  assert.equal(turn.options.easing, "steps(30)");
  assert.equal(turn.startTime, 0);
  assert.deepEqual(b.running[0].options, turn.options);
  assert.equal(b.running[0].startTime, turn.startTime);
  ends.forEach((end) => end());
  assert.deepEqual([a.running, b.running], [[], []], "a glyph that stops turning stands upright");
});

// Its first style has the motion: one added or taken away later gives a laid
// out element a transform it did not have, and the page lays it out again.
test("a mark turns from the moment it is put in the page, before anything reports it seen", () => {
  const a = mark();
  const end = turnWhileSeen(a);
  assert.deepEqual(turning(a), [true]);
  end();
});

test("a mark out of view is paused, keeping its animation, and turns again in step", () => {
  const a = mark(), b = mark();
  const ends = [turnWhileSeen(a), turnWhileSeen(b)];
  show(a, true); show(b, true); show(a, false);
  assert.deepEqual([turning(a), turning(b)], [[false], [true]]);
  assert.equal(a.running[0].playState, "paused");
  show(a, true);
  assert.deepEqual(turning(a), [true]);
  ends.forEach((end) => end());
});

test("a hidden window pauses every mark, and reduced motion takes the motion away", () => {
  const a = mark(), b = mark();
  const ends = [turnWhileSeen(a), turnWhileSeen(b)];
  show(a, true); show(b, false);
  visibility = "hidden"; events.visibilitychange();
  assert.deepEqual([turning(a), turning(b)], [[false], [false]]);
  visibility = "visible"; events.visibilitychange();
  assert.deepEqual([turning(a), turning(b)], [[true], [false]]);
  reduced.matches = true; events.reduced();
  assert.deepEqual([a.running, b.running], [[], []], "every mark stands as its CSS has it, seen or not");
  reduced.matches = false; events.reduced();
  assert.deepEqual([turning(a), turning(b)], [[true], [false]]);
  ends.forEach((end) => end());
});

test("no second spinner: nothing else in the client turns without end", () => {
  const web = new URL("../../", import.meta.url);
  const found = [];
  for (const dir of ["app", "components", "lib"]) {
    for (const file of readdirSync(new URL(`${dir}/`, web), { recursive: true })) {
      if (!/\.(css|tsx?)$/.test(file)) continue;
      const name = `${dir}/${file}`, text = readFileSync(new URL(name, web), "utf8");
      if (/\banimate-spin(?!-)/.test(text)) found.push(`${name}: animate-spin`);
      if (!file.endsWith(".css")) continue;
      for (const [, keyframes] of text.matchAll(/@keyframes\s+([\w-]+)\s*\{[^@]*?rotate\(360deg\)/g)) {
        if (new RegExp(`animation:[^;]*\\b${keyframes}\\b[^;]*\\binfinite`).test(text)) found.push(`${name}: ${keyframes}`);
      }
    }
  }
  assert.deepEqual(found, []);
});
