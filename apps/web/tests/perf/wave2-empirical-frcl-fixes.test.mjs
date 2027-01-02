/** Regression tests for Wave 2-A empirical CDP forced-reflow & LoAF fixes (#353 / #358):
 *  1. pierre-file-tree.tsx: 0 synchronous scrollTop reads in scroll listener (deferred to rAF reportRange).
 *  2. use-chat-area-stick.ts: 0 synchronous scrollTop writes inside ResizeObserver during viewportMoving()
 *     (coalesced post-RO macrotask keeps distFromBottom === 0 with 0 FrcS/FrcL and cancels on reader scroll-up).
 *  3. use-history-window.ts: 0 post-settle forced layouts on passive synthetic width-clamp scrolls,
 *     and post-paint afterNextPaint scheduling when a reader has interacted.
 *  4. use-wide-list.ts & Moves: targeted listener buckets (0 column wakes on 32px wide-mode room/field ticks),
 *     0px hidden ResizeObserver guard, hidden-root early exit, monotonic [data-conv-row] vertical culling,
 *     and skipping container origins reads when no ghost copies are spawned.
 *  5. ActivePill: 0 synchronous getBoundingClientRect() in useLayoutEffect (both cold unmount via cached
 *     resting rect and incoming mount via one-shot post-layout ResizeObserver), rapid double-switch origin
 *     forwarding with 0 DOM reads, and scroll/resize resting-rect invalidation.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, describe, test } from "node:test";
import { fileURLToPath } from "node:url";
import { parseHTML } from "linkedom";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../_support/dom.mjs";

const webRoot = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const readWeb = (rel) => readFileSync(join(webRoot, rel), "utf8");

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
});

const window = installDom();
const { document } = globalThis;
if (typeof globalThis.DOMRect === "undefined") {
  globalThis.DOMRect = class DOMRect {
    constructor(x = 0, y = 0, w = 0, h = 0) {
      this.x = x; this.y = y; this.width = w; this.height = h;
      this.left = x; this.top = y; this.right = x + w; this.bottom = y + h;
    }
  };
}
if (typeof globalThis.getComputedStyle !== "function") {
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    paddingBottom: "0px",
    contentVisibility: "visible",
    getPropertyValue: () => "",
  });
}

const { createElement: h, useRef } = await import("react");
const { useChatAreaStick } = await import("../../components/chat/messages/list/use-chat-area-stick.ts");
const { useHistoryWindow } = await import("../../components/chat/messages/list/use-history-window.ts");
const { useSessionHistory } = await import("../../lib/chat/history/session-history.ts");
const { setRailSizing, setRailTransitioning } = await import("../../lib/tabs/canvas/rail-motion.ts");
const { setCanvasAnimating } = await import("../../lib/tabs/canvas/canvas-motion.ts");
const { useListColumns, useLineRoom, useSearchField, useWideList } = await import("../../components/sidebar/use-wide-list.ts");
const { Moves } = await import("../../lib/motion/moves.ts");
const { ActivePill } = await import("../../components/ui/active-pill.tsx");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function triggerBox(el, width, height) {
  setRect(el, { width, height });
  for (const obs of resizeObservers.instances) {
    if (obs.targets.has(el)) {
      obs.callback([{
        target: el,
        contentRect: { width, height, top: 0, left: 0, right: width, bottom: height },
        borderBoxSize: [{ inlineSize: width, blockSize: height }],
      }], obs);
    }
  }
}

afterEach(() => {
  setCanvasAnimating(false);
});

describe("Wave 2-A #1: pierre-file-tree.tsx scrollTop deferred out of scroll listener", () => {
  test("scrolled() performs zero synchronous scroll.scrollTop reads and reportRange() reads scrollTop inside rAF", () => {
    const src = readWeb("components/files/explorer/pierre-file-tree.tsx");
    assert.match(
      src,
      /const scrolled = \(\) => \{\s*rangeMoved\(\);\s*\};/,
      "scrolled() must only schedule rangeMoved() with 0 synchronous scrollTop reads",
    );
    assert.doesNotMatch(
      src,
      /const scrolled = \(\) => \{[^}]*scroll\.scrollTop/,
      "scrolled() must never read scroll.scrollTop synchronously inside the scroll event",
    );
    assert.match(
      src,
      /const reportRange = \(\) => \{[\s\S]*?if \(!view \|\| !count\) return;[\s\S]*?const top = scroll\.scrollTop;/,
      "reportRange() reads scroll.scrollTop inside the rAF callback after checking view & count",
    );
  });
});

describe("Wave 2-A #2: use-chat-area-stick.ts post-RO coalesced live bottom-pin", () => {
  test("coalesces multi-entry RO height bursts into 1 clean post-RO scrollTop write and cancels if user scrolls up before flush", async () => {
    const token = Symbol("w2a-stick");
    let areaEl;
    let msgsEl;
    let areaHeight = 600;
    let areaScrollHeight = 1400;
    let areaScrollTop = 800;
    let layoutReads = 0;
    let scrollWrites = 0;

    function Host({ id }) {
      const areaRef = useRef(null);
      const colRef = useRef(null);
      useChatAreaStick(id, "seed-1", true, { sessionId: id, areaRef, columnRef: colRef });
      return h(
        "div",
        {
          ref: (el) => {
            areaRef.current = el;
            areaEl = el;
            if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
              Object.defineProperties(el, {
                clientWidth: { configurable: true, get: () => { layoutReads += 1; return 500; } },
                clientHeight: { configurable: true, get: () => { layoutReads += 1; return areaHeight; } },
                scrollHeight: { configurable: true, get: () => { layoutReads += 1; return areaScrollHeight; } },
                scrollTop: {
                  configurable: true,
                  get: () => { layoutReads += 1; return areaScrollTop; },
                  set: (v) => {
                    scrollWrites += 1;
                    areaScrollTop = Math.max(0, Math.min(Math.max(0, areaScrollHeight - areaHeight), v));
                  },
                },
              });
            }
          },
        },
        h("div", { ref: (el) => { colRef.current = el; msgsEl = el; } }),
      );
    }

    const view = await render(h(Host, { id: "s-w2a-pin" }));
    try {
      await view.act(async () => {
        triggerBox(areaEl, 500, 600);
        triggerBox(msgsEl, 500, 1400);
      });
      assert.equal(areaScrollTop, 800);

      // Multiple height growth ticks inside the same RO turn coalesce into 0 sync writes + 1 post-RO write.
      setRailSizing(token, true);
      layoutReads = 0;
      scrollWrites = 0;
      areaScrollHeight = 1600;
      triggerBox(msgsEl, 460, 1600);
      areaScrollHeight = 1850;
      triggerBox(msgsEl, 420, 1850);
      assert.equal(scrollWrites, 0, "0 synchronous scrollTop writes inside ResizeObserver callbacks");
      assert.equal(layoutReads, 0, "0 synchronous layout reads inside ResizeObserver callbacks");

      await wait(0);
      assert.equal(scrollWrites, 1, "coalesced burst performs exactly 1 clean post-RO scrollTop write");
      assert.equal(areaScrollTop, 1250, "lands glued at distFromBottom === 0");
      assert.equal(layoutReads, 0, "post-RO live pin performs 0 layout reads");

      // If the reader scrolls up (wheel deltaY < 0) before the macrotask fires, the pending live pin cancels.
      scrollWrites = 0;
      areaScrollHeight = 2050;
      triggerBox(msgsEl, 390, 2050);
      const wheelUp = new window.Event("wheel", { bubbles: true });
      Object.defineProperty(wheelUp, "deltaY", { value: -60 });
      areaEl.dispatchEvent(wheelUp);
      await wait(0);
      assert.equal(scrollWrites, 0, "reader upward wheel cancels pending post-RO live pin");
      assert.equal(areaScrollTop, 1250, "scrollTop stays where reader left it");
    } finally {
      setRailSizing(token, false);
      await view.unmount();
    }
  });
});

describe("Wave 2-A #3: use-history-window.ts skips passive rail-toggle forced layouts & uses afterNextPaint", () => {
  test("passive synthetic scrolls during rail toggle perform 0 post-settle layout reads; reader scroll runs post-paint", async () => {
    const token = Symbol("w2a-hist");
    useSessionHistory.setState({
      pages: {
        "s-w2a-hist": { before: null, after: null, head_id: "h1", generation: 1, loading: false, error: false },
      },
    });

    const origRaf = globalThis.requestAnimationFrame;
    const origCancel = globalThis.cancelAnimationFrame;
    const frames = new Map();
    let nextId = 1;
    globalThis.requestAnimationFrame = window.requestAnimationFrame = (cb) => {
      const id = nextId++;
      frames.set(id, cb);
      return id;
    };
    globalThis.cancelAnimationFrame = window.cancelAnimationFrame = (id) => { frames.delete(id); };

    const flushRaf = () => {
      const copy = [...frames.values()];
      frames.clear();
      for (const cb of copy) cb(performance.now());
    };

    let areaEl;
    let layoutReads = 0;
    function Host() {
      const areaRef = useRef(null);
      useHistoryWindow("s-w2a-hist", true, areaRef, "s-w2a-hist");
      return h("div", {
        className: "center-pane-chat",
      }, h("div", {
        id: "w2aHistArea",
        ref: (el) => {
          areaRef.current = el;
          areaEl = el;
          if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
            Object.defineProperties(el, {
              clientHeight: { configurable: true, get: () => { layoutReads += 1; return 600; } },
              scrollHeight: { configurable: true, get: () => { layoutReads += 1; return 3000; } },
              scrollTop: { configurable: true, get: () => { layoutReads += 1; return 2400; } },
            });
          }
        },
      }));
    }

    const view = await render(h(Host));
    try {
      // Complete initial post-paint attach.
      flushRaf();
      await wait(15);
      layoutReads = 0;

      // 1. During rail toggle (viewportMoving()), scroll events perform 0 layout reads.
      setRailTransitioning(token, true);
      areaEl.dispatchEvent(new window.Event("scroll"));
      areaEl.dispatchEvent(new window.Event("scroll"));
      flushRaf();
      await wait(15);
      assert.equal(layoutReads, 0, "0 layout reads during rail toggle");

      // 2. On settle, note() defers via afterNextPaint: 0 synchronous reads on
      //    settle AND 0 pre-paint rAF layout reads, then captures cleanly post-paint!
      setRailTransitioning(token, false);
      assert.equal(layoutReads, 0, "0 synchronous layout reads on settle");
      flushRaf();
      assert.equal(layoutReads, 0, "0 pre-paint rAF layout reads (deferred past paint via afterNextPaint)");
      await wait(15);
      assert.ok(layoutReads > 0, "post-paint note() captures anchor cleanly once layout is clean");
    } finally {
      setRailTransitioning(token, false);
      globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
      await view.unmount();
    }
  });
});

describe("Wave 2-A #4: use-wide-list targeted fan-out & Moves off-screen row culling", () => {
  test("use-wide-list isolates 32px wide-mode room/field ticks from column subscribers and ignores 0px hidden boxes", async () => {
    const sidebar = document.createElement("div");
    sidebar.id = "sidebar";
    const box = document.createElement("div");
    box.id = "convSection";
    sidebar.appendChild(box);
    document.body.appendChild(sidebar);

    let colRenders = 0;
    let wideRenders = 0;
    let roomRenders = 0;
    let fieldRenders = 0;
    let latest = { cols: 0, wide: false, room: 1, field: false };

    function ColProbe() { colRenders += 1; latest.cols = useListColumns(); return null; }
    function WideProbe() { wideRenders += 1; latest.wide = useWideList(); return null; }
    function RoomProbe() { roomRenders += 1; latest.room = useLineRoom(); return null; }
    function FieldProbe() { fieldRenders += 1; latest.field = useSearchField(5); return null; }

    const resize = async (width) => {
      setRect(box, { width, height: 600 });
      await view.act(async () => { resizeObservers.trigger(box); });
    };

    const view = await render(h("div", null, h(ColProbe), h(WideProbe), h(RoomProbe), h(FieldProbe)));
    try {
      // Enter 2-column wide mode at 416px (content = 400px -> columns = 2).
      await resize(416);
      assert.equal(latest.cols, 2);
      assert.equal(latest.wide, true);
      const colAt416 = colRenders;
      const wideAt416 = wideRenders;
      const roomAt416 = roomRenders;

      // Drag across wide 2-column range (448..640px, still columns === 2, while lineRoom & fieldPinnedCap tick every 32px):
      // column & wide subscribers must receive ZERO renders!
      for (const w of [448, 480, 512, 544, 576, 608, 640]) {
        await resize(w);
      }
      assert.equal(colRenders, colAt416, "32px wide-mode room/field ticks never wake useListColumns");
      assert.equal(wideRenders, wideAt416, "32px wide-mode room/field ticks never wake useWideList");
      assert.ok(roomRenders > roomAt416, "useLineRoom still updates cleanly across wide ticks");

      // Hidden 0px ResizeObserver tick must be ignored (never resets columns -> 0).
      const colBeforeZero = colRenders;
      const fieldBeforeZero = fieldRenders;
      await resize(0);
      assert.equal(latest.cols, 2, "0px hidden box preserves wide column state");
      assert.equal(colRenders, colBeforeZero, "0px hidden box emits 0 column renders");
      assert.equal(fieldRenders, fieldBeforeZero, "0px hidden box emits 0 field renders");

      // Exact 3-column breakpoint still switches immediately.
      await resize(690);
      assert.equal(latest.cols, 3, "674px content width switches immediately to 3 columns");
      await resize(280);
      assert.equal(latest.cols, 0);
    } finally {
      await view.unmount();
      sidebar.remove();
    }
  });

  test("Moves culls monotonic off-screen [data-conv-row] siblings, skips hidden 0x0 root, and skips origins reads without copies", () => {
    const rowsHtml = Array.from({ length: 100 }, (_, i) => {
      const y = i * 32;
      return `<div data-conv-row="" data-flip="chat:r${i}" data-flip-mark="16" data-rect="0,${y},280,30">Row ${i}</div>`;
    }).join("");
    const { window: w } = parseHTML(
      `<html><body><div id="sidebar" data-rect="0,0,300,600"><div class="rail-scroll" data-rect="0,0,300,600"><div id="convList" data-wide-list="false" data-rect="0,0,300,3200"><div data-flip="in:all" data-rect="0,0,300,3200">${rowsHtml}</div></div></div></div></body></html>`,
    );

    const prevDoc = globalThis.document;
    const prevWin = globalThis.window;
    const prevDOMRect = globalThis.DOMRect;
    const prevGCS = globalThis.getComputedStyle;
    const prevRO = globalThis.ResizeObserver;

    const rectReads = [];
    const anims = [];
    let roObserved = 0;

    globalThis.document = w.document;
    globalThis.window = w;
    w.matchMedia = () => ({ matches: false });
    globalThis.DOMRect = class {
      constructor(x = 0, y = 0, width = 0, height = 0) {
        Object.assign(this, { x, y, left: x, top: y, width, height, right: x + width, bottom: y + height });
      }
    };
    globalThis.getComputedStyle = () => ({
      contentVisibility: "visible",
      paddingBottom: "0px",
      width: "8px",
      height: "8px",
      backgroundColor: "rgb(140,140,148)",
      borderRadius: "4px",
    });
    const observers = [];
    globalThis.ResizeObserver = class {
      constructor(cb) { this.cb = cb; observers.push(this); }
      observe() { roObserved += 1; }
      disconnect() {}
    };
    w.HTMLElement.prototype.getBoundingClientRect = function () {
      rectReads.push(this.getAttribute("data-flip") || this.id || this.className || this.tagName);
      const [left, top, width, height] = (this.dataset.rect ?? "0,0,0,0").split(",").map(Number);
      return { left, top, width, height, right: left + width, bottom: top + height };
    };
    w.HTMLElement.prototype.animate = function (frames, options) {
      const a = { el: this, frames, options, finished: new Promise(() => {}), cancel() {}, effect: { getComputedTiming: () => ({ progress: 1 }) } };
      anims.push(a);
      return a;
    };

    try {
      const sidebar = w.document.getElementById("sidebar");
      const moves = new Moves({
        root: () => sidebar,
        view: ".rail-scroll",
        list: "#convList",
        skip: () => "",
        context: "data-wide-list",
      });

      // 1. 100 [data-conv-row] rows in a 600px viewport: only visible rows (0..18) + 1 boundary row (19)
      //    are measured; rows 20..99 (80 off-screen rows!) incur 0 getBoundingClientRect() calls!
      moves.capture();
      const rowReads = rectReads.filter((k) => k.startsWith("chat:r"));
      assert.ok(rowReads.length <= 21, `expected <= 21 row rect reads for 100 rows in 600px view, got ${rowReads.length}`);
      assert.ok(!rowReads.includes("chat:r50"), "off-screen row 50 must be culled without getBoundingClientRect");

      // 2. Pure reorder without copies: swaps r0 & r1, moves formerly-visible r2 off-screen (y=1200) ->
      //    r2 IS still measured (was.shown === true), and #convList origin rect is NOT read (no copies!).
      const r0 = w.document.querySelector("[data-flip='chat:r0']");
      const r1 = w.document.querySelector("[data-flip='chat:r1']");
      const r2 = w.document.querySelector("[data-flip='chat:r2']");
      r0.dataset.rect = "0,32,280,30";
      r1.dataset.rect = "0,0,280,30";
      r2.dataset.rect = "0,1200,280,30";
      rectReads.length = 0;
      moves.play();
      observers.at(-1).cb();
      assert.ok(rectReads.includes("chat:r2"), "formerly-visible row flying off-screen is still measured");
      assert.ok(!rectReads.includes("convList"), "pure reorder without copies skips #convList origins rect read");
      assert.ok(!rectReads.includes("chat:r80"), "run() also culls off-screen rows below fold");
      assert.ok(anims.length >= 2, "visible moved rows animate cleanly");

      // 3. Hidden 0x0 root short-circuits look() and play() skips ResizeObserver creation.
      const hiddenMoves = new Moves({
        root: () => sidebar,
        view: ".rail-scroll",
        list: "#convList",
        skip: () => "",
        context: "data-wide-list",
      });
      sidebar.dataset.rect = "0,0,0,0";
      rectReads.length = 0;
      roObserved = 0;
      hiddenMoves.capture();
      hiddenMoves.play();
      assert.equal(rectReads.length, 1, "hidden 0x0 root only checks root rect and skips DOM walk");
      assert.equal(roObserved, 0, "empty hidden capture skips ResizeObserver creation in play()");
    } finally {
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
      globalThis.DOMRect = prevDOMRect;
      globalThis.getComputedStyle = prevGCS;
      globalThis.ResizeObserver = prevRO;
    }
  });
});

describe("Wave 2-A #5: ActivePill zero forced layout in useLayoutEffect & cached resting rect", () => {
  test("0 synchronous getBoundingClientRect in useLayoutEffect on switch, caches resting rect across unmount, and forwards origin on rapid double-switch", async () => {
    const proto = window.HTMLElement.prototype;
    const origRect = proto.getBoundingClientRect;
    const origAnimate = proto.animate;
    const origMM = window.matchMedia;
    let rectReads = 0;
    const animCalls = [];
    const rects = new Map([
      ["a", { left: 8, top: 10, width: 220, height: 32, right: 228, bottom: 42 }],
      ["b", { left: 8, top: 44, width: 220, height: 32, right: 228, bottom: 76 }],
      ["c", { left: 8, top: 78, width: 220, height: 32, right: 228, bottom: 110 }],
    ]);

    window.matchMedia = () => ({ matches: false });
    proto.getBoundingClientRect = function () {
      const row = this.closest?.("[data-tab]");
      const id = row?.getAttribute("data-tab");
      if (id && rects.has(id)) {
        rectReads += 1;
        return rects.get(id);
      }
      return origRect.call(this);
    };
    proto.animate = function (keyframes, options) {
      const listeners = { finish: [], cancel: [] };
      const anim = {
        el: this,
        keyframes,
        options,
        addEventListener(type, fn) { if (listeners[type]) listeners[type].push(fn); },
        finishNow() { for (const fn of listeners.finish) fn(); },
        cancel() { for (const fn of listeners.cancel) fn(); },
      };
      animCalls.push(anim);
      return anim;
    };

    function Tabs({ active }) {
      return h(
        "div",
        { className: "rail-scroll" },
        ["a", "b", "c"].map((id) =>
          h("div", { key: id, "data-tab": id }, active === id ? h(ActivePill, { layoutId: "w2a-tabs" }) : null),
        ),
      );
    }

    const fireRO = (el) => {
      for (const obs of resizeObservers.instances) {
        if (obs.targets.has(el)) {
          obs.callback([{ target: el, contentRect: { width: 220, height: 32 } }], obs);
        }
      }
    };

    const view = await render(h(Tabs, { active: "a" }));
    try {
      // 1. Initial mount performs 0 synchronous getBoundingClientRect in useLayoutEffect.
      assert.equal(rectReads, 0, "0 synchronous rect reads on initial mount");
      fireRO(view.container.querySelector("[data-active-pill]"));
      assert.equal(rectReads, 1, "post-layout RO captures initial resting rect cleanly");

      // 2. Cold tab switch a -> b: unmount uses cached resting rect (0 reads!) and mount defers to RO (0 reads!).
      rectReads = 0;
      await view.rerender(h(Tabs, { active: "b" }));
      assert.equal(rectReads, 0, "0 synchronous getBoundingClientRect calls on unmount + mount during tab switch");
      assert.equal(animCalls.length, 0);

      // 3. Rapid double-switch b -> c BEFORE b's RO fires: forwards a's origin with 0 DOM reads!
      await view.rerender(h(Tabs, { active: "c" }));
      assert.equal(rectReads, 0, "0 DOM reads on rapid double-switch before RO fires");
      fireRO(view.container.querySelector("[data-active-pill]"));
      assert.equal(rectReads, 1, "1 post-layout pre-paint rect read for destination c");
      assert.equal(animCalls.length, 1, "glides cleanly from a (top 10) straight to c (top 78)");
      assert.equal(animCalls[0].keyframes[0].transform, "translate3d(0px, -68px, 0)");

      // 4. Once flight settles at rest, scrolling the container invalidates cached resting rect so unmount reads live rect.
      animCalls[0].finishNow();
      rectReads = 0;
      view.container.querySelector(".rail-scroll").dispatchEvent(new window.Event("scroll"));
      rects.set("c", { left: 8, top: 38, width: 220, height: 32, right: 228, bottom: 70 });
      await view.rerender(h(Tabs, { active: "a" }));
      assert.equal(rectReads, 1, "post-scroll unmount reads live rect once cache was invalidated");
      fireRO(view.container.querySelector("[data-active-pill]"));
      assert.equal(animCalls.at(-1).keyframes[0].transform, "translate3d(0px, 28px, 0)");

      // 5. Rail resize/toggle (setRailSizing) invalidates cached resting rect with 0 DOM reads during resize
      //    so the next tab switch reads the new post-resize left/width rather than flying from a stale rect.
      animCalls.at(-1).finishNow();
      const railTok = Symbol("w2a-pill-rail");
      rectReads = 0;
      setRailSizing(railTok, true);
      rects.set("a", { left: 1120, top: 10, width: 528, height: 32, right: 1648, bottom: 42 });
      rects.set("b", { left: 1120, top: 44, width: 528, height: 32, right: 1648, bottom: 76 });
      setRailSizing(railTok, false);
      assert.equal(rectReads, 0, "0 DOM reads while rail is resizing");
      await view.rerender(h(Tabs, { active: "b" }));
      assert.equal(rectReads, 1, "post-rail-resize unmount reads updated post-resize rect");
      fireRO(view.container.querySelector("[data-active-pill]"));
      assert.equal(
        animCalls.at(-1).keyframes[0].transform,
        "translate3d(0px, -34px, 0)",
        "post-resize glide translates vertically with zero horizontal/scale drift from stale pre-drag rect",
      );
    } finally {
      proto.getBoundingClientRect = origRect;
      proto.animate = origAnimate;
      window.matchMedia = origMM;
      await view.unmount();
    }
  });
});
