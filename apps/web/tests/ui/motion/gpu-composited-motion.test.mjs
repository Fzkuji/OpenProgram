// Comprehensive unit & regression tests for 120Hz GPU-composited motion upgrades:
// 1. Moves FLIP engine: GPU clip-path resize/carry, viewport culling of off-screen
//    subtrees, zero unconditional contentVisibility scans, theme-cached MarkStyle,
//    deduplicated same-frame MovesOn triggers, skip-pruned leaving checks, and
//    isolated morphMarkToSquare / morphSquareToMark without redundant color worklets.
// 2. MotionDrawer & MorphLabel: zero read-after-write forced reflows, timing-progress
//    opacity reading without getComputedStyle, GPU translate3d, and contain: layout paint
//    (no will-change: height) in design/motion.css.
// 3. ActivePill & HoverTrack: zero-Framer-Motion GPU WAAPI spring flight (520/38/0.75),
//    mid-flight retargeting, reduced motion, zero offsetWidth reflow, and sweep rect caching.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";
import { parseHTML } from "linkedom";

import { installLoader } from "../../_support/load.mjs";
import { installDom, render, resizeObservers } from "../../_support/dom.mjs";

installLoader({});
const baseWindow = installDom();

const { act, createElement: h, useRef } = await import("react");
const { Moves, MOVE } = await import("../../../lib/motion/moves.ts");
const {
  DISCLOSURE_CLOSE_FADE_MS,
  DISCLOSURE_CLOSE_MS,
  DISCLOSURE_EASING,
  DISCLOSURE_OPEN_MS,
  MorphLabel,
  MotionDrawer,
} = await import("../../../components/ui/disclosure-motion.tsx");
const { ActivePill, ActivePillLayout, HoverTrack } = await import("../../../components/ui/active-pill.tsx");

const VIEW = [0, 0, 300, 600];
const box = (key, rect, inner = "", more = "") => `<div data-flip="${key}" data-rect="${rect}" ${more}>${inner}</div>`;

function createMovesHarness(listHtml, { skip = () => "", styleFn } = {}) {
  const { window } = parseHTML(
    `<html><body><div id="sidebar" data-rect="${VIEW}"><div class="rail-scroll" data-rect="${VIEW}"><div id="convList" data-wide-list="false" data-rect="${VIEW}">${listHtml}</div></div></div></body></html>`,
  );
  const calls = [];
  const rectReads = [];
  const styleReads = [];
  const clock = { progress: 1 };

  window.HTMLElement.prototype.getBoundingClientRect = function () {
    rectReads.push(this.getAttribute("data-flip") ?? this.id ?? this.className ?? this.tagName);
    const [left, top, width, height] = (this.dataset.rect ?? "0,0,0,0").split(",").map(Number);
    return { left, top, width, height, right: left + width, bottom: top + height };
  };
  window.HTMLElement.prototype.animate = function (frames, options) {
    let finish;
    const animation = {
      finished: new Promise((done) => { finish = done; }),
      cancel() {},
      effect: { getComputedTiming: () => clock },
    };
    calls.push({ el: this, key: this.dataset.flip ?? null, frames, options, finish });
    return animation;
  };
  for (const border of ["clientLeft", "clientTop"]) {
    Object.defineProperty(window.HTMLElement.prototype, border, { configurable: true, value: 0 });
  }
  Object.defineProperty(window.HTMLElement.prototype, "clientHeight", {
    configurable: true,
    get() { return this.getBoundingClientRect().height; },
  });

  const saved = {
    window: globalThis.window,
    document: globalThis.document,
    DOMRect: globalThis.DOMRect,
    ResizeObserver: globalThis.ResizeObserver,
    getComputedStyle: globalThis.getComputedStyle,
  };
  globalThis.DOMRect = class {
    constructor(left, top, width, height) {
      Object.assign(this, { left, top, width, height, right: left + width, bottom: top + height });
    }
  };
  globalThis.ResizeObserver = class {
    constructor(told) { this.told = told; }
    observe() { queueMicrotask(() => { this.told?.(); this.told = null; }); }
    disconnect() { this.told = null; }
  };
  window.matchMedia = () => ({ matches: false });
  globalThis.window = window;
  globalThis.document = window.document;
  globalThis.getComputedStyle = (el) => {
    styleReads.push(el);
    return styleFn ? styleFn(el) : {
      contentVisibility: "visible",
      position: "static",
      borderRadius: "8px",
      borderTopWidth: "0px",
      borderRightWidth: "0px",
      borderBottomWidth: "0px",
      borderLeftWidth: "0px",
      opacity: "1",
      width: "11px",
      height: "11px",
      backgroundColor: "rgb(100, 110, 120)",
    };
  };

  const moves = new Moves({
    root: () => document.getElementById("sidebar"),
    view: ".rail-scroll",
    list: "#convList",
    skip,
    context: "data-wide-list",
  });
  const convList = document.getElementById("convList");

  return {
    window,
    convList,
    calls,
    rectReads,
    styleReads,
    clock,
    moves,
    find: (key) => convList.querySelector(`[data-flip="${key}"]`),
    async change(apply) {
      moves.capture();
      apply(convList);
      moves.play();
      await Promise.resolve();
    },
    async end() {
      for (const call of calls) call.finish();
      await new Promise((done) => setTimeout(done));
    },
    restore() {
      globalThis.window = saved.window;
      globalThis.document = saved.document;
      globalThis.DOMRect = saved.DOMRect;
      globalThis.ResizeObserver = saved.ResizeObserver;
      globalThis.getComputedStyle = saved.getComputedStyle;
    },
  };
}

afterEach(() => {
  baseWindow.document.body.innerHTML = "";
});

// ── 1. Moves FLIP engine GPU & O(visible) regressions ────────────────────────

test("Moves viewport-culls hundreds of off-screen squares/rows and skips unconditional contentVisibility reads", async () => {
  const offscreenSquares = Array.from({ length: 120 }, (_, i) =>
    box(`chat:off-${i}`, `10,${940 + i * 14},11,11`, "", `data-square="off-${i}"`)).join("");
  const html = box("project:vis", "0,0,300,100", box("chat:v1", "0,30,300,30") + box("chat:v2", "0,61,300,30"))
    + box("project:off", "0,900,300,1800", box("in:off", "0,930,300,1750", offscreenSquares));
  const h = createMovesHarness(html);
  try {
    await h.change(() => {
      h.find("chat:v1").dataset.rect = "0,61,300,30";
      h.find("chat:v2").dataset.rect = "0,30,300,30";
    });
    const offReads = h.rectReads.filter((k) => String(k).startsWith("chat:off-"));
    assert.equal(offReads.length, 0, "off-screen squares must never trigger getBoundingClientRect");
    assert.equal(h.styleReads.length, 0, "visible-only transition performs zero getComputedStyle reads (no contentVisibility loop)");
    assert.equal(h.calls.some((c) => String(c.key).startsWith("chat:off-")), false, "off-screen squares spawn zero animations");
    assert.equal(h.calls.filter((c) => c.key === "chat:v1" || c.key === "chat:v2").length, 2, "visible rows animate normally");
  } finally {
    h.restore();
  }
});

test("Moves uses GPU clip-path for borderless data-flip-size and data-flip-carry='row', and preserves 1px borders on frames", async () => {
  const html = box("chosen", "10,10,44,24", "", 'data-flip-size="" data-kind="pill"')
    + box("frame:lane", "0,40,200,120", "", 'data-flip-size="" data-kind="frame"')
    + box("link:a", "40,0,30,30", "", 'data-kind="link"');
  const h = createMovesHarness(html, {
    styleFn: (el) => {
      const kind = el?.dataset?.kind;
      return {
        contentVisibility: "visible",
        position: kind === "pill" || kind === "frame" ? "absolute" : "static",
        borderRadius: kind === "pill" ? "6px" : "8px",
        borderTopWidth: kind === "frame" ? "1px" : "0px",
        borderRightWidth: kind === "frame" ? "1px" : "0px",
        borderBottomWidth: kind === "frame" ? "1px" : "0px",
        borderLeftWidth: kind === "frame" ? "1px" : "0px",
      };
    },
  });
  try {
    await h.change((list) => {
      // Pill shrinks 44->88 (grows) then we'll also test shrinking!
      list.innerHTML = box("chosen", "60,10,88,24", "", 'data-flip-size="" data-kind="pill"')
        + box("frame:lane", "0,40,300,160", "", 'data-flip-size="" data-kind="frame"')
        + box("link:a", "0,100,260,30", "", 'data-flip-carry="row" data-kind="link"');
    });

    const pillClip = h.calls.find((c) => c.key === "chosen" && c.frames[0].clipPath);
    assert.ok(pillClip, "borderless absolute data-flip-size animates via GPU clip-path");
    assert.deepEqual(pillClip.frames, [
      { clipPath: "inset(0px 44px 0px 0px round 6px)" },
      { clipPath: "inset(0px 0px 0px 0px round 6px)" },
    ]);
    assert.equal(h.calls.some((c) => c.key === "chosen" && "width" in c.frames[0]), false, "pill never animates layout width");

    const frameSize = h.calls.find((c) => c.key === "frame:lane" && "width" in c.frames[0]);
    assert.ok(frameSize, "bordered 1px .frame keeps border-preserving sizing without clipping borders");
    assert.equal(h.find("frame:lane").style.contain, "layout style", "bordered frame isolates layout/style during resize");

    const copy = document.querySelector("#sidebar > [data-flip-ghosts] > [data-flip-carried]");
    const carryClip = h.calls.find((c) => c.el === copy && c.frames[0].clipPath);
    assert.ok(carryClip, "carried row reveals via GPU clip-path with rounded corners");
    assert.deepEqual(carryClip.frames, [
      { clipPath: "inset(0px 230px 0px 0px round 8px)" },
      { clipPath: "inset(0px 0px 0px 0px round 8px)" },
    ]);

    await h.end();
    assert.equal(h.find("frame:lane").style.contain, "", "contain cleans up after finish");

    // Verify shrinking borderless pill also uses GPU clip-path (expanding box once on Frame 0).
    h.calls.length = 0;
    await h.change(() => {
      h.find("chosen").dataset.rect = "10,10,44,24";
    });
    const shrinkClip = h.calls.find((c) => c.key === "chosen" && c.frames[0].clipPath);
    assert.deepEqual(shrinkClip.frames, [
      { clipPath: "inset(0px 0px 0px 0px round 6px)" },
      { clipPath: "inset(0px 44px 0px 0px round 6px)" },
    ]);
    assert.equal(h.find("chosen").style.width, "88px", "shrinking pill locks max width once for clip-path flight");
    await h.end();
    assert.equal(h.find("chosen").style.width, "", "inline width restores cleanly on finish");
  } finally {
    h.restore();
  }
});

test("Moves caches MarkStyle per theme, invalidates on theme switch, and omits redundant same-color morph worklets", async () => {
  let themeColor = "rgb(56, 189, 248)";
  const html = box("chat:a", "0,0,300,30", '<span data-flip-point="" data-marker="unread"><i data-flip-glyph="dot"></i></span>', 'data-flip-mark="16"')
    + box("chat:b", "0,31,300,30", '<span data-flip-point="" data-marker="unread"><i data-flip-glyph="dot"></i></span>', 'data-flip-mark="16"');
  const h = createMovesHarness(html, {
    styleFn: () => ({
      contentVisibility: "visible",
      position: "static",
      width: "8px",
      height: "8px",
      borderRadius: "3px",
      color: themeColor,
      backgroundColor: themeColor,
    }),
  });
  try {
    // First transition populates theme cache (1 read for row:unread, 1 read for sq:unread:0).
    await h.change((list) => {
      list.innerHTML = box("chat:a", "20,20,11,11", "", 'data-square="a" data-state="unread"')
        + box("chat:b", "34,20,11,11", "", 'data-square="b" data-state="unread"');
    });
    const firstStyleReads = h.styleReads.length;
    assert.ok(firstStyleReads <= 2, `expected <=2 cached style reads, got ${firstStyleReads}`);
    // Same color between row dot and square -> no redundant backgroundColor keyframe.
    const morphA = h.calls.find((c) => c.key === "chat:a" && c.frames[0].translate);
    assert.equal("backgroundColor" in morphA.frames[0], false, "identical start/end colors omit redundant backgroundColor animation");
    assert.equal(h.find("chat:a").style.willChange, "transform", "morphing square promotes own layer");
    await h.end();
    assert.equal(h.find("chat:a").style.willChange, "", "morph layer promotion clears on finish");

    // Second transition in the SAME theme performs ZERO getComputedStyle reads!
    h.styleReads.length = 0;
    await h.change(() => {
      h.find("chat:a").dataset.rect = "50,20,11,11";
    });
    assert.equal(h.styleReads.length, 0, "cached MarkStyle triggers zero repeat getComputedStyle calls in same theme");

    // Switching theme invalidates cache and picks up the new color.
    themeColor = "rgb(14, 165, 233)";
    document.documentElement.setAttribute("data-theme", "light");
    await h.change(() => {
      h.find("chat:a").dataset.rect = "80,20,11,11";
    });
    assert.ok(h.styleReads.length > 0, "theme attribute change invalidates MarkStyle cache");
  } finally {
    h.restore();
  }
});

test("Moves skips getBoundingClientRect on connected skipped elements during collapse and deduplicates same-frame MovesOn triggers", async () => {
  let collapsed = false;
  const rows = Array.from({ length: 20 }, (_, i) => box(`chat:${i}`, `0,${i * 31},300,30`)).join("");
  const html = `<div class="rail-open-only">${rows}</div>` + box("link:a", "0,0,30,30");
  const h = createMovesHarness(html, {
    skip: () => (collapsed ? ".rail-open-only" : ""),
  });
  try {
    h.moves.capture();
    // Overlapping second capture in same commit must be deduplicated cleanly.
    h.moves.capture('[data-flip="link:a"]');
    collapsed = true;
    h.find("link:a").dataset.rect = "0,60,30,30";
    h.rectReads.length = 0;
    const customPace = { duration: 200, easing: "ease-out" };
    h.moves.play(customPace);
    // Second play in same frame with default MOVE must not clobber customPace or re-run.
    h.moves.play(MOVE);
    await Promise.resolve();

    const skippedRectReads = h.rectReads.filter((k) => String(k).startsWith("chat:"));
    assert.equal(skippedRectReads.length, 0, "connected .rail-open-only rows must not call getBoundingClientRect in leaving loop");
    const linkCalls = h.calls.filter((c) => c.key === "link:a");
    assert.equal(linkCalls.length, 1, "deduplicated same-frame play spawns exactly one animation");
    assert.equal(linkCalls[0].options.duration, 200, "custom pace is preserved across deduplicated same-frame plays");
  } finally {
    h.restore();
  }
});

// ── 2. MotionDrawer & MorphLabel zero-reflow & CSS containment regressions ───

test("design/motion.css replaces will-change: height with contain: layout paint while keeping disclosure tokens intact", () => {
  const css = readFileSync(new URL("../../../app/styles/design/motion.css", import.meta.url), "utf8");
  assert.doesNotMatch(css, /will-change:\s*height/, "non-composited will-change: height must be removed");
  assert.match(css, /\.op-motion-drawer\[data-animating="true"\]\s*\{[^}]*contain:\s*layout paint;/s);
  assert.match(css, /\.op-motion-drawer\[data-animating="true"\]\s*>\s*\.op-motion-drawer-inner\s*\{[^}]*will-change:\s*opacity,\s*transform;/s);
  assert.match(css, /\.op-morph-label\[data-animating="true"\]\s*\{[^}]*contain:\s*layout style;/s);
  assert.match(css, /--motion-disclosure-open:\s*360ms;/);
  assert.match(css, /--motion-disclosure-close:\s*340ms;/);
  assert.match(css, /--ease-disclosure:\s*cubic-bezier\(0\.22,\s*1,\s*0\.36,\s*1\);/);
});

test("MotionDrawer and MorphLabel batch all layout reads before cancelling animations and read live opacity via timing progress", async () => {
  const ops = [];
  const calls = [];
  let computedStyleCalls = 0;
  const proto = baseWindow.HTMLElement.prototype;
  const origAnimate = proto.animate;
  const origRect = proto.getBoundingClientRect;
  const origGcs = baseWindow.getComputedStyle;

  proto.animate = function animate(keyframes, options) {
    ops.push("write:animate");
    const listeners = { finish: [], cancel: [] };
    let cancelled = false;
    const anim = {
      el: this,
      keyframes,
      options,
      effect: { getComputedTiming: () => ({ progress: 0.5 }) },
      addEventListener(type, fn) { if (listeners[type]) listeners[type].push(fn); },
      cancel() {
        if (cancelled) return;
        cancelled = true;
        ops.push("write:cancel");
        for (const fn of listeners.cancel) fn();
      },
      finishNow() {
        if (cancelled) return;
        for (const fn of listeners.finish) fn();
      },
    };
    calls.push(anim);
    return anim;
  };
  proto.getBoundingClientRect = function getBoundingClientRect() {
    ops.push("read:rect");
    if (this.classList?.contains("op-motion-drawer-inner")) return { width: 320, height: 120, top: 0, left: 0, right: 320, bottom: 120 };
    if (this.classList?.contains("op-motion-drawer")) return { width: 320, height: 60, top: 0, left: 0, right: 320, bottom: 60 };
    if (this.classList?.contains("op-morph-label-inner")) {
      const w = (this.textContent || "").length * 8;
      return { width: w, height: 18, top: 0, left: 0, right: w, bottom: 18 };
    }
    if (this.classList?.contains("op-morph-label")) return { width: 64, height: 18, top: 0, left: 0, right: 64, bottom: 18 };
    return origRect.call(this);
  };
  baseWindow.getComputedStyle = (...args) => {
    computedStyleCalls += 1;
    return origGcs ? origGcs(...args) : { opacity: "1" };
  };

  try {
    const view = await render(h(MotionDrawer, { open: false }, h("div", null, "Body")));
    await view.rerender(h(MotionDrawer, { open: true }, h("div", null, "Body")));
    assert.match(calls[1].keyframes[0].transform, /^translate3d\(/, "inner track uses GPU translate3d");
    assert.equal(calls[0].options.duration, DISCLOSURE_OPEN_MS);
    assert.equal(calls[0].options.easing, DISCLOSURE_EASING);

    // Mid-flight close -> reopen: all reads MUST precede cancel/animate writes, zero getComputedStyle!
    ops.length = 0;
    computedStyleCalls = 0;
    await view.rerender(h(MotionDrawer, { open: false }, h("div", null, "Body")));
    assert.equal(calls[2].options.duration, DISCLOSURE_CLOSE_MS);
    assert.equal(calls[3].options.duration, DISCLOSURE_CLOSE_FADE_MS);
    assert.equal(calls[3].keyframes[0].opacity, 0.5, "live opacity interpolated from WAAPI timing progress");
    assert.equal(computedStyleCalls, 0, "mid-flight reversal avoids forced getComputedStyle");
    assert.ok(ops.indexOf("write:cancel") > ops.lastIndexOf("read:rect"), `reads precede writes on close: ${ops.join(",")}`);

    ops.length = 0;
    await view.rerender(h(MotionDrawer, { open: true }, h("div", null, "Body")));
    assert.ok(ops.indexOf("write:cancel") > ops.lastIndexOf("read:rect"), `reads precede writes on mid-flight reopen: ${ops.join(",")}`);
    assert.equal(computedStyleCalls, 0, "mid-flight reopen avoids forced getComputedStyle");
    await view.unmount();

    // MorphLabel performs ZERO getBoundingClientRect reads on initial mount or same-text rerenders,
    // and still batches both width reads before cancelling active animations when text changes.
    calls.length = 0;
    ops.length = 0;
    const labelView = await render(h(MorphLabel, { text: "Details" }));
    assert.equal(ops.filter((op) => op === "read:rect").length, 0, "MorphLabel performs 0 getBoundingClientRect reads on initial mount");
    await labelView.rerender(h(MorphLabel, { text: "Details", className: "extra" }));
    assert.equal(ops.filter((op) => op === "read:rect").length, 0, "MorphLabel performs 0 getBoundingClientRect reads when text is unchanged");
    await labelView.rerender(h(MorphLabel, { text: "Hide details" }));
    assert.deepEqual(calls[0].keyframes, [{ width: "56px" }, { width: "96px" }], "first text change still glides from exact prior width");
    const outer = labelView.container.querySelector('[data-slot="morph-label"]');
    assert.equal(outer.dataset.animating, "true", "MorphLabel sets data-animating while gliding");

    ops.length = 0;
    await labelView.rerender(h(MorphLabel, { text: "Show" }));
    assert.ok(ops.indexOf("write:cancel") > ops.lastIndexOf("read:rect"), `MorphLabel reads precede cancel: ${ops.join(",")}`);
    await act(async () => { calls[2].finishNow(); calls[3].finishNow(); });
    assert.equal(outer.dataset.animating, undefined, "MorphLabel clears data-animating after finish");
    await labelView.unmount();
  } finally {
    proto.animate = origAnimate;
    proto.getBoundingClientRect = origRect;
    baseWindow.getComputedStyle = origGcs;
  }
});

// ── 3. ActivePill & HoverTrack zero-Framer-Motion GPU regressions ────────────

test("ActivePill glides with GPU WAAPI spring (520/38/0.75), supports mid-flight retargeting, and honors static & reduced motion", async () => {
  const animCalls = [];
  const rects = new Map();
  const proto = baseWindow.HTMLElement.prototype;
  const origAnimate = proto.animate;
  const origRect = proto.getBoundingClientRect;
  const origMatchMedia = baseWindow.matchMedia;
  let reduced = false;

  baseWindow.matchMedia = () => ({ matches: reduced, addEventListener() {}, removeEventListener() {} });
  proto.animate = function animate(keyframes, options) {
    const listeners = { finish: [], cancel: [] };
    let cancelled = false;
    const anim = {
      el: this,
      keyframes,
      options,
      get cancelled() { return cancelled; },
      addEventListener(type, fn) { if (listeners[type]) listeners[type].push(fn); },
      cancel() { if (!cancelled) { cancelled = true; for (const fn of listeners.cancel) fn(); } },
      finishNow() { if (!cancelled) { for (const fn of listeners.finish) fn(); } },
    };
    animCalls.push(anim);
    return anim;
  };
  proto.getBoundingClientRect = function getBoundingClientRect() {
    const row = this.closest?.("[data-row]");
    const id = row?.getAttribute("data-row");
    if (id && rects.has(id)) return rects.get(id);
    return origRect.call(this);
  };

  rects.set("a", { left: 8, top: 10, width: 240, height: 30, right: 248, bottom: 40 });
  rects.set("b", { left: 8, top: 72, width: 240, height: 30, right: 248, bottom: 102 });
  rects.set("c", { left: 8, top: 104, width: 240, height: 48, right: 248, bottom: 152 });

  function List({ active, mode = "shared" }) {
    return h(
      ActivePillLayout.Provider,
      { value: mode },
      h("div", { "data-row": "a" }, active === "a" ? h(ActivePill, { layoutId: "test-nav", className: "bg-bg-selected" }) : null),
      h("div", { "data-row": "b" }, active === "b" ? h(ActivePill, { layoutId: "test-nav", className: "bg-bg-selected" }) : null),
      h("div", { "data-row": "c" }, active === "c" ? h(ActivePill, { layoutId: "test-nav", className: "bg-bg-selected" }) : null),
    );
  }

  try {
    const view = await render(h(List, { active: "a" }));
    assert.equal(animCalls.length, 0, "initial mount does not animate");
    // Deliver post-layout ResizeObserver for pill A so its resting rect caches cleanly.
    const pillA = view.container.querySelector("[data-active-pill]");
    resizeObservers.trigger(pillA);
    assert.equal(animCalls.length, 0, "initial resting rect capture does not animate");

    // Switch a -> b (same dimensions: pure translate3d spring, no scale).
    // Incoming pill defers getBoundingClientRect + el.animate to one-shot post-layout RO (0 forced layout in useLayoutEffect).
    await view.rerender(h(List, { active: "b" }));
    assert.equal(animCalls.length, 0, "does not force synchronous layout inside useLayoutEffect");
    const pillB = view.container.querySelector("[data-active-pill]");
    resizeObservers.trigger(pillB);
    assert.equal(animCalls.length, 1, "spawns single GPU WAAPI spring flight on post-layout pre-paint RO");
    const flightAB = animCalls[0];
    assert.equal(flightAB.options.duration, 340);
    assert.equal(flightAB.keyframes[0].transform, "translate3d(0px, -62px, 0)");
    assert.equal(flightAB.keyframes.at(-1).transform, "translate3d(0px, 0px, 0)");
    assert.equal(flightAB.el.style.willChange, "transform");
    assert.equal(flightAB.el.getAttribute("data-layout-id"), "test-nav");

    // Rapid switch b -> c mid-flight (different height 30 -> 48: cancels b and launches translate3d + scale).
    await view.rerender(h(List, { active: "c" }));
    assert.equal(flightAB.cancelled, true, "prior flight cancels on mid-flight retarget");
    const pillC = view.container.querySelector("[data-active-pill]");
    resizeObservers.trigger(pillC);
    assert.equal(animCalls.length, 2);
    const flightBC = animCalls[1];
    assert.match(flightBC.keyframes[0].transform, /^translate3d\([^)]+\) scale\(/, "resized flight includes GPU scale");
    assert.equal(flightBC.keyframes.at(-1).transform, "translate3d(0px, 0px, 0) scale(1, 1)");
    assert.equal(flightBC.el.style.transformOrigin, "0 0");

    await act(async () => { flightBC.finishNow(); });
    assert.equal(flightBC.el.style.willChange, "", "willChange clears on finish");
    assert.equal(flightBC.el.style.transformOrigin, "", "transformOrigin restores on finish");

    // Reduced motion suppresses animation.
    reduced = true;
    await view.rerender(h(List, { active: "a" }));
    resizeObservers.trigger(view.container.querySelector("[data-active-pill]"));
    assert.equal(animCalls.length, 2, "prefers-reduced-motion suppresses flight");
    reduced = false;

    // Static layout suppresses shared animation and data-layout-id.
    await view.rerender(h(List, { active: "b", mode: "static" }));
    assert.equal(animCalls.length, 2, "static layout suppresses shared flight");
    const staticPill = view.container.querySelector("[data-active-pill]");
    assert.equal(staticPill.getAttribute("data-layout-id"), null);

    await view.unmount();
  } finally {
    proto.animate = origAnimate;
    proto.getBoundingClientRect = origRect;
    baseWindow.matchMedia = origMatchMedia;
  }
});

test("HoverTrack caches anchor and row geometry across sweeps, invalidates on scroll/leave, and never reads offsetWidth", async () => {
  function SweepHarness() {
    const ref = useRef(null);
    return h(
      "div",
      { className: "rail-scroll" },
      h(
        "div",
        { id: "sweepList", ref },
        h(HoverTrack, { containerRef: ref, itemSelector: ".ui-list-item" }),
        h("div", { id: "r1", className: "ui-list-item" }, "Row 1"),
        h("div", { id: "r2", className: "ui-list-item" }, "Row 2"),
      ),
    );
  }

  const view = await render(h(SweepHarness));
  const scroller = view.container.querySelector(".rail-scroll");
  const list = view.container.querySelector("#sweepList");
  const pill = list.querySelector("[data-hover-pill]");
  const r1 = list.querySelector("#r1");
  const r2 = list.querySelector("#r2");

  let anchorReads = 0;
  let r1Reads = 0;
  let r2Reads = 0;
  let offsetWidthReads = 0;

  list.scrollLeft = 0;
  list.scrollTop = 0;
  list.getBoundingClientRect = () => { anchorReads += 1; return { left: 0, top: 0, width: 260, height: 100 }; };
  r1.getBoundingClientRect = () => { r1Reads += 1; return { left: 8, top: 0, width: 244, height: 30 }; };
  r2.getBoundingClientRect = () => { r2Reads += 1; return { left: 8, top: 31, width: 244, height: 30 }; };
  Object.defineProperty(pill, "offsetWidth", {
    configurable: true,
    get() { offsetWidthReads += 1; return 244; },
  });

  const fire = (el, type) => {
    const ev = new baseWindow.Event(type, { bubbles: type !== "pointerleave", cancelable: true });
    Object.defineProperty(ev, "pointerType", { value: "mouse" });
    el.dispatchEvent(ev);
  };

  try {
    assert.equal(pill.style.contain, "layout style", "hover pill isolates its box changes");
    await view.act(() => fire(r1, "pointerover"));
    await view.act(() => fire(r2, "pointerover"));
    await view.act(() => fire(r1, "pointerover"));
    await view.act(() => fire(r2, "pointerover"));

    assert.equal(anchorReads, 1, "anchor rect read once for the entire pointer sweep");
    assert.equal(r1Reads, 1, "row 1 rect cached across repeated sweep visits");
    assert.equal(r2Reads, 1, "row 2 rect cached across repeated sweep visits");
    assert.equal(offsetWidthReads, 0, "zero forced offsetWidth reflows");
    assert.equal(pill.style.transform, "translate3d(8px, 31px, 0)");

    // Scroll invalidates cached geometry.
    await view.act(() => scroller.dispatchEvent(new baseWindow.Event("scroll")));
    await view.act(() => fire(r1, "pointerover"));
    assert.equal(anchorReads, 2, "scroll invalidates cached anchor geometry");
    assert.equal(r1Reads, 2, "scroll invalidates cached row geometry");
    assert.equal(offsetWidthReads, 0);
  } finally {
    await view.unmount();
  }
});
