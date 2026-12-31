// Regression tests for pure left-sidebar resize rendering-efficiency optimizations
// (zero animation suppression or column-switching delay):
// - width-only ResizeObserver no-ops in useStableScrollEnd & ListWindow
// - narrow-mode zero-notification clamp AND immediate exact-breakpoint switching in use-wide-list
// - full Moves FLIP preserved during [data-rail-sizing] + read-before-write batching in run()
// - railSizing signaling into rail-motion, deferred aria-valuenow in useResizableRail,
//   invisible tuck-band deferral in useTuckedControls, and frame-0 data-width-settling in useMessageViewport.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../../_support/dom.mjs";

installLoader();
const window = installDom();
const { createElement: h, useRef } = await import("react");

const {
  railsMoving,
  railsSizing,
  setRailSizing,
  onRailMotionChange,
  onRailSizingChange,
} = await import("../../../lib/tabs/canvas/rail-motion.ts");
const { useStableScrollEnd } = await import("../../../components/sidebar/use-stable-scroll-end.ts");
const { useListWindow, useRun } = await import("../../../components/sidebar/sessions/list-window.ts");
const {
  useListColumns,
  useLineRoom,
  useSearchField,
} = await import("../../../components/sidebar/use-wide-list.ts");
const { Moves } = await import("../../../lib/motion/moves.ts");
const { useResizableRail } = await import("../../../components/layout/use-resizable-rail.ts");
const { useTuckedControls } = await import("../../../components/chat/composer/controls/use-tucked-controls.ts");
const { useMessageViewport, WIDTH_SETTLING_ATTR } = await import("../../../components/chat/messages/list/use-message-viewport.ts");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test("useStableScrollEnd skips forced layout reads and spacer writes on width-only resizes and rail drags, but still anchors deletions at rest", async () => {
  let scrollerEl;
  let spacerEl;
  let roomEl;
  let listEl;

  function Host() {
    const scrollerRef = useRef(null);
    const spacerRef = useRef(null);
    const roomRef = useRef(null);
    useStableScrollEnd(scrollerRef, spacerRef, roomRef);
    return h(
      "div",
      { id: "sidebar" },
      h(
        "div",
        { ref: (el) => { scrollerRef.current = el; scrollerEl = el; }, className: "rail-scroll" },
        h("div", { ref: (el) => { listEl = el; }, id: "convSection" }),
        h("div", { ref: (el) => { spacerRef.current = el; spacerEl = el; } }),
        h("div", { ref: (el) => { roomRef.current = el; roomEl = el; } }),
      ),
    );
  }

  const view = await render(h(Host));
  const token = Symbol("drag-scroll-end");
  try {
    let scrollHeight = 1200;
    let clientHeight = 600;
    let scrollTop = 600;
    let roomHeight = 0;
    let layoutReads = 0;
    let styleWrites = 0;

    Object.defineProperties(scrollerEl, {
      scrollHeight: { configurable: true, get: () => { layoutReads += 1; return scrollHeight + (parseFloat(spacerEl.style.height) || 0); } },
      clientHeight: { configurable: true, get: () => { layoutReads += 1; return clientHeight; } },
      scrollTop: {
        configurable: true,
        get: () => { layoutReads += 1; return scrollTop; },
        set: (v) => { scrollTop = v; },
      },
    });
    Object.defineProperty(roomEl, "offsetHeight", {
      configurable: true,
      get: () => { layoutReads += 1; return roomHeight; },
    });
    const rawStyle = spacerEl.style;
    Object.defineProperty(spacerEl, "style", {
      configurable: true,
      value: new Proxy(rawStyle, {
        get: (t, k) => t[k],
        set: (t, k, v) => { if (k === "height") styleWrites += 1; t[k] = v; return true; },
      }),
    });

    // Seed initial observed heights.
    setRect(listEl, { width: 260, height: 1200 });
    setRect(scrollerEl, { width: 260, height: 600 });
    resizeObservers.trigger(listEl);
    resizeObservers.trigger(scrollerEl);
    layoutReads = 0;
    styleWrites = 0;

    // 1. Width-only resizes at rest perform zero layout reads and zero spacer writes.
    for (const width of [280, 310, 350, 390, 260]) {
      setRect(listEl, { width, height: 1200 });
      setRect(scrollerEl, { width, height: 600 });
      resizeObservers.trigger(listEl);
      resizeObservers.trigger(scrollerEl);
    }
    assert.equal(layoutReads, 0, "width-only resizes must not read scrollHeight/offsetHeight");
    assert.equal(styleWrites, 0, "width-only resizes must not write spacer.style.height");

    // 2. While rail sizing is active, even height changes defer layout reads until settle.
    setRailSizing(token, true);
    setRect(listEl, { width: 520, height: 900 });
    setRect(scrollerEl, { width: 520, height: 600 });
    resizeObservers.trigger(listEl);
    resizeObservers.trigger(scrollerEl);
    assert.equal(layoutReads, 0, "no forced layout reads during active rail sizing");
    assert.equal(styleWrites, 0, "no redundant spacer writes when spare is already 0");
    setRailSizing(token, false);
    await wait(25);

    // 3. At rest, deleting a row near the bottom still holds scrollTop via spacer.
    scrollHeight = 1200;
    scrollTop = 600;
    setRect(listEl, { width: 260, height: 1200 });
    resizeObservers.trigger(listEl);
    scrollHeight = 1140;
    scrollTop = 540;
    setRect(listEl, { width: 260, height: 1140 });
    resizeObservers.trigger(listEl);
    assert.equal(spacerEl.style.height, "60px", "spacer holds lost height on row deletion");
    assert.equal(scrollTop, 600, "scrollTop stays anchored");
  } finally {
    setRailSizing(token, false);
    await view.unmount();
  }
});

test("ListWindow skips settle('resize') on width-only ResizeObserver ticks and still refits on height changes", async () => {
  let scrollerEl;
  let contentEl;
  let measureCalls = 0;

  function Host() {
    const list = useListWindow(true);
    const [runRef, shown] = useRun(
      list,
      "data-conv-row",
      () => 20,
      (_el) => {
        measureCalls += 1;
        return () => ({ from: 0, to: 20 });
      },
      "flat",
    );
    return h(
      "div",
      { ref: (el) => { scrollerEl = el; }, className: "overflow-y-auto" },
      h(
        "div",
        { ref: (el) => { contentEl = el; }, id: "convList" },
        h(
          "div",
          { ref: list.scopeRef, className: "contents" },
          h("div", { ref: runRef, "data-shown": `${shown.from}-${shown.to}` }),
        ),
      ),
    );
  }

  let rectReads = 0;
  let counting = false;
  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    if (counting) rectReads += 1;
    return origRect.call(this);
  };

  const fireResize = (target, width, height) => {
    setRect(target, { width, height });
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(target)) {
        obs.callback([{ target, contentRect: { width, height, left: 0, top: 0, right: width, bottom: height } }], obs);
      }
    }
  };

  const view = await render(h(Host));
  try {
    await view.act(async () => {
      fireResize(scrollerEl, 260, 600);
      fireResize(contentEl, 260, 3000);
    });
    rectReads = 0;
    measureCalls = 0;
    counting = true;

    for (const width of [276, 300, 332, 368, 392, 260]) {
      await view.act(async () => {
        fireResize(scrollerEl, width, 600);
        fireResize(contentEl, width, 3000);
      });
    }
    assert.equal(rectReads, 0, "width-only resizes perform zero getBoundingClientRect reads");
    assert.equal(measureCalls, 0, "width-only resizes perform zero run re-measurements");

    await view.act(async () => {
      fireResize(scrollerEl, 260, 420);
    });
    assert.ok(rectReads > 0 && measureCalls > 0, "height change still triggers settle('resize')");
  } finally {
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});

test("use-wide-list clamps narrow drags to zero wakes while switching immediately at exact 400/674/896px breakpoints even during fast drags", async () => {
  const sidebar = document.createElement("div");
  sidebar.id = "sidebar";
  const box = document.createElement("div");
  box.id = "convSection";
  sidebar.appendChild(box);
  document.body.appendChild(sidebar);

  let renders = 0;
  let state = { columns: 0, room: 1, field: false };
  function Probe() {
    renders += 1;
    state = {
      columns: useListColumns(),
      room: useLineRoom(3),
      field: useSearchField(3),
    };
    return null;
  }

  const token = Symbol("wide-list-immediate");
  const resizeWidth = async (width) => {
    setRect(box, { width, height: 600 });
    await view.act(async () => { resizeObservers.trigger(box); });
  };
  const view = await render(h(Probe));
  try {
    // Baseline narrow (listWidth = 280 -> content width = 264 -> columns = 0).
    await resizeWidth(280);
    const baseRenders = renders;
    assert.equal(state.columns, 0);

    // 1. Narrow drag across 220..415px (content width 204..399px): zero subscriber wakes.
    setRailSizing(token, true);
    sidebar.setAttribute("data-rail-sizing", "");
    for (const w of [220, 260, 300, 332, 364, 396, 415, 280]) {
      await resizeWidth(w);
    }
    assert.equal(renders, baseRenders, "narrow drag produces zero store notifications");

    // 2. Exact breakpoints switch immediately with NO hysteresis and NO velocity delay,
    //    even while actively dragging fast!
    await resizeWidth(416); // 416 - 16 = 400 -> 2 columns immediately
    assert.equal(state.columns, 2, "400px content width switches immediately to 2 columns");

    await resizeWidth(415); // 415 - 16 = 399 -> back to 0 immediately (no hysteresis)
    assert.equal(state.columns, 0, "399px content width returns immediately to 0 columns");

    await resizeWidth(690); // 690 - 16 = 674 -> 3 columns immediately (no velocity deferral)
    assert.equal(state.columns, 3, "674px content width switches immediately to 3 columns");

    await resizeWidth(912); // 912 - 16 = 896 -> 4 columns immediately
    assert.equal(state.columns, 4, "896px content width switches immediately to 4 columns");

    await resizeWidth(280);
    assert.equal(state.columns, 0, "returns immediately to narrow on rapid shrink");
  } finally {
    setRailSizing(token, false);
    await view.unmount();
    sidebar.remove();
  }
});

test("Moves preserves full FLIP animations during data-rail-sizing and batches getComputedStyle reads before DOM writes", async () => {
  const sidebar = document.createElement("div");
  sidebar.id = "sidebar";
  sidebar.dataset.rect = "0,0,300,600";
  const scroller = document.createElement("div");
  scroller.className = "rail-scroll";
  scroller.dataset.rect = "0,0,300,600";
  const convList = document.createElement("div");
  convList.id = "convList";
  convList.setAttribute("data-wide-list", "false");
  convList.dataset.rect = "0,0,300,600";
  const rowA = document.createElement("div");
  rowA.dataset.flip = "chat:a";
  rowA.dataset.rect = "0,0,300,30";
  const rowB = document.createElement("div");
  rowB.dataset.flip = "chat:b";
  rowB.dataset.rect = "0,31,300,30";
  const sq = document.createElement("div");
  sq.dataset.flip = "chat:sq";
  sq.dataset.rect = "100,200,11,11";
  sq.setAttribute("data-square", "sq");
  convList.append(rowA, rowB, sq);
  scroller.append(convList);
  sidebar.append(scroller);
  document.body.appendChild(sidebar);

  let animCalls = 0;
  const ops = [];
  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  const origAnimate = window.HTMLElement.prototype.animate;
  const origMatchMedia = window.matchMedia;
  const origDOMRect = globalThis.DOMRect;
  const origGetComputedStyle = globalThis.getComputedStyle;

  window.HTMLElement.prototype.getBoundingClientRect = function () {
    const [left, top, width, height] = (this.dataset.rect ?? "0,0,0,0").split(",").map(Number);
    return { left, top, width, height, right: left + width, bottom: top + height };
  };
  window.HTMLElement.prototype.animate = function () {
    animCalls += 1;
    ops.push("write:animate");
    return { finished: new Promise(() => {}), cancel() {}, effect: { getComputedTiming: () => ({ progress: 1 }) } };
  };
  window.matchMedia = () => ({ matches: false });
  globalThis.getComputedStyle = (el) => {
    ops.push("read:style");
    return {
      contentVisibility: "visible",
      position: "static",
      opacity: el?.dataset?.hidden === "1" ? "0" : "1",
      width: el?.dataset?.flipGlyph === "dot" ? "8px" : "11px",
      height: el?.dataset?.flipGlyph === "dot" ? "8px" : "11px",
      borderRadius: el?.hasAttribute?.("data-square") ? "3px" : "4px",
      backgroundColor: "rgb(140, 140, 148)",
    };
  };
  globalThis.DOMRect = class {
    constructor(left, top, width, height) {
      Object.assign(this, { left, top, width, height, right: left + width, bottom: top + height });
    }
  };

  try {
    const moves = new Moves({
      root: () => sidebar,
      view: ".rail-scroll",
      list: "#convList",
      skip: () => "",
      context: "data-wide-list",
    });

    // 1. Even with data-rail-sizing present, FLIP animations MUST run normally (never suppressed).
    sidebar.setAttribute("data-rail-sizing", "");
    moves.capture();
    rowA.dataset.rect = "0,31,300,30";
    rowB.dataset.rect = "0,0,300,30";
    // Morph square -> row simultaneously so morphSquareToMark runs alongside regular moves.
    sq.remove();
    const morphed = document.createElement("div");
    morphed.dataset.flip = "chat:sq";
    morphed.dataset.flipMark = "17";
    morphed.dataset.rect = "0,62,300,30";
    morphed.innerHTML = '<span data-flip-point=""><span data-flip-glyph="dot"></span></span><span class="title">Title</span><button data-hidden="1"></button>';
    convList.append(morphed);
    ops.length = 0;
    moves.play();
    resizeObservers.trigger(sidebar);

    assert.ok(animCalls >= 3, "FLIP animations play normally even while data-rail-sizing is active");
    const lastRead = ops.lastIndexOf("read:style");
    const firstWrite = ops.indexOf("write:animate");
    assert.ok(firstWrite > lastRead, `all getComputedStyle reads must precede DOM writes/animations: ${ops.join(", ")}`);
  } finally {
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    window.HTMLElement.prototype.animate = origAnimate;
    window.matchMedia = origMatchMedia;
    globalThis.DOMRect = origDOMRect;
    if (origGetComputedStyle) globalThis.getComputedStyle = origGetComputedStyle;
    else delete globalThis.getComputedStyle;
    sidebar.remove();
  }
});

test("useResizableRail signals rail-motion on frame 0, defers aria-valuenow during drag, and coordinates useMessageViewport & useTuckedControls", async () => {
  let railApi;
  let shellEl;
  let handleEl;
  let chatAreaEl;
  let bandEl;
  let boxEl;

  const boxLayout = { left: 24, top: 0, width: 600, height: 52 };
  const origDescriptors = {};
  for (const [prop, key] of [["offsetLeft", "left"], ["offsetTop", "top"], ["offsetWidth", "width"], ["offsetHeight", "height"]]) {
    origDescriptors[prop] = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, prop);
    Object.defineProperty(window.HTMLElement.prototype, prop, {
      configurable: true,
      get() { return this.hasAttribute("data-test-composer-box") ? boxLayout[key] : 0; },
    });
  }

  function Harness() {
    railApi = useResizableRail({
      open: true,
      minWidth: 200,
      maxWidth: 800,
      defaultWidth: 288,
      direction: 1,
      storageKey: "perf-test-rail",
    });
    const areaRef = useRef(null);
    useMessageViewport("chat-1", [], true, areaRef);
    const boxRef = useRef(null);
    const tuck = useTuckedControls(boxRef, true);
    return h(
      "div",
      null,
      h(
        "div",
        {
          id: "shell",
          style: railApi.style,
          ...railApi.shellProps,
          ref: (el) => { railApi.shellProps.ref.current = el; shellEl = el; },
        },
        h("div", {
          id: "handle",
          ...railApi.resizeHandleProps,
          ref: (el) => { railApi.resizeHandleProps.ref.current = el; handleEl = el; },
        }),
      ),
      h("div", { id: "chatArea", ref: (el) => { areaRef.current = el; chatAreaEl = el; } }),
      h(
        "div",
        { className: "stack" },
        h("div", { ref: (el) => { tuck.bandRef.current = el; bandEl = el; }, "data-tuck-band": "" }),
        h("div", { ref: (el) => { boxRef.current = el; boxEl = el; }, "data-test-composer-box": "" }),
      ),
    );
  }

  const motionEvents = [];
  const sizingEvents = [];
  const offMotion = onRailMotionChange(() => motionEvents.push(railsMoving()));
  const offSizing = onRailSizingChange(() => sizingEvents.push(railsSizing()));
  const view = await render(h(Harness));
  try {
    handleEl.setPointerCapture = () => {};
    assert.equal(railsSizing(), false);
    assert.equal(chatAreaEl.hasAttribute(WIDTH_SETTLING_ATTR), false);
    assert.equal(handleEl.getAttribute("aria-valuenow"), "288");

    let ariaWrites = 0;
    const origSetAttr = handleEl.setAttribute.bind(handleEl);
    handleEl.setAttribute = (name, value) => {
      if (name === "aria-valuenow") ariaWrites += 1;
      return origSetAttr(name, value);
    };

    let bandWrites = 0;
    const rawBandStyle = bandEl.style;
    Object.defineProperty(bandEl, "style", {
      configurable: true,
      value: new Proxy(rawBandStyle, {
        get: (t, k) => t[k],
        set: (t, k, v) => { bandWrites += 1; t[k] = v; return true; },
      }),
    });

    await view.act(async () => {
      railApi.resizeHandleProps.onPointerDown({
        button: 0, clientX: 288, pointerId: 1, preventDefault() {}, currentTarget: handleEl,
      });
    });
    assert.equal(railsSizing(), true, "railsSizing() true immediately on pointerdown");
    assert.equal(railsMoving(), true, "railsMoving() true immediately on pointerdown");
    assert.equal(chatAreaEl.hasAttribute(WIDTH_SETTLING_ATTR), true, "chatArea enters data-width-settling on frame 0");

    for (const x of [340, 420, 500]) {
      await view.act(async () => {
        railApi.resizeHandleProps.onPointerMove({ buttons: 1, clientX: x });
        await wait(20);
      });
      boxLayout.left += 10;
      resizeObservers.trigger(boxEl);
    }
    assert.equal(shellEl.style.width, "500px", "shell width tracks pointer smoothly");
    assert.equal(ariaWrites, 0, "aria-valuenow is not mutated on every drag frame");
    assert.equal(bandWrites, 0, "useTuckedControls skips invisible band.style writes while rail is sizing");

    await view.act(async () => { railApi.resizeHandleProps.onPointerUp(); });
    assert.equal(railsSizing(), false);
    assert.equal(railsMoving(), false);
    assert.equal(handleEl.getAttribute("aria-valuenow"), "500", "aria-valuenow syncs on release");
    await view.act(async () => { await wait(25); });
    assert.ok(bandWrites > 0, "tuck band re-places once after rail sizing finishes");
    assert.equal(bandEl.style.left, `${boxLayout.left - 6}px`);
    await view.act(async () => { await wait(160); });
    assert.equal(chatAreaEl.hasAttribute(WIDTH_SETTLING_ATTR), false, "data-width-settling clears after settle");
    assert.deepEqual(sizingEvents, [true, false]);
    assert.deepEqual(motionEvents, [true, false]);
  } finally {
    offMotion();
    offSizing();
    for (const [prop, desc] of Object.entries(origDescriptors)) {
      if (desc) Object.defineProperty(window.HTMLElement.prototype, prop, desc);
      else delete window.HTMLElement.prototype[prop];
    }
    await view.unmount();
  }
});
