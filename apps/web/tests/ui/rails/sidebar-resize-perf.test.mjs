// Regression tests for pure left-sidebar resize rendering-efficiency optimizations
// (zero animation suppression or column-switching delay):
// - width-only ResizeObserver no-ops in useStableScrollEnd & ListWindow
// - narrow-mode zero-notification clamp AND immediate exact-breakpoint switching in use-wide-list
// - full Moves FLIP preserved during [data-rail-sizing] + read-before-write batching in run()
// - railSizing signaling into rail-motion, deferred aria-valuenow in useResizableRail,
//   invisible tuck-band deferral in useTuckedControls, and frame-0 data-width-settling in useMessageViewport.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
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
  setRailTransitioning,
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
const { attachOverlayScrollbar } = await import("../../../lib/runtime-bridge/dom/scrollbar.ts");
const { setCenterBodySize, useCenterBodySize, watchCenterBodySize } = await import("../../../lib/tabs/canvas/center-body-size.ts");
const { partWritten, partOpen } = await import("../../../lib/chat/markdown/written-parts.ts");
const { useCompactControlsRow } = await import("../../../components/chat/composer/controls/use-compact-controls-row.ts");
const { useCompactEnvironmentRow } = await import("../../../components/chat/composer/environment-row/use-compact-environment-row.ts");
const { useComposerInputEffects } = await import("../../../components/chat/composer/input/use-composer-input-effects.ts");
const { useChatAreaStick } = await import("../../../components/chat/messages/list/use-chat-area-stick.ts");
const { MessageRail } = await import("../../../components/chat/messages/navigation/message-rail.tsx");
const { RecyclableRow } = await import("../../../components/chat/messages/list/rows/message-rows.tsx");
const { useHistoryWindow } = await import("../../../components/chat/messages/list/use-history-window.ts");
const { FileBreadcrumb } = await import("../../../components/files/file-management.tsx");
const { getRowHeight } = await import("../../../lib/chat/history/message-window.ts");
const { setCanvasAnimating, setCanvasDragFlag } = await import("../../../lib/tabs/canvas/canvas-motion.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { COMPOSER_RESERVE_SHRINK_EVENT, COMPOSER_TUCK_SHIFT_VAR } = await import("../../../lib/chat/history/chat-scroll.ts");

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

test("useResizableRail signals railsMoving() synchronously on Frame 0 of collapse/expand so chatArea enables data-width-settling before paint", async () => {
  let railApi;
  let shellEl;
  let chatAreaEl;

  function Harness({ open }) {
    railApi = useResizableRail({
      open,
      minWidth: 200,
      maxWidth: 800,
      defaultWidth: 288,
      direction: 1,
      storageKey: "frame0-test-rail",
    });
    const areaRef = useRef(null);
    useMessageViewport("chat-frame0", [], true, areaRef);
    return h(
      "div",
      null,
      h("div", {
        id: "shell-f0",
        className: "rail-shell",
        style: railApi.style,
        ...railApi.shellProps,
        ref: (el) => { railApi.shellProps.ref.current = el; shellEl = el; },
      }),
      h("div", { id: "chatArea", ref: (el) => { areaRef.current = el; chatAreaEl = el; } }),
    );
  }

  const view = await render(h(Harness, { open: true }));
  try {
    // Allow first drawn frame so subsequent toggles are real moves.
    await view.act(async () => { await wait(25); });
    assert.equal(railsMoving(), false);
    assert.equal(chatAreaEl.hasAttribute(WIDTH_SETTLING_ATTR), false);

    // Collapse: railsMoving() and data-width-settling engage synchronously on Frame 0 (no transitionrun needed).
    await view.rerender(h(Harness, { open: false }));
    assert.equal(railsMoving(), true, "railsMoving() is true on Frame 0 of collapse");
    assert.equal(chatAreaEl.hasAttribute(WIDTH_SETTLING_ATTR), true, "chatArea enters data-width-settling on Frame 0 of collapse");

    // Ending width transition releases railsMoving() immediately.
    await view.act(async () => {
      railApi.shellProps.onTransitionEnd({ target: shellEl, currentTarget: shellEl, propertyName: "width" });
    });
    assert.equal(railsMoving(), false, "width transitionend clears Frame-0 transitioning token");

    // Expand: railsMoving() also engages synchronously on Frame 0.
    await view.rerender(h(Harness, { open: true }));
    assert.equal(railsMoving(), true, "railsMoving() is true on Frame 0 of expand");
    assert.equal(chatAreaEl.hasAttribute(WIDTH_SETTLING_ATTR), true, "chatArea enters data-width-settling on Frame 0 of expand");

    await view.act(async () => {
      railApi.shellProps.onTransitionEnd({ target: shellEl, currentTarget: shellEl, propertyName: "width" });
    });
    assert.equal(railsMoving(), false);
  } finally {
    await view.unmount();
  }
});

test("layout.css & sidebar.css shield drag-end custom property inheritance and eliminate non-composited will-change:width & inherited pointer-events:none", () => {
  const stripComments = (css) => css.replace(/\/\*[\s\S]*?\*\//g, "");
  const layoutCss = stripComments(readFileSync(new URL("../../../app/styles/base/layout.css", import.meta.url), "utf8"));
  const sidebarCss = stripComments(readFileSync(new URL("../../../app/styles/base/sidebar.css", import.meta.url), "utf8"));
  assert.match(layoutCss, /@property --rail-open-w\s*\{[^}]*inherits:\s*false;/);
  assert.match(layoutCss, /\.rail-open-width\s*>\s*#convList[\s\S]*--rail-open-card-w:\s*0px;/);
  assert.match(layoutCss, /\.rail-open-width\s*\{[^}]*will-change:\s*opacity;/);
  assert.doesNotMatch(layoutCss, /will-change:\s*width/, "will-change: width is non-composited and must be absent");
  assert.doesNotMatch(layoutCss, /\.rail-shell\[data-rail-sizing\]\s+\.rail-scroll\s*\{\s*pointer-events:\s*none;/, "inherited pointer-events:none restyled 5,000+ nodes per drag");
  assert.doesNotMatch(sidebarCss, /\.sidebar\.collapsed\s+\[data-scrollable\]/, "dead [data-scrollable] selector removed");
});

test("overlay scrollbars, center-body-size, and written-parts pause forced layouts/writes during railsMoving() and flush cleanly on settle", async () => {
  const token = Symbol("gating-test");
  const box = document.createElement("div");
  document.body.appendChild(box);
  let rectReads = 0;
  Object.defineProperties(box, {
    scrollHeight: { configurable: true, get: () => 1200 },
    clientHeight: { configurable: true, get: () => 300 },
    scrollWidth: { configurable: true, get: () => 400 },
    clientWidth: { configurable: true, get: () => 400 },
    scrollTop: { configurable: true, value: 0, writable: true },
  });
  box.getBoundingClientRect = () => {
    rectReads += 1;
    return { top: 0, left: 0, right: 400, bottom: 300, width: 400, height: 300 };
  };
  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    borderTopRightRadius: "0", borderBottomRightRadius: "0", zIndex: "auto", position: "static", display: "block",
  });

  // 1. Scrollbar: install and let thumb become visible, then verify zero measure() reads during railsMoving().
  const detach = attachOverlayScrollbar(box);
  // 2. center-body-size: watch single-pane body and verify zero Zustand churn mid-move.
  const bodyHost = document.createElement("div");
  const bodyEl = document.createElement("div");
  bodyHost.appendChild(bodyEl);
  document.body.appendChild(bodyHost);
  setCenterBodySize(1300, 800);
  const stopBody = watchCenterBodySize(bodyEl);
  let bodyNotifies = 0;
  const unsubBody = useCenterBodySize.subscribe(() => { bodyNotifies += 1; });
  // 3. written-parts: verify zero contain-intrinsic-height writes during railsMoving().
  const part = document.createElement("div");
  document.body.appendChild(part);
  partWritten(part);

  try {
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(30);
    rectReads = 0;
    bodyNotifies = 0;

    setRailTransitioning(token, true);
    assert.equal(railsMoving(), true);
    for (const w of [1260, 1220, 1180, 1140, 1100]) {
      box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
      box.dispatchEvent(new window.Event("overlay-scrollbar:measure"));
      setRect(bodyEl, { width: w, height: 800 });
      resizeObservers.trigger(bodyEl);
      setRect(part, { width: w, height: 220 });
      resizeObservers.trigger(part);
    }
    await wait(35);
    assert.equal(rectReads, 0, "scrollbar performs zero forced getBoundingClientRect reads while railsMoving()");
    assert.equal(bodyNotifies, 0, "center-body-size skips pixel-by-pixel Zustand notifications while single-pane rail moves");
    assert.equal(part.hasAttribute("data-written"), false, "written-parts defers contain-intrinsic-height writes while railsMoving()");

    setRailTransitioning(token, false);
    assert.equal(railsMoving(), false);
    assert.equal(useCenterBodySize.getState().width, 1100, "center-body-size flushes final width once rail settles");
    assert.equal(bodyNotifies, 1, "exactly one batched notification on settle");
    await wait(160);
    assert.ok(rectReads > 0, "scrollbar flushes a single settle measurement once rail motion ends");
  } finally {
    setRailTransitioning(token, false);
    unsubBody();
    stopBody();
    partOpen(part);
    detach();
    box.remove();
    bodyHost.remove();
    part.remove();
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
  }
});

test("useCompactControlsRow and useCompactEnvironmentRow defer expensive DOM-cloning/measuring passes during railsMoving() and settle once idle", async () => {
  const token = Symbol("composer-controls-motion");
  let controlsRow;
  let envRow;
  let availControls = 300;
  let availEnv = 400;
  let clones = 0;
  let envMeasureSawAttr = 0;

  const origClone = window.HTMLElement.prototype.cloneNode;
  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  const origGCS = globalThis.getComputedStyle;
  window.HTMLElement.prototype.cloneNode = function cloneNode(...args) {
    clones += 1;
    return origClone.apply(this, args);
  };
  window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
    if (this.hasAttribute("data-c-chip")) {
      return { left: 0, right: 180, width: 180, top: 0, bottom: 20, height: 20 };
    }
    if (this.hasAttribute("data-e-chip")) {
      if (this.parentElement?.dataset?.measuring) envMeasureSawAttr += 1;
      return { left: 0, right: 260, width: 260, top: 0, bottom: 20, height: 20 };
    }
    if (this === envRow) {
      return { left: 0, right: availEnv, width: availEnv, top: 0, bottom: 20, height: 20 };
    }
    return origRect.call(this);
  };
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    columnGap: "8px", position: "static", paddingRight: "0",
  });

  function Host() {
    const cRef = useRef(null);
    const eRef = useRef(null);
    useCompactControlsRow(cRef);
    useCompactEnvironmentRow(eRef);
    return h(
      "div",
      null,
      h("div", { ref: (el) => { cRef.current = el; controlsRow = el; }, className: "c-row" },
        h("span", { "data-c-chip": "" }, "a"),
        h("span", { "data-c-chip": "" }, "b"),
      ),
      h("div", { ref: (el) => { eRef.current = el; envRow = el; }, className: "e-row" },
        h("span", { "data-e-chip": "" }, "p"),
        h("span", { "data-e-chip": "" }, "w"),
      ),
    );
  }

  // Start rail motion BEFORE mounting so both rows start stale/unmeasured while a rail moves.
  setRailTransitioning(token, true);
  const view = await render(h(Host));
  try {
    Object.defineProperty(controlsRow, "clientWidth", { configurable: true, get: () => availControls });
    Object.defineProperty(envRow, "clientWidth", { configurable: true, get: () => availEnv });

    // Trigger resizes while rail is moving: zero DOM clones and zero data-measuring forced-layout loops!
    availControls = 200;
    availEnv = 200;
    resizeObservers.trigger(controlsRow);
    resizeObservers.trigger(envRow);
    await wait(30);
    assert.equal(clones, 0, "useCompactControlsRow must not clone DOM during railsMoving()");
    assert.equal(envMeasureSawAttr, 0, "useCompactEnvironmentRow must not run data-measuring loop during railsMoving()");

    // Once rail motion finishes, both rows measure cleanly once and compact as expected.
    setRailTransitioning(token, false);
    await view.act(async () => { await wait(35); });
    assert.ok(clones > 0, "useCompactControlsRow measures once after rail settles");
    assert.ok(envMeasureSawAttr > 0, "useCompactEnvironmentRow measures once after rail settles");
    assert.equal(controlsRow.dataset.compact, "true");
    assert.equal(envRow.dataset.compact, "true");
  } finally {
    setRailTransitioning(token, false);
    window.HTMLElement.prototype.cloneNode = origClone;
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
    await view.unmount();
  }
});

test("useChatAreaStick skips getComputedStyle & layout reads while keeping live bottom-pin during railsMoving()/canvasPanesMoving()/windowResizing() and snaps cleanly on settle", async () => {
  const token = Symbol("chat-stick-motion");
  let areaEl;
  let msgsEl;
  let styleReads = 0;
  let layoutReads = 0;
  let scrollWrites = 0;
  let areaScrollHeight = 1400;
  let areaScrollTop = 800;

  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = window.getComputedStyle = () => {
    styleReads += 1;
    return { paddingBottom: "160px", getPropertyValue: () => "160px" };
  };

  function Host() {
    const areaRef = useRef(null);
    const colRef = useRef(null);
    useChatAreaStick("stick-motion-test", "t1", true, {
      sessionId: "stick-motion-test",
      areaRef,
      columnRef: colRef,
    });
    return h(
      "div",
      {
        id: "chatAreaStickTest",
        ref: (el) => { areaRef.current = el; areaEl = el; },
      },
      h("div", {
        id: "chatMsgsStickTest",
        ref: (el) => { colRef.current = el; msgsEl = el; },
      }),
    );
  }

  const view = await render(h(Host));
  try {
    Object.defineProperties(areaEl, {
      clientHeight: { configurable: true, get: () => { layoutReads += 1; return 600; } },
      clientWidth: { configurable: true, get: () => { layoutReads += 1; return 900; } },
      scrollHeight: { configurable: true, get: () => { layoutReads += 1; return areaScrollHeight; } },
      scrollTop: {
        configurable: true,
        get: () => { layoutReads += 1; return areaScrollTop; },
        set: (v) => { scrollWrites += 1; areaScrollTop = Math.max(0, Math.min(areaScrollHeight - 600, v)); },
      },
    });
    // Arm composer hold so trimHold() WOULD call getComputedStyle twice on any un-gated scroll.
    document.dispatchEvent(Object.assign(new window.Event("openprogram:composer-reserve-shrink", { bubbles: true })));
    styleReads = 0;
    layoutReads = 0;
    scrollWrites = 0;

    setRailTransitioning(token, true);
    for (let i = 0; i < 6; i += 1) {
      areaScrollHeight += 40;
      areaEl.dispatchEvent(new window.Event("scroll"));
      setRect(areaEl, { width: 900 - i * 40, height: 600 });
      setRect(msgsEl, { width: 900 - i * 40, height: areaScrollHeight });
      const writesBefore = scrollWrites;
      resizeObservers.trigger(areaEl);
      resizeObservers.trigger(msgsEl);
      assert.equal(scrollWrites, writesBefore, "zero synchronous scrollTop writes inside ResizeObserver during railsMoving()");
      await wait(0);
    }
    assert.equal(styleReads, 0, "useChatAreaStick performs zero getComputedStyle forced layouts during railsMoving()");
    assert.equal(layoutReads, 0, "useChatAreaStick performs zero clientHeight/scrollHeight/scrollTop layout reads inside ResizeObserver during railsMoving()");
    assert.equal(areaEl.style.overflowAnchor, "none", "bottom-pinned chat disables native overflow-anchor so live bottom-pin never fights top-line anchoring");
    assert.equal(areaScrollTop, 1040, "bottom-pinned chat stays live glued at distFromBottom === 0 during railsMoving()");
    assert.equal(scrollWrites, 6, "one clean post-RO scrollTop pin write per height-changing resize frame");

    // Settling coalesces onto the next animation frame (0 synchronous layout reads
    // inside transitionend) and preserves the exact latest (1640 - 600 = 1040).
    setRailTransitioning(token, false);
    assert.equal(railsMoving(), false);
    assert.equal(layoutReads, 0, "useChatAreaStick performs zero synchronous clientHeight reads inside transitionend");
    await view.act(async () => { await wait(25); });
    assert.equal(areaScrollTop, 1040, "bottom-pinned chat stays cleanly at latest on rail settle");

    // Same zero-layout-read guarantee during canvasPanesMoving().
    layoutReads = 0;
    scrollWrites = 0;
    setCanvasAnimating(true);
    areaScrollHeight += 80;
    areaEl.dispatchEvent(new window.Event("scroll"));
    setRect(areaEl, { width: 700, height: 600 });
    resizeObservers.trigger(areaEl);
    assert.equal(layoutReads, 0, "zero layout reads during canvasPanesMoving()");
    assert.equal(scrollWrites, 0, "zero scrollTop writes during canvasPanesMoving()");
    setCanvasAnimating(false);
    assert.equal(layoutReads, 0, "zero synchronous layout reads on canvas motion-end callback");
    await view.act(async () => { await wait(25); });
    assert.equal(areaScrollTop, 1120, "bottom-pinned chat snaps cleanly to latest on canvas settle");

    // Rapid stop -> restart -> stop before post-paint settle fires must preserve
    // dirtyWhileMoving so the final settle still snaps even without a new RO event.
    setRailTransitioning(token, true);
    areaScrollHeight += 60;
    setRect(areaEl, { width: 760, height: 600 });
    resizeObservers.trigger(areaEl);
    setRailTransitioning(token, false); // schedules post-paint settle
    setRailTransitioning(token, true);  // cancels settle before it runs (no new RO event)
    setRailTransitioning(token, false); // final settle must still run follow()
    await view.act(async () => { await wait(25); });
    assert.equal(areaScrollTop, 1180, "rapid stop -> restart -> stop preserves dirty flag and snaps on final settle");

    // Same zero-layout-read guarantee during window resize (C1).
    layoutReads = 0;
    scrollWrites = 0;
    window.dispatchEvent(new window.Event("resize"));
    areaScrollHeight += 40;
    areaEl.dispatchEvent(new window.Event("scroll"));
    setRect(areaEl, { width: 680, height: 600 });
    resizeObservers.trigger(areaEl);
    assert.equal(layoutReads, 0, "zero layout reads during windowResizing()");
    assert.equal(scrollWrites, 0, "zero scrollTop writes during windowResizing()");
    await view.act(async () => { await wait(180); });
    assert.equal(areaScrollTop, 1220, "bottom-pinned chat snaps cleanly to latest after window resize settles");
  } finally {
    setRailTransitioning(token, false);
    setCanvasAnimating(false);
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
    await view.unmount();
  }
});

test("center-tab-strip.tsx & message-rows.tsx wire viewport/rail motion gates cleanly without altering visual layout logic", () => {
  const tabStripSrc = readFileSync(new URL("../../../components/center-tabs/strip/center-tab-strip.tsx", import.meta.url), "utf8");
  const msgRowsSrc = readFileSync(new URL("../../../components/chat/messages/list/rows/message-rows.tsx", import.meta.url), "utf8");
  assert.match(tabStripSrc, /import \{ onViewportMotionSettle, viewportMoving \} from "@\/lib\/tabs\/canvas\/rail-motion"/);
  assert.match(tabStripSrc, /if \(viewportMoving\(\)\)/);
  assert.match(tabStripSrc, /availableWidthRef\.current = Math\.max\(0, availableWidthRef\.current \+ \(w - prevWidth\)\)/);
  assert.match(msgRowsSrc, /import \{ onViewportMotionChange, viewportMoving \} from "@\/lib\/tabs\/canvas\/rail-motion"/);
  assert.match(msgRowsSrc, /if \(moving\(\)\)/);
  assert.match(msgRowsSrc, /onViewportMotionChange\(onMotion\)/);
});

test("useCompactEnvironmentRow & useCompactControlsRow read ResizeObserverEntry borderBoxSize without forcing row.clientWidth layouts", async () => {
  let envRow;
  let controlsRow;
  let envClientWidthReads = 0;
  let controlsClientWidthReads = 0;

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  const origGCS = globalThis.getComputedStyle;
  window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
    if (this.hasAttribute("data-r2-e-chip")) {
      const lvl = Number(this.parentElement?.dataset?.squeeze ?? 0);
      const right = [320, 260, 200][Math.min(lvl, 2)];
      return { left: 0, right, width: right, top: 0, bottom: 20, height: 20 };
    }
    if (this.hasAttribute("data-r2-c-chip")) {
      const tier = Number(this.parentElement?.dataset?.compactTier ?? 0);
      const width = [180, 150, 120, 95, 70, 40][Math.min(tier, 5)];
      return { left: 0, right: width, width, top: 0, bottom: 20, height: 20 };
    }
    if (this === envRow) return { left: 0, right: 400, width: 400, top: 0, bottom: 20, height: 20 };
    return origRect.call(this);
  };
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    columnGap: "8px", position: "static", paddingRight: "0",
  });

  function Host() {
    const eRef = useRef(null);
    const cRef = useRef(null);
    useCompactEnvironmentRow(eRef);
    useCompactControlsRow(cRef);
    return h(
      "div",
      null,
      h("div", { ref: (el) => { eRef.current = el; envRow = el; }, className: "r2-env" },
        h("span", { "data-r2-e-chip": "" }, "env"),
      ),
      h("div", { ref: (el) => { cRef.current = el; controlsRow = el; }, className: "r2-ctrl" },
        h("span", { "data-r2-c-chip": "" }, "left"),
        h("span", { "data-r2-c-chip": "" }, "right"),
      ),
    );
  }

  const triggerBorderBox = (target, inlineSize, blockSize = 32) => {
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(target)) {
        obs.callback(
          [{
            target,
            borderBoxSize: [{ inlineSize, blockSize }],
            contentRect: { width: inlineSize - 12, height: blockSize, left: 0, top: 0, right: inlineSize - 12, bottom: blockSize },
          }],
          obs,
        );
      }
    }
  };

  const view = await render(h(Host));
  try {
    envRow.scrollLeft = 0;
    Object.defineProperty(envRow, "clientWidth", {
      configurable: true,
      get() { envClientWidthReads += 1; return 400; },
    });
    Object.defineProperty(controlsRow, "clientWidth", {
      configurable: true,
      get() { controlsClientWidthReads += 1; return 420; },
    });

    // Complete initial measurement passes at rest.
    envRow.appendChild(document.createElement("i"));
    controlsRow.firstChild.className = "seed";
    await view.act(async () => { await wait(30); });

    // Force tierNeeds population on controls row once at rest so steady-state resize runs pure comparisons.
    triggerBorderBox(controlsRow, 220);
    await view.act(async () => { await wait(20); });

    envClientWidthReads = 0;
    controlsClientWidthReads = 0;

    // Sweep widths using borderBoxSize entries: zero clientWidth forced layout reads, exact transitions!
    for (const w of [350, 280, 220, 150, 275, 400]) {
      triggerBorderBox(envRow, w);
      triggerBorderBox(controlsRow, w);
    }
    assert.equal(envClientWidthReads, 0, "useCompactEnvironmentRow must read borderBoxSize[0].inlineSize with 0 row.clientWidth reads");
    assert.equal(controlsClientWidthReads, 0, "useCompactControlsRow must read borderBoxSize[0].inlineSize with 0 row.clientWidth reads");

    // Verify exact squeeze & tier state still updates from borderBoxSize entries.
    triggerBorderBox(envRow, 280);
    assert.equal(envRow.dataset.squeeze, "1");
    triggerBorderBox(envRow, 150);
    assert.equal(envRow.dataset.compact, "true");
    triggerBorderBox(controlsRow, 120);
    assert.equal(controlsRow.dataset.compact, "true");
    triggerBorderBox(controlsRow, 420);
    assert.equal(controlsRow.dataset.compact, undefined);
    assert.equal(envClientWidthReads, 0);
    assert.equal(controlsClientWidthReads, 0);
  } finally {
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
    await view.unmount();
  }
});

test("useComposerInputEffects publishes --main-composer-height from borderBoxSize with 0 offsetHeight reads mid-drag and gates fallback during railsMoving()", async () => {
  const token = Symbol("composer-height-r2");
  let chatViewEl;
  let areaEl;
  let offsetHeightReads = 0;
  let mockOffsetHeight = 140;

  function Host() {
    const textareaRef = useRef(null);
    const inputAreaRef = useComposerInputEffects({
      bound: null,
      input: "",
      focusTick: 0,
      textareaRef,
    });
    return h(
      "div",
      { id: "chatView", ref: (el) => { chatViewEl = el; } },
      h("div", {
        ref: (el) => { inputAreaRef.current = el; areaEl = el; },
        className: "inputArea",
      }),
    );
  }

  const triggerResize = (target, borderBlock) => {
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(target)) {
        const entry = borderBlock === undefined
          ? { target, contentRect: { width: 600, height: 116 } }
          : { target, borderBoxSize: [{ inlineSize: 600, blockSize: borderBlock }], contentRect: { width: 552, height: borderBlock - 24 } };
        obs.callback([entry], obs);
      }
    }
  };

  const origOffsetHeight = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetHeight");
  Object.defineProperty(window.HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    get() {
      if (this === areaEl) offsetHeightReads += 1;
      return this === areaEl ? mockOffsetHeight : 0;
    },
  });

  const view = await render(h(Host));
  try {
    assert.equal(chatViewEl.style.getPropertyValue("--main-composer-height"), "140px");
    offsetHeightReads = 0;

    let shrinks = 0;
    chatViewEl.addEventListener(COMPOSER_RESERVE_SHRINK_EVENT, () => { shrinks += 1; });

    // 1. Repeated width-only resizes with Chromium borderBoxSize: 0 offsetHeight forced reads!
    setRailSizing(token, true);
    for (let i = 0; i < 10; i += 1) triggerResize(areaEl, 140);
    assert.equal(offsetHeightReads, 0, "width-only resizes must not read element.offsetHeight");
    assert.equal(chatViewEl.style.getPropertyValue("--main-composer-height"), "140px");

    // 2. Real height change via borderBoxSize updates --main-composer-height & tuck shift with 0 offsetHeight reads.
    triggerResize(areaEl, 180);
    assert.equal(chatViewEl.style.getPropertyValue("--main-composer-height"), "180px");
    areaEl.style.setProperty(COMPOSER_TUCK_SHIFT_VAR, "28px");
    triggerResize(areaEl, 180);
    assert.equal(chatViewEl.style.getPropertyValue("--main-composer-height"), "152px");
    assert.equal(shrinks, 1, "shrinking reserve still fires COMPOSER_RESERVE_SHRINK_EVENT");
    assert.equal(offsetHeightReads, 0, "borderBoxSize path performs 0 offsetHeight reads");

    // 3. Fallback ResizeObserver without borderBoxSize defers offsetHeight read during railsMoving() and flushes on settle.
    areaEl.style.setProperty(COMPOSER_TUCK_SHIFT_VAR, "0px");
    mockOffsetHeight = 164;
    triggerResize(areaEl, undefined);
    assert.equal(offsetHeightReads, 0, "fallback observer must not read offsetHeight while railsMoving()");
    setRailSizing(token, false);
    assert.ok(offsetHeightReads > 0 && offsetHeightReads <= 2, "flushes cleanly after rail stops");
    assert.equal(chatViewEl.style.getPropertyValue("--main-composer-height"), "164px");
  } finally {
    setRailSizing(token, false);
    if (origOffsetHeight) Object.defineProperty(window.HTMLElement.prototype, "offsetHeight", origOffsetHeight);
    else delete window.HTMLElement.prototype.offsetHeight;
    await view.unmount();
  }
});

test("MessageRail skips scroll & resize forced layout reads during railsMoving()/canvasPanesMoving() and syncs once on settle", async () => {
  const token = Symbol("msg-rail-r2");
  const seeded = {};
  const order = [];
  for (const id of ["m1", "m2", "m3"]) {
    seeded[id] = { id, role: "user", content: `prompt ${id}` };
    seeded[`${id}_a`] = { id: `${id}_a`, role: "assistant", content: `reply ${id}`, status: "done" };
    order.push(id, `${id}_a`);
  }
  useSessionStore.setState({
    currentSessionId: "s-r2-msg-rail",
    rowsByView: { "s-r2-msg-rail": seeded },
    messageOrder: { "s-r2-msg-rail": order },
  });

  let areaEl;
  let containerEl;
  let areaScrollTop = 0;
  let areaScrollHeight = 1600;
  let areaLayoutReads = 0;

  function Host() {
    const areaRef = useRef(null);
    const containerRef = useRef(null);
    return h(
      "div",
      null,
      h(
        "div",
        { ref: (el) => { areaRef.current = el; areaEl = el; }, id: "r2ChatArea" },
        h(MessageRail, { sessionId: "s-r2-msg-rail", areaRef, containerRef }),
        h(
          "div",
          { ref: (el) => { containerRef.current = el; containerEl = el; }, id: "r2ChatMessages" },
          h("div", { "data-msg-id": "m1" }, "m1"),
          h("div", { "data-msg-id": "m2" }, "m2"),
          h("div", { "data-msg-id": "m3" }, "m3"),
        ),
      ),
      h("div", { className: "inputArea" }),
    );
  }

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  const view = await render(h(Host));
  try {
    Object.defineProperties(areaEl, {
      clientHeight: { configurable: true, get: () => { areaLayoutReads += 1; return 600; } },
      scrollHeight: { configurable: true, get: () => { areaLayoutReads += 1; return areaScrollHeight; } },
      scrollTop: { configurable: true, get: () => { areaLayoutReads += 1; return areaScrollTop; } },
    });
    window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
      if (this === areaEl || this.hasAttribute?.("data-msg-id")) areaLayoutReads += 1;
      if (this === areaEl) return { top: 0, bottom: 600, left: 0, right: 900, width: 900, height: 600 };
      const id = this.getAttribute?.("data-msg-id");
      if (id === "m1") return { top: 20 - areaScrollTop, bottom: 120 - areaScrollTop, left: 0, right: 800, width: 800, height: 100 };
      if (id === "m2") return { top: 500 - areaScrollTop, bottom: 600 - areaScrollTop, left: 0, right: 800, width: 800, height: 100 };
      if (id === "m3") return { top: 1000 - areaScrollTop, bottom: 1100 - areaScrollTop, left: 0, right: 800, width: 800, height: 100 };
      return origRect.call(this);
    };

    // Baseline scroll at rest highlights m1.
    await view.act(async () => {
      areaEl.dispatchEvent(new window.Event("scroll"));
      await wait(20);
    });
    let ticks = [...view.container.querySelectorAll(".msg-rail-dash")];
    assert.equal(ticks[0].classList.contains("active"), true);
    areaLayoutReads = 0;

    // 1. During railsMoving(), repeated width-reflow scroll events perform 0 layout reads.
    setRailTransitioning(token, true);
    areaScrollTop = 1000;
    for (let i = 0; i < 8; i += 1) {
      areaEl.dispatchEvent(new window.Event("scroll"));
    }
    await view.act(async () => { await wait(30); });
    assert.equal(areaLayoutReads, 0, "MessageRail performs 0 getBoundingClientRect/scrollHeight reads while railsMoving()");

    // 2. Settling runs 1 clean sync and updates the active tick to m3.
    await view.act(async () => {
      setRailTransitioning(token, false);
      await wait(25);
    });
    assert.ok(areaLayoutReads > 0, "MessageRail syncs once after rail motion settles");
    ticks = [...view.container.querySelectorAll(".msg-rail-dash")];
    assert.equal(ticks[2].classList.contains("active"), true, "active tick reflects settled scroll position");

    // 3. Same protection during canvasPanesMoving().
    areaLayoutReads = 0;
    setCanvasAnimating(true);
    areaScrollTop = 0;
    areaEl.dispatchEvent(new window.Event("scroll"));
    await view.act(async () => { await wait(25); });
    assert.equal(areaLayoutReads, 0, "MessageRail performs 0 layout reads while canvasPanesMoving()");
    await view.act(async () => {
      setCanvasAnimating(false);
      await wait(25);
    });
    ticks = [...view.container.querySelectorAll(".msg-rail-dash")];
    assert.equal(ticks[0].classList.contains("active"), true, "active tick syncs after canvas motion settles");
  } finally {
    setRailTransitioning(token, false);
    setCanvasAnimating(false);
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});

test("RecyclableRow performs zero offsetHeight reads on mount, shares one ResizeObserver with borderBoxSize, deduplicates onMeasured, and flushes dirty heights after paint", async () => {
  const token = Symbol("recyclable-row-perf");
  const sid = "s-recyclable-120hz";
  useSessionStore.setState({
    currentSessionId: sid,
    rowsByView: {
      [sid]: {
        r1: { id: "r1", role: "user", rowKind: "user", origin: "person", content: "one", status: "done", timestamp: 1 },
        r2: { id: "r2", role: "user", rowKind: "user", origin: "person", content: "two", status: "done", timestamp: 2 },
        r3: { id: "r3", role: "user", rowKind: "user", origin: "person", content: "three", status: "done", timestamp: 3 },
        r4: { id: "r4", role: "assistant", rowKind: "silent", content: "", status: "done", timestamp: 4 },
      },
    },
    messageOrder: { [sid]: ["r1", "r2", "r3", "r4"] },
  });

  let offsetHeightReads = 0;
  let mockSettledHeight = 148;
  let measuredCalls = 0;
  const onMeasured = () => { measuredCalls += 1; };

  const origOffsetHeight = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetHeight");
  Object.defineProperty(window.HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    get() {
      if (this.hasAttribute?.("data-msg-slot")) {
        offsetHeightReads += 1;
        return this.getAttribute("data-msg-slot") === "r4" ? 0 : mockSettledHeight;
      }
      return 0;
    },
  });

  function Host() {
    return h(
      "div",
      { className: "chat-area" },
      ["r1", "r2", "r3", "r4"].map((id) =>
        h(RecyclableRow, { key: id, id, chatKey: sid, live: true, onMeasured, sessionIdOverride: sid }),
      ),
    );
  }

  const observersBefore = new Set(resizeObservers.instances);
  const view = await render(h(Host));
  try {
    // 1. Mounting 4 live rows performs ZERO synchronous el.offsetHeight reads in useLayoutEffect.
    assert.equal(offsetHeightReads, 0, "RecyclableRow mount must not read el.offsetHeight inside useLayoutEffect");

    const slots = [...view.container.querySelectorAll("[data-msg-slot]")];
    assert.equal(slots.length, 4);
    const rowObservers = [...resizeObservers.instances].filter((o) => !observersBefore.has(o) && slots.some((s) => o.targets.has(s)));
    assert.equal(rowObservers.length, 1, "all RecyclableRow slots share a single ResizeObserver");
    for (const slot of slots) {
      assert.equal(rowObservers[0].targets.has(slot), true, "shared observer tracks every live slot");
    }

    // 2. Delivering borderBoxSize entries (including 0px silent/hidden row) reads 0 offsetHeight and deduplicates onMeasured to 1 call.
    rowObservers[0].callback(
      [
        { target: slots[0], borderBoxSize: [{ inlineSize: 700, blockSize: 96.4 }], contentRect: { width: 700, height: 96.4 } },
        { target: slots[1], borderBoxSize: [{ inlineSize: 700, blockSize: 120 }], contentRect: { width: 700, height: 120 } },
        { target: slots[2], borderBoxSize: [{ inlineSize: 700, blockSize: 84 }], contentRect: { width: 700, height: 84 } },
        { target: slots[3], borderBoxSize: [{ inlineSize: 0, blockSize: 0 }], contentRect: { width: 0, height: 0 } },
      ],
      rowObservers[0],
    );
    assert.equal(offsetHeightReads, 0, "borderBoxSize path (including 0px rows) performs 0 offsetHeight reads");
    assert.equal(getRowHeight(sid, "r1"), 96);
    assert.equal(getRowHeight(sid, "r2"), 120);
    assert.equal(getRowHeight(sid, "r3"), 84);
    assert.equal(getRowHeight(sid, "r4"), undefined);
    assert.equal(measuredCalls, 1, "onMeasured is deduplicated to a single call per ResizeObserver batch");

    // 3. During canvasPanesMoving() / railsMoving(), ResizeObserver ticks defer reads without mutating cache or calling offsetHeight.
    setCanvasDragFlag(true);
    rowObservers[0].callback(
      [
        { target: slots[0], borderBoxSize: [{ inlineSize: 480, blockSize: 148 }], contentRect: { width: 480, height: 148 } },
        { target: slots[1], borderBoxSize: [{ inlineSize: 480, blockSize: 148 }], contentRect: { width: 480, height: 148 } },
      ],
      rowObservers[0],
    );
    assert.equal(offsetHeightReads, 0, "zero offsetHeight reads during canvas drag");
    assert.equal(getRowHeight(sid, "r1"), 96, "height cache stays untouched mid-drag");

    // 4. Settling schedules a single post-paint flush (afterNextPaint) that reads dirty slots cleanly.
    setCanvasDragFlag(false);
    assert.equal(offsetHeightReads, 0, "flush is deferred post-paint via afterNextPaint, not synchronous inside motion-end");
    await wait(35);
    assert.equal(getRowHeight(sid, "r1"), 148, "dirty slot height updates after paint once drag settles");
    assert.equal(getRowHeight(sid, "r2"), 148);

    // 5. Same deferral guarantee during railsMoving().
    offsetHeightReads = 0;
    mockSettledHeight = 172;
    setRailTransitioning(token, true);
    rowObservers[0].callback(
      [{ target: slots[2], borderBoxSize: [{ inlineSize: 520, blockSize: 172 }], contentRect: { width: 520, height: 172 } }],
      rowObservers[0],
    );
    assert.equal(offsetHeightReads, 0);
    setRailTransitioning(token, false);
    await wait(35);
    assert.equal(getRowHeight(sid, "r3"), 172, "dirty slot height updates after rail motion settles");
  } finally {
    setCanvasDragFlag(false);
    setRailTransitioning(token, false);
    if (origOffsetHeight) Object.defineProperty(window.HTMLElement.prototype, "offsetHeight", origOffsetHeight);
    else delete window.HTMLElement.prototype.offsetHeight;
    await view.unmount();
  }
});

test("useHistoryWindow skips scrollHeight/anchor layout reads on scroll during railsMoving() and canvasPanesMoving() and syncs once on settle", async () => {
  const token = Symbol("history-window-motion");
  let areaEl;
  let layoutReads = 0;

  function Host() {
    const areaRef = useRef(null);
    useHistoryWindow("s-history-motion", true, areaRef, "s-history-motion");
    return h(
      "div",
      { id: "historyAreaTest", ref: (el) => { areaRef.current = el; areaEl = el; } },
      h("div", { "data-msg-slot": "h1" }, "row 1"),
      h("div", { "data-msg-slot": "h2" }, "row 2"),
    );
  }

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  const view = await render(h(Host));
  try {
    // Allow useHistoryWindow's async init to attach its scroll listener.
    await view.act(async () => { await wait(20); });

    Object.defineProperties(areaEl, {
      scrollHeight: { configurable: true, get: () => { layoutReads += 1; return 2000; } },
      scrollTop: { configurable: true, get: () => { layoutReads += 1; return 200; } },
      clientHeight: { configurable: true, get: () => { layoutReads += 1; return 600; } },
    });
    window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
      if (this === areaEl || this.hasAttribute?.("data-msg-slot")) layoutReads += 1;
      return { top: 0, bottom: 200, left: 0, right: 800, width: 800, height: 200 };
    };

    // 1. During canvasPanesMoving() (split-pane drag/animation), scroll events perform 0 layout reads.
    layoutReads = 0;
    setCanvasDragFlag(true);
    for (let i = 0; i < 6; i += 1) {
      areaEl.dispatchEvent(new window.Event("scroll"));
    }
    await view.act(async () => { await wait(30); });
    assert.equal(layoutReads, 0, "useHistoryWindow performs 0 scrollHeight/rect reads during canvasPanesMoving()");

    // Settling runs 1 clean anchor sync.
    setCanvasDragFlag(false);
    await view.act(async () => { await wait(30); });
    assert.ok(layoutReads > 0, "useHistoryWindow syncs anchor once after canvas motion settles");

    // 2. Same zero-read guarantee during railsMoving().
    layoutReads = 0;
    setRailTransitioning(token, true);
    for (let i = 0; i < 6; i += 1) {
      areaEl.dispatchEvent(new window.Event("scroll"));
    }
    await view.act(async () => { await wait(30); });
    assert.equal(layoutReads, 0, "useHistoryWindow performs 0 layout reads during railsMoving()");

    setRailTransitioning(token, false);
    await view.act(async () => { await wait(30); });
    assert.ok(layoutReads > 0, "useHistoryWindow syncs anchor once after rail motion settles");
  } finally {
    setCanvasDragFlag(false);
    setRailTransitioning(token, false);
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});

test("overlay scrollbars pause forced getBoundingClientRect reads during canvasPanesMoving() (including queued rAF) and flush cleanly on settle", async () => {
  const box = document.createElement("div");
  document.body.appendChild(box);
  let rectReads = 0;
  Object.defineProperties(box, {
    scrollHeight: { configurable: true, get: () => 1200 },
    clientHeight: { configurable: true, get: () => 300 },
    scrollWidth: { configurable: true, get: () => 400 },
    clientWidth: { configurable: true, get: () => 400 },
    scrollTop: { configurable: true, value: 0, writable: true },
  });
  box.getBoundingClientRect = () => {
    rectReads += 1;
    return { top: 0, left: 0, right: 400, bottom: 300, width: 400, height: 300 };
  };
  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    borderTopRightRadius: "0", borderBottomRightRadius: "0", zIndex: "auto", position: "static", display: "block",
  });

  const detach = attachOverlayScrollbar(box);
  try {
    // Let thumb become visible at rest.
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(30);
    rectReads = 0;

    // Queue a rAF via scroll, then enter canvas drag BEFORE that rAF fires: frame() must bail with 0 reads!
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    setCanvasDragFlag(true);
    for (let i = 0; i < 5; i += 1) {
      box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
      box.dispatchEvent(new window.Event("overlay-scrollbar:measure"));
    }
    await wait(35);
    assert.equal(rectReads, 0, "scrollbar performs 0 getBoundingClientRect reads during canvas drag (even if rAF was already queued)");

    // Transition into canvas animation before releasing drag: still 0 reads until BOTH end.
    setCanvasAnimating(true);
    setCanvasDragFlag(false);
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(35);
    assert.equal(rectReads, 0, "scrollbar stays paused while canvas animation is still active");

    // Once canvas motion finishes completely, scrollbar flushes a single settle measurement.
    setCanvasAnimating(false);
    await wait(160);
    assert.ok(rectReads > 0, "scrollbar flushes a settle measurement once canvas motion ends");
  } finally {
    setCanvasDragFlag(false);
    setCanvasAnimating(false);
    detach();
    box.remove();
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
  }
});

test("FileBreadcrumb reads width strictly from post-layout ResizeObserver, caches segment widths across paths, and performs zero DOM reads or rAF flushes on warm tab reveals", async () => {
  const segWidths = { Repo: 36, apps: 40, web: 36, components: 84, files: 44, "index.tsx": 68, docs: 36, "guide.md": 62 };
  let clientWidthReads = 0;
  let rectReads = 0;
  let rafCalls = 0;

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  const origClientWidth = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "clientWidth");
  const origRaf = globalThis.requestAnimationFrame;
  window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
    if (this.tagName === "SPAN" && Object.hasOwn(segWidths, this.textContent)) {
      rectReads += 1;
      const w = segWidths[this.textContent];
      return { left: 0, right: w, width: w, top: 0, bottom: 18, height: 18 };
    }
    return origRect.call(this);
  };
  Object.defineProperty(window.HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() {
      if (this.tagName === "NAV") clientWidthReads += 1;
      return 600;
    },
  });
  globalThis.requestAnimationFrame = window.requestAnimationFrame = (cb) => {
    rafCalls += 1;
    return origRaf(cb);
  };

  const fireEntry = (target, width) => {
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(target)) {
        obs.callback([{ target, contentRect: { width, height: 24, left: 0, top: 0, right: width, bottom: 24 } }], obs);
      }
    }
  };

  const view = await render(
    h(FileBreadcrumb, { root: "Repo", path: "apps/web/components/files/index.tsx", onLocate: () => {} }),
  );
  try {
    const nav = view.container.querySelector("nav");
    const measure = nav.querySelector('[aria-hidden="true"]');
    // 1. Mount itself performs ZERO DOM reads and schedules ZERO rAFs!
    assert.equal(clientWidthReads, 0, "mount never reads nav.clientWidth");
    assert.equal(rectReads, 0, "mount never reads getBoundingClientRect synchronously");
    assert.equal(rafCalls, 0, "FileBreadcrumb never schedules rAF layout reads");

    // 2. Post-layout ResizeObserver delivers container width -> 0 clientWidth reads, 0 rAFs, measures 6 segments once.
    await view.act(async () => { fireEntry(nav, 600); });
    assert.equal(clientWidthReads, 0, "FileBreadcrumb reads entry.contentRect.width instead of forcing nav.clientWidth");
    assert.equal(rectReads, 6, "segment widths measured exactly once for path A");
    assert.equal(rafCalls, 0, "zero rAF calls");
    assert.equal(view.container.querySelectorAll("nav button").length, 6, "all segments fit at 600px");

    // 3. Warm tab hide (width: 0) -> reveal (width: 600) cycles: ZERO clientWidth, ZERO getBoundingClientRect, ZERO rAF!
    clientWidthReads = 0;
    rectReads = 0;
    rafCalls = 0;
    for (let i = 0; i < 4; i += 1) {
      await view.act(async () => {
        fireEntry(nav, 0);
        fireEntry(nav, 600);
      });
    }
    assert.equal(clientWidthReads, 0, "hidden/warm-reveal cycles perform 0 nav.clientWidth reads");
    assert.equal(rectReads, 0, "hidden/warm-reveal cycles reuse cached segment widths with 0 getBoundingClientRect reads");
    assert.equal(rafCalls, 0, "warm reveals schedule 0 rAF layout flushes");

    // 4. Switch to path B (cold: measures once on post-layout measureRef observer), then switch back to path A (warm: ZERO reads!).
    await view.rerender(h(FileBreadcrumb, { root: "Repo", path: "docs/guide.md", onLocate: () => {} }));
    assert.equal(rectReads, 0, "path change defers measurement off commit onto post-layout ResizeObserver");
    await view.act(async () => { fireEntry(measure, 140); });
    assert.equal(rectReads, 3, "path B measured once post-layout (Repo, docs, guide.md)");
    assert.equal(clientWidthReads, 0, "path B reuses cached container width with 0 clientWidth reads");

    rectReads = 0;
    clientWidthReads = 0;
    rafCalls = 0;
    await view.rerender(h(FileBreadcrumb, { root: "Repo", path: "apps/web/components/files/index.tsx", onLocate: () => {} }));
    await view.rerender(h(FileBreadcrumb, { root: "Repo", path: "docs/guide.md", onLocate: () => {} }));
    await view.rerender(h(FileBreadcrumb, { root: "Repo", path: "apps/web/components/files/index.tsx", onLocate: () => {} }));
    assert.equal(clientWidthReads, 0, "warm multi-path tab switches perform 0 clientWidth reads");
    assert.equal(rectReads, 0, "warm multi-path tab switches reuse cached segment widths with 0 getBoundingClientRect reads");
    assert.equal(rafCalls, 0, "warm multi-path tab switches schedule 0 rAFs");

    // 5. Resizing to a narrower width recomputes truncation from cached segment widths with ZERO DOM reads!
    await view.act(async () => { fireEntry(nav, 240); });
    assert.equal(clientWidthReads, 0, "resize uses entry.contentRect.width with 0 clientWidth reads");
    assert.equal(rectReads, 0, "resize reuses cached segment widths with 0 getBoundingClientRect reads");
    assert.equal(rafCalls, 0, "resize schedules 0 rAFs");
    assert.ok(view.container.querySelector('button[aria-label="Parent folders"]'), "narrower width still collapses ancestors cleanly");
  } finally {
    globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    if (origClientWidth) Object.defineProperty(window.HTMLElement.prototype, "clientWidth", origClientWidth);
    else delete window.HTMLElement.prototype.clientWidth;
    await view.unmount();
  }
});

test("useChatAreaStick defers arrival/un-hide snap out of useLayoutEffect onto pre-paint ResizeObserver with zero commit-phase forced layout reads", async () => {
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

  let areaEl;
  let msgsEl;
  let layoutReads = 0;
  let scrollWrites = 0;
  let scrollHeight = 2400;
  let scrollTop = 0;

  function Host({ id, visible }) {
    const areaRef = useRef(null);
    const colRef = useRef(null);
    useChatAreaStick(id, "m_last", visible, { sessionId: id, areaRef, columnRef: colRef });
    return h(
      "div",
      {
        ref: (el) => {
          areaRef.current = el;
          areaEl = el;
          if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
            Object.defineProperties(el, {
              scrollHeight: { configurable: true, get: () => { layoutReads += 1; return scrollHeight; } },
              clientHeight: { configurable: true, get: () => { layoutReads += 1; return 600; } },
              clientWidth: { configurable: true, get: () => { layoutReads += 1; return 900; } },
              scrollTop: {
                configurable: true,
                get: () => scrollTop,
                set: (v) => { scrollWrites += 1; scrollTop = Math.max(0, Math.min(scrollHeight - 600, v)); },
              },
            });
          }
        },
      },
      h("div", { ref: (el) => { colRef.current = el; msgsEl = el; } }),
    );
  }

  const view = await render(h(Host, { id: "s-unhide-a", visible: true }));
  try {
    // 1. Initial mount commit performed ZERO synchronous scrollHeight/clientHeight reads inside useLayoutEffect!
    assert.equal(layoutReads, 0, "initial arrival defers snap off useLayoutEffect commit");
    assert.equal(scrollWrites, 0);
    assert.equal(frames.size, 1, "fallback rAF queued in case ResizeObserver does not fire");

    // Pre-paint ResizeObserver fires on clean layout, cancels fallback rAF, and snaps cleanly to bottom (2400 - 600 = 1800).
    setRect(areaEl, { width: 900, height: 600 });
    setRect(msgsEl, { width: 900, height: 2400 });
    await view.act(async () => { resizeObservers.trigger(msgsEl); });
    assert.equal(scrollTop, 1800, "pre-paint ResizeObserver lands chat cleanly at latest");
    assert.equal(frames.size, 0, "pre-paint ResizeObserver cancels redundant fallback rAF");

    // 2. Switching to a File tab (visible: false) and back (visible: true): ZERO forced layout reads in useLayoutEffect!
    await view.rerender(h(Host, { id: "s-unhide-a", visible: false }));
    layoutReads = 0;
    scrollWrites = 0;
    await view.rerender(h(Host, { id: "s-unhide-a", visible: true }));
    assert.equal(layoutReads, 0, "un-hiding chat tab performs 0 forced layout reads in useLayoutEffect");

    // If scrollTop was already preserved at 1800 when ResizeObserver fires, snapToLatest skips redundant scrollTop write!
    await view.act(async () => { resizeObservers.trigger(msgsEl); });
    assert.equal(scrollWrites, 0, "already-at-bottom scroller skips redundant scrollTop write on warm reveal");

    // If scrollTop was reset to 0 while hidden, fallback rAF still snaps cleanly to 1800 even without ResizeObserver.
    await view.rerender(h(Host, { id: "s-unhide-a", visible: false }));
    scrollTop = 0;
    layoutReads = 0;
    scrollWrites = 0;
    await view.rerender(h(Host, { id: "s-unhide-a", visible: true }));
    assert.equal(layoutReads, 0, "no synchronous layout read during commit");
    // Synthetic scroll events or 0px hidden ResizeObserver ticks before arrival snap fire 0 layout reads.
    areaEl.dispatchEvent(new window.Event("scroll"));
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(areaEl)) {
        obs.callback([{ target: areaEl, borderBoxSize: [{ inlineSize: 900, blockSize: 0 }], contentRect: { width: 900, height: 0 } }], obs);
      }
    }
    assert.equal(layoutReads, 0, "synthetic scroll and 0px hidden area ResizeObserver perform 0 layout reads before arrival snap");
    assert.equal(frames.size, 1);
    await view.act(async () => {
      for (const cb of [...frames.values()]) cb(performance.now());
      frames.clear();
    });
    assert.equal(scrollTop, 1800, "fallback rAF guarantees landing at latest when ResizeObserver does not fire");
    assert.equal(scrollWrites, 1);
  } finally {
    globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
    await view.unmount();
  }
});

test("overlay scrollbars skip hidden/0x0 panes, unchanged-size warm reveals, and hidden-thumb mutations, and defer hidden settlement post-paint", async () => {
  const pane = document.createElement("div");
  const box = document.createElement("div");
  pane.appendChild(box);
  document.body.appendChild(pane);

  let layoutReads = 0;
  Object.defineProperties(box, {
    scrollHeight: { configurable: true, get: () => { layoutReads += 1; return 1200; } },
    clientHeight: { configurable: true, get: () => { layoutReads += 1; return 300; } },
    scrollWidth: { configurable: true, get: () => { layoutReads += 1; return 400; } },
    clientWidth: { configurable: true, get: () => { layoutReads += 1; return 400; } },
    scrollTop: { configurable: true, value: 0, writable: true },
  });
  box.getBoundingClientRect = () => {
    layoutReads += 1;
    return { top: 0, left: 0, right: 400, bottom: 300, width: 400, height: 300 };
  };
  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    borderTopRightRadius: "0", borderBottomRightRadius: "0", zIndex: "auto", position: "static", display: "block",
  });

  const fireBoxResize = (width, height) => {
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(box)) {
        obs.callback([{ target: box, contentRect: { width, height, left: 0, top: 0, right: width, bottom: height } }], obs);
      }
    }
  };

  const detach = attachOverlayScrollbar(box);
  try {
    // Seed initial size and let a real scroll reveal the thumb at rest.
    fireBoxResize(400, 300);
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(25);
    const thumb = document.querySelector(".overlay-thumb");
    assert.ok(thumb?.classList.contains("visible"), "real scroll shows thumb");

    // 1. Hiding the pane via data-file-pane-hidden immediately hides thumb and blocks all layout reads.
    layoutReads = 0;
    pane.setAttribute("data-file-pane-hidden", "");
    fireBoxResize(400, 300);
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    box.dispatchEvent(new window.Event("overlay-scrollbar:measure"));
    box.appendChild(document.createElement("span"));
    await wait(160);
    assert.equal(layoutReads, 0, "hidden [data-file-pane-hidden] pane performs 0 scrollbar layout reads");
    assert.equal(thumb.classList.contains("visible"), false, "thumb hides immediately when pane hides");
    assert.equal(thumb.style.display, "none");

    // 2. Warm reveal at identical dimensions (400x300) performs 0 layout reads.
    pane.removeAttribute("data-file-pane-hidden");
    fireBoxResize(400, 300);
    await wait(160);
    assert.equal(layoutReads, 0, "unchanged-size warm tab reveal performs 0 layout reads");

    // 3. DOM mutations while thumb is hidden perform 0 layout reads.
    box.appendChild(document.createElement("div"));
    box.appendChild(document.createElement("div"));
    await wait(160);
    assert.equal(layoutReads, 0, "MutationObserver skips re-measuring while thumb is hidden");

    // 4. Hiding via content-visibility: hidden and revealing WITHOUT ResizeObserver still allows next scroll to show thumb.
    pane.style.contentVisibility = "hidden";
    fireBoxResize(400, 300);
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(25);
    assert.equal(layoutReads, 0, "content-visibility: hidden pane performs 0 layout reads");
    pane.style.contentVisibility = "";
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(25);
    assert.ok(layoutReads > 0 && thumb.classList.contains("visible"), "scroll immediately shows thumb after content-visibility reveal without ResizeObserver");

    // 5. 0x0 ResizeObserver entry hides thumb and blocks reads until non-zero size returns.
    layoutReads = 0;
    fireBoxResize(0, 0);
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    box.dispatchEvent(new window.Event("overlay-scrollbar:measure"));
    await wait(160);
    assert.equal(layoutReads, 0, "0x0 box performs 0 layout reads");
    assert.equal(thumb.style.display, "none");

    // 6. Hidden-thumb settlement defers post-paint (not synchronous on the first rAF tick).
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
      layoutReads = 0;
      fireBoxResize(460, 320); // real size change while thumb is hidden -> 120ms idleTimer -> afterNextPaint
      await wait(140);
      assert.equal(layoutReads, 0, "hidden settlement waits for rAF + post-paint before reading layout");
      assert.equal(frames.size, 1, "afterNextPaint queued one rAF");
      for (const cb of [...frames.values()]) cb(performance.now());
      frames.clear();
      assert.equal(layoutReads, 0, "first rAF tick schedules post-paint task instead of forcing pre-paint layout");
      await wait(10);
      assert.ok(layoutReads > 0, "post-paint task completes hidden-thumb placement cleanly");
    } finally {
      globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
    }
  } finally {
    detach();
    pane.remove();
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
  }
});

test("MessageRail defers mount/switch sync post-paint, skips hidden panes and bottom-parked rect reads, batches fit() before writes, and keeps ResizeObserver across chat switches", async () => {
  const makeSession = (sid, ids) => {
    const rows = {};
    const order = [];
    for (const id of ids) {
      rows[id] = { id, role: "user", content: `prompt ${id}` };
      rows[`${id}_a`] = { id: `${id}_a`, role: "assistant", content: `reply ${id}`, status: "done" };
      order.push(id, `${id}_a`);
    }
    return { rows, order };
  };
  const sA = makeSession("s-o3-a", ["a1", "a2", "a3"]);
  const sB = makeSession("s-o3-b", ["b1", "b2", "b3", "b4"]);
  useSessionStore.setState({
    currentSessionId: "s-o3-a",
    rowsByView: { "s-o3-a": sA.rows, "s-o3-b": sB.rows },
    messageOrder: { "s-o3-a": sA.order, "s-o3-b": sB.order },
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
  globalThis.cancelAnimationFrame = window.cancelAnimationFrame = (id) => {
    frames.delete(id);
  };

  let paneEl;
  let areaEl;
  let iaEl;
  let areaLayoutReads = 0;
  let rectReads = 0;
  const fitOps = [];
  let areaScrollTop = 1000;
  const areaScrollHeight = 1600;

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
    if (this === areaEl) {
      areaLayoutReads += 1;
      rectReads += 1;
      fitOps.push("read:areaRect");
      return { top: 40, bottom: 640, left: 0, right: 900, width: 900, height: 600 };
    }
    if (this === iaEl) {
      rectReads += 1;
      fitOps.push("read:iaRect");
      return { top: 540, bottom: 620, left: 0, right: 900, width: 900, height: 80 };
    }
    if (this.hasAttribute?.("data-msg-id")) {
      areaLayoutReads += 1;
      rectReads += 1;
      return { top: 100, bottom: 200, left: 0, right: 800, width: 800, height: 100 };
    }
    return origRect.call(this);
  };

  function Host({ sid }) {
    const areaRef = useRef(null);
    const containerRef = useRef(null);
    const ids = sid === "s-o3-a" ? ["a1", "a2", "a3"] : ["b1", "b2", "b3", "b4"];
    return h(
      "div",
      { className: "center-pane-chat", ref: (el) => { paneEl = el; } },
      h(
        "div",
        {
          id: "o3ChatArea",
          ref: (el) => {
            areaRef.current = el;
            areaEl = el;
            if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
              Object.defineProperties(el, {
                clientHeight: { configurable: true, get: () => { areaLayoutReads += 1; return 600; } },
                scrollHeight: { configurable: true, get: () => { areaLayoutReads += 1; return areaScrollHeight; } },
                scrollTop: { configurable: true, get: () => { areaLayoutReads += 1; return areaScrollTop; } },
              });
            }
          },
        },
        h(MessageRail, { sessionId: sid, areaRef, containerRef }),
        h(
          "div",
          { ref: (el) => { containerRef.current = el; }, id: "o3ChatMessages" },
          ids.map((id) => h("div", { key: id, "data-msg-id": id }, id)),
        ),
      ),
      h("div", { className: "inputArea", ref: (el) => { iaEl = el; } }),
    );
  }

  const observersBefore = new Set(resizeObservers.instances);
  const view = await render(h(Host, { sid: "s-o3-a" }));
  try {
    // 1. Initial mount performs ZERO synchronous layout/rect reads (deferred via afterNextPaint + post-layout ResizeObserver).
    assert.equal(areaLayoutReads, 0, "MessageRail mount performs 0 synchronous area layout reads");
    assert.equal(rectReads, 0, "MessageRail mount performs 0 synchronous getBoundingClientRect reads");
    const railObsA = [...resizeObservers.instances].filter((o) => !observersBefore.has(o) && o.targets.has(areaEl));
    assert.equal(railObsA.length, 1, "one ResizeObserver attached to area/ia/rail");

    // 2. Switching to another multi-message chat performs 0 synchronous layout reads and reuses the same ResizeObserver.
    await view.rerender(h(Host, { sid: "s-o3-b" }));
    assert.equal(areaLayoutReads, 0, "chat switch performs 0 synchronous layout reads");
    assert.equal(rectReads, 0, "chat switch performs 0 synchronous rect reads");
    const railObsB = [...resizeObservers.instances].filter((o) => !observersBefore.has(o) && o.targets.has(areaEl));
    assert.equal(railObsB.length, 1, "switching between multi-message chats preserves ResizeObserver");
    assert.equal(railObsB[0], railObsA[0], "exact same ResizeObserver instance is reused");

    // 3. While hidden via content-visibility: hidden, flushing afterNextPaint + ResizeObserver performs 0 layout reads.
    paneEl.style.contentVisibility = "hidden";
    await view.act(async () => {
      for (const cb of [...frames.values()]) cb(performance.now());
      frames.clear();
      await wait(10);
    });
    railObsB[0].callback([{ target: areaEl, contentRect: { width: 900, height: 600 } }], railObsB[0]);
    assert.equal(areaLayoutReads, 0, "hidden .center-pane-chat performs 0 layout reads");
    assert.equal(rectReads, 0, "hidden .center-pane-chat performs 0 rect reads");

    // 4. Reveal and re-trigger chat switch while bottom-parked (1000 + 600 >= 1600 - 4):
    //    highlights last message (b4) after paint with 0 getBoundingClientRect reads!
    paneEl.style.contentVisibility = "";
    await view.rerender(h(Host, { sid: "s-o3-a" }));
    await view.rerender(h(Host, { sid: "s-o3-b" }));
    assert.equal(areaLayoutReads, 0, "no synchronous reads before paint");
    await view.act(async () => {
      for (const cb of [...frames.values()]) cb(performance.now());
      frames.clear();
      await wait(10);
    });
    assert.equal(rectReads, 0, "bottom-parked post-paint sync skips area/message getBoundingClientRect");
    const ticks = [...view.container.querySelectorAll(".msg-rail-dash")];
    assert.equal(ticks[3].classList.contains("active"), true, "bottom-parked sync highlights last user message");

    // 5. fit() triggered by post-layout ResizeObserver reads all geometry BEFORE writing rail.style.maxHeight,
    //    and 0px hidden area ticks perform 0 reads.
    const railEl = view.container.querySelector(".msg-rail");
    Object.defineProperties(railEl, {
      scrollTop: { configurable: true, get: () => { fitOps.push("read:railScrollTop"); return 0; } },
      scrollHeight: { configurable: true, get: () => { fitOps.push("read:railScrollHeight"); return 600; } },
      clientHeight: { configurable: true, get: () => { fitOps.push("read:railClientHeight"); return 300; } },
    });
    const rawRailStyle = railEl.style;
    Object.defineProperty(railEl, "style", {
      configurable: true,
      value: new Proxy(rawRailStyle, {
        get: (t, k) => t[k],
        set: (t, k, v) => {
          if (k === "maxHeight") fitOps.push("write:maxHeight");
          t[k] = v;
          return true;
        },
      }),
    });

    fitOps.length = 0;
    railObsB[0].callback([{ target: areaEl, contentRect: { width: 900, height: 0 } }], railObsB[0]);
    assert.equal(fitOps.length, 0, "0px area ResizeObserver entry skips fit()");

    railObsB[0].callback([{ target: areaEl, contentRect: { width: 900, height: 600 } }], railObsB[0]);
    const writeIdx = fitOps.indexOf("write:maxHeight");
    assert.ok(writeIdx > 0, `fit() wrote maxHeight after geometry reads: ${fitOps.join(", ")}`);
    const lastReadIdx = Math.max(
      fitOps.lastIndexOf("read:areaRect"),
      fitOps.lastIndexOf("read:iaRect"),
      fitOps.lastIndexOf("read:railScrollTop"),
      fitOps.lastIndexOf("read:railScrollHeight"),
      fitOps.lastIndexOf("read:railClientHeight"),
    );
    assert.ok(writeIdx > lastReadIdx, `every geometry read must precede rail.style.maxHeight write: ${fitOps.join(", ")}`);
    assert.equal(railEl.classList.contains("fade-bottom"), true, "fade-bottom computed without post-write clientHeight read");
  } finally {
    globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});

test("useHistoryWindow defers startHistoryAutoload post-paint with 0 synchronous scrollTop/scrollHeight reads on chat switch", async () => {
  const { useSessionHistory } = await import("../../../lib/chat/history/session-history.ts");
  useSessionHistory.setState({
    pages: {
      "s-w3-a": { before: "cursor-a", after: null, head_id: "h1", generation: 1, loading: false, error: false },
      "s-w3-b": { before: "cursor-b", after: null, head_id: "h2", generation: 1, loading: false, error: false },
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
  globalThis.cancelAnimationFrame = window.cancelAnimationFrame = (id) => {
    frames.delete(id);
  };

  let layoutReads = 0;
  function Host({ sid }) {
    const areaRef = useRef(null);
    useHistoryWindow(sid, true, areaRef, sid);
    return h(
      "div",
      { className: "center-pane-chat" },
      h("div", {
        id: "w3HistoryArea",
        ref: (el) => {
          areaRef.current = el;
          if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
            Object.defineProperties(el, {
              scrollTop: { configurable: true, get: () => { layoutReads += 1; return 4000; } },
              scrollHeight: { configurable: true, get: () => { layoutReads += 1; return 8000; } },
              clientHeight: { configurable: true, get: () => { layoutReads += 1; return 600; } },
            });
          }
        },
      }),
    );
  }

  const view = await render(h(Host, { sid: "s-w3-a" }));
  try {
    // 1. Mount & rapid chat switches perform 0 synchronous scrollTop/scrollHeight reads!
    assert.equal(layoutReads, 0, "useHistoryWindow mount performs 0 synchronous scrollTop/scrollHeight reads");
    await view.rerender(h(Host, { sid: "s-w3-b" }));
    await view.rerender(h(Host, { sid: "s-w3-a" }));
    assert.equal(layoutReads, 0, "rapid chat switches before paint cancel stale starts with 0 layout reads");

    // 2. Flushing afterNextPaint attaches cleanly once layout is clean.
    for (const cb of [...frames.values()]) cb(performance.now());
    frames.clear();
    await wait(15);
    assert.ok(layoutReads > 0, "post-paint attach initializes history autoload cleanly");
  } finally {
    globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
    await view.unmount();
  }
});

test("scrollbar suppresses DOM-swap and warm-reveal scroll-clamp forced layouts, shows immediately on wheel input, and shares one rect + cached track insets across uncapped scroll frames", async () => {
  const outer = document.createElement("div");
  const box = document.createElement("div");
  outer.appendChild(box);
  document.body.appendChild(outer);

  let rectReads = 0;
  let styleReads = 0;
  Object.defineProperties(box, {
    scrollHeight: { configurable: true, get: () => 2400 },
    clientHeight: { configurable: true, get: () => 400 },
    scrollWidth: { configurable: true, get: () => 800 },
    clientWidth: { configurable: true, get: () => 400 },
    scrollTop: { configurable: true, value: 0, writable: true },
    scrollLeft: { configurable: true, value: 0, writable: true },
  });
  box.getBoundingClientRect = () => {
    rectReads += 1;
    return { top: 0, left: 0, right: 400, bottom: 400, width: 400, height: 400 };
  };
  outer.getBoundingClientRect = () => ({ top: 0, left: 0, right: 400, bottom: 400, width: 400, height: 400 });
  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = window.getComputedStyle = (node) => {
    if (node === outer) styleReads += 1;
    return { borderTopRightRadius: "10px", borderBottomRightRadius: "10px", zIndex: "auto", position: "static", display: "block" };
  };

  const fireBoxResize = (width, height) => {
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(box)) {
        obs.callback([{ target: box, contentRect: { width, height, left: 0, top: 0, right: width, bottom: height } }], obs);
      }
    }
  };

  const detach = attachOverlayScrollbar(box);
  try {
    // Wait past initial idle settlement so thumb is hidden.
    await wait(160);
    const thumb = document.querySelector(".overlay-thumb");
    assert.equal(thumb.classList.contains("visible"), false);

    // 1. DOM subtree swap (e.g. switching chat session) followed by synthetic scroll-clamp
    //    keeps thumb quiet and defers layout reads past the immediate rAF frame.
    rectReads = 0;
    box.appendChild(document.createElement("div"));
    await Promise.resolve(); // deliver MutationObserver microtask
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(25);
    assert.equal(rectReads, 0, "mutation-induced scroll clamp performs 0 immediate rAF layout reads");
    assert.equal(thumb.classList.contains("visible"), false, "synthetic clamp does not flash thumb");

    // 2. Real user wheel input immediately overrides mutation suppression, shares 1 getBoundingClientRect
    //    across both y & x axes, and caches ancestor track getComputedStyle across subsequent scroll frames.
    rectReads = 0;
    styleReads = 0;
    box.dispatchEvent(new window.Event("wheel", { bubbles: true }));
    box.scrollTop = 200;
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(25);
    assert.equal(thumb.classList.contains("visible"), true, "user wheel scroll shows thumb immediately");
    assert.equal(rectReads, 1, "both y and x axes share a single getBoundingClientRect() call per frame");
    const initialStyleReads = styleReads;
    assert.ok(initialStyleReads >= 1);

    rectReads = 0;
    styleReads = 0;
    for (const y of [320, 440, 560]) {
      box.scrollTop = y;
      box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
      await wait(15);
    }
    assert.equal(styleReads, 0, "active uncapped scroll frames reuse cached track border-radius insets with 0 getComputedStyle reads");
    assert.equal(rectReads, 3, "exactly 1 shared rect read per active scroll frame across both axes");

    // 3. Warm tab reveal (hidden -> ResizeObserver visible) suppresses immediate reveal scroll-clamp.
    outer.setAttribute("data-file-pane-hidden", "");
    fireBoxResize(400, 400);
    outer.removeAttribute("data-file-pane-hidden");
    fireBoxResize(400, 400);
    await wait(310); // expire prior userInputAt window
    rectReads = 0;
    // Hide and reveal again cleanly with fresh expired input window
    outer.setAttribute("data-file-pane-hidden", "");
    fireBoxResize(400, 400);
    outer.removeAttribute("data-file-pane-hidden");
    fireBoxResize(400, 400);
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(25);
    assert.equal(rectReads, 0, "warm-reveal synthetic scroll clamp stays quiet with 0 pre-paint layout reads");
  } finally {
    detach();
    outer.remove();
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
  }
});

test("ListWindow.turned(true) during railsSizing() performs 0 synchronous useLayoutEffect getBoundingClientRect reads and settles cleanly on post-layout ResizeObserver", async () => {
  const token = Symbol("list-window-turned-drag");
  let scrollerEl;
  let contentEl;
  let rectReads = 0;
  let measureCalls = 0;

  function Host({ windowed }) {
    const list = useListWindow(windowed);
    const [runRef, shown] = useRun(
      list,
      "data-conv-row",
      () => 10,
      () => {
        measureCalls += 1;
        return () => ({ from: 0, to: 10 });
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

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    rectReads += 1;
    if (this === scrollerEl) return { top: 0, bottom: 600, height: 600, left: 0, right: 280, width: 280 };
    return origRect.call(this);
  };

  // Start wide (windowed: false)
  const view = await render(h(Host, { windowed: false }));
  try {
    // Crossing wide -> narrow while actively dragging (railsSizing() === true):
    // turned(true) must NOT force synchronous getBoundingClientRect() inside useLayoutEffect!
    setRailSizing(token, true);
    rectReads = 0;
    measureCalls = 0;
    await view.rerender(h(Host, { windowed: true }));
    assert.equal(rectReads, 0, "ListWindow.turned(true) during railsSizing() performs 0 synchronous getBoundingClientRect reads in useLayoutEffect");
    assert.equal(measureCalls, 0, "defers run measurement until post-layout ResizeObserver");

    // Post-layout ResizeObserver fires on clean geometry -> settles immediately before paint!
    for (const obs of resizeObservers.instances) {
      if (obs.targets.has(scrollerEl)) {
        obs.callback([{ target: scrollerEl, contentRect: { width: 280, height: 600, left: 0, top: 0, right: 280, bottom: 600 } }], obs);
      }
    }
    assert.ok(measureCalls > 0, "post-layout ResizeObserver flushes deferred turned(true) settle before paint");
  } finally {
    setRailSizing(token, false);
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});
