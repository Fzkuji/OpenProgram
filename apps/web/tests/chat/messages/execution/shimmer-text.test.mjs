// Use the actual label and motion owner. A browser can expose a pseudo-element
// setter but silently keep the generated text's clipping box as the target.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import postcss from "postcss";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({});
installDom();
const { createElement: h } = await import("react");
const { ShimmerText } = await import("../../../../components/chat/messages/execution/shimmer-text.tsx");

const running = new Set();
let report, support, prepared;
const media = document.createDocumentFragment();
window.matchMedia = () => media;
globalThis.IntersectionObserver = class {
  constructor(callback) { report = (isIntersecting) => callback([{ isIntersecting }]); }
  observe() {}
  disconnect() { report = null; }
};
globalThis.KeyframeEffect = class {
  constructor(target, frames, timing) {
    this.target = target;
    this.frames = frames;
    this.timing = timing;
    if (support === "throws" && timing.pseudoElement) throw new TypeError("unsupported target");
    if (support !== "missing") {
      let pseudo = support === "supported" || support === "animation-throws" ? timing.pseudoElement : null;
      Object.defineProperty(this, "pseudoElement", {
        get: () => pseudo,
        set(value) {
          if (support === "throws") throw new TypeError("unsupported target");
          if (support === "supported") pseudo = value;
        },
      });
    }
    if (timing.pseudoElement) prepared++;
  }
};
globalThis.Animation = class {
  constructor(effect) {
    if (support === "animation-throws") throw new TypeError("unsupported animation constructor");
    return start(effect);
  }
};
HTMLElement.prototype.animate = function (frames, timing) {
  return start(new KeyframeEffect(this, frames, timing));
};
function start(effect) {
  const { target, frames, timing } = effect;
  const animation = {
    target, effect, frames, timing, startTime: null, preparedAtStart: prepared,
    get playState() { return this.startTime === null ? "paused" : "running"; },
    pause() { this.startTime = null; },
    cancel() { running.delete(this); },
  };
  running.add(animation);
  return animation;
}

const label = (text) => h(ShimmerText, { className: "tl-label", text });
const reduce = (matches) => { media.matches = matches; media.dispatchEvent(new Event("change")); };
const visible = (state) => {
  Object.defineProperty(document, "visibilityState", { configurable: true, value: state });
  document.dispatchEvent(new Event("visibilitychange"));
};

test("at rest the bright text is hidden on both animation targets", () => {
  const file = new URL("../../../../app/styles/chat/execution/execution-strip.css", import.meta.url);
  const sheet = postcss.parse(readFileSync(file, "utf8"));
  const opacity = new Map();
  sheet.walkDecls("opacity", (decl) => opacity.set(decl.parent.selector, decl.value));
  const box = ".tl-shimmer-light > i";
  assert.equal(opacity.get(box), "0");
  assert.equal(opacity.get(box + "::before"), undefined);
  assert.equal(opacity.get(box + "[data-motion-before]"), "1");
  assert.equal(opacity.get(box + "[data-motion-before]::before"), "0");
});

const nextFrame = () => new Promise((resolve) => setTimeout(resolve, 10));

for (const mode of ["supported", "missing", "ignored", "throws", "animation-throws"]) {
  test(`running label prepares all targets before starting one fade per slice (pseudo-element option: ${mode})`, async () => {
    support = mode;
    prepared = 0;
    const view = await render(label("Thinking…"));
    try {
      const lit = view.container.querySelector(".tl-shimmer-light");
      assert.equal(lit.getAttribute("aria-hidden"), "true");
      assert.equal(view.container.textContent, "Thinking…");
      await nextFrame();
      const check = () => {
        assert.equal(running.size, 24);
        assert.deepEqual([...running].map((a) => a.target), [...lit.children]);
        for (const a of running) {
          if (mode === "supported") assert.equal(a.preparedAtStart, 24);
          assert.equal(a.effect.pseudoElement ?? null, mode === "supported" ? "::before" : null);
          assert.equal(a.target.hasAttribute("data-motion-before"), mode === "supported");
          assert.equal(a.startTime, 0);
          assert.equal(a.timing.duration, 900);
          assert.equal(a.timing.easing, "steps(27)");
          assert.equal(a.timing.iterations, Infinity);
          assert.equal(a.frames.length, 28);
        }
      };
      check();
      const initial = [...running];
      await view.rerender(label("思考中…"));
      assert.equal(view.container.textContent, "思考中…");
      assert.ok([...lit.children].every((e) => e.dataset.text === "思考中…"));
      report(false);
      assert.ok(initial.every((a) => a.playState === "paused"));
      visible("hidden");
      report(true);
      assert.ok(initial.every((a) => a.playState === "paused"));
      visible("visible");
      assert.deepEqual([...running], initial);
      check();
      reduce(true);
      assert.equal(running.size, 0);
      prepared = 0;
      reduce(false);
      await nextFrame();
      check();
    } finally {
      await view.unmount();
      visible("visible");
      reduce(false);
    }
    assert.equal(report, null);
    assert.equal(running.size, 0);
  });
}

test("ShimmerText defers KeyframeEffect creation to requestAnimationFrame and cancels cleanly on early unmount", async () => {
  support = "supported";
  prepared = 0;
  const origRaf = globalThis.requestAnimationFrame;
  const origCancel = globalThis.cancelAnimationFrame;
  const frames = new Map();
  let nextId = 1;
  globalThis.requestAnimationFrame = window.requestAnimationFrame = (cb) => {
    const id = nextId++;
    frames.set(id, cb);
    return id;
  };
  globalThis.cancelAnimationFrame = window.cancelAnimationFrame = (id) => {
    frames.delete(id);
  };
  try {
    // 1. Mount: zero synchronous KeyframeEffect instantiation before the frame callback fires.
    const view = await render(label("Switching…"));
    assert.equal(prepared, 0, "no synchronous KeyframeEffect on mount");
    assert.equal(running.size, 0);
    assert.equal(frames.size, 1, "one batched animation frame scheduled");

    // 2. Early unmount cancels the frame with zero KeyframeEffect allocations.
    await view.unmount();
    assert.equal(frames.size, 0, "pending frame cancelled on unmount");
    assert.equal(prepared, 0);
    assert.equal(running.size, 0);

    // 3. Running the frame callback prepares all 24 pseudo-element effects before any start().
    const live = await render(label("Running…"));
    assert.equal(prepared, 0);
    for (const cb of [...frames.values()]) cb(performance.now());
    frames.clear();
    assert.equal(prepared, 24);
    assert.equal(running.size, 24);
    for (const a of running) assert.equal(a.preparedAtStart, 24);
    await live.unmount();
  } finally {
    globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
  }
});
