// Regression tests for Wave 4 Track C-C unified viewport motion gating:
// - windowResizing(), viewportMoving(), onViewportMotionChange(), onViewportMotionSettle()
// - post-paint release settle (0 synchronous layout reads inside l.onfinish / pointerup / transitionend)
// - rapid stop -> restart -> stop race safety (no dropped settle flushes)
// - downstream gating across MessageRail, useCompactControlsRow, useCompactEnvironmentRow,
//   useTuckBackdrop, overlay scrollbars, paneMotion/holdMeasureWhilePanesMove, center-body-size,
//   and center-tab-strip.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../../_support/dom.mjs";

installLoader();
const window = installDom();
const { createElement: h, useRef } = await import("react");

const {
  WINDOW_RESIZE_SETTLE_MS,
  windowResizing,
  viewportMoving,
  setRailTransitioning,
  onViewportMotionChange,
  onViewportMotionSettle,
} = await import("../../../lib/tabs/canvas/rail-motion.ts");
const { setCanvasAnimating, setCanvasDragFlag } = await import("../../../lib/tabs/canvas/canvas-motion.ts");
const { MessageRail } = await import("../../../components/chat/messages/navigation/message-rail.tsx");
const { useCompactControlsRow } = await import("../../../components/chat/composer/controls/use-compact-controls-row.ts");
const { useCompactEnvironmentRow } = await import("../../../components/chat/composer/environment-row/use-compact-environment-row.ts");
const { useTuckBackdrop } = await import("../../../components/chat/composer/controls/use-tuck-backdrop.ts");
const { attachOverlayScrollbar, initOverlayScrollbars } = await import("../../../lib/runtime-bridge/dom/scrollbar.ts");
const { holdMeasureWhilePanesMove, paneMotion } = await import("../../../components/chat/composer/input/hold-measure.ts");
const { setCenterBodySize, useCenterBodySize, watchCenterBodySize } = await import("../../../lib/tabs/canvas/center-body-size.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { COMPOSER_TUCK_SHIFT_EVENT } = await import("../../../lib/chat/history/chat-scroll.ts");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test("viewportMoving unifies rails, canvas, and window resize; onViewportMotionSettle runs post-paint and survives stop->restart->stop", async () => {
  const token = Symbol("unified-motion");
  const changes = [];
  let settles = 0;
  const offChange = onViewportMotionChange((moving) => changes.push(moving));
  const offSettle = onViewportMotionSettle(() => { settles += 1; });

  try {
    assert.equal(windowResizing(), false);
    assert.equal(viewportMoving(), false);

    // 1. Overlapping rail + canvas + window resize only emit a single [true, false].
    window.dispatchEvent(new window.Event("resize"));
    assert.equal(windowResizing(), true);
    assert.equal(viewportMoving(), true);
    setRailTransitioning(token, true);
    setCanvasAnimating(true);
    assert.deepEqual(changes, [true], "overlapping sources emit true once");

    setRailTransitioning(token, false);
    assert.equal(viewportMoving(), true, "still moving while canvas and window resize remain active");
    setCanvasAnimating(false);
    assert.equal(viewportMoving(), true, "still moving while window resize debounce is active");
    assert.equal(settles, 0);

    await wait(WINDOW_RESIZE_SETTLE_MS + 40);
    assert.equal(windowResizing(), false);
    assert.equal(viewportMoving(), false);
    assert.deepEqual(changes, [true, false]);
    assert.equal(settles, 1, "one post-paint settle after all sources finish");

    // 2. Rapid stop -> restart -> stop cancels the first settle and fires once after final stop.
    settles = 0;
    setCanvasDragFlag(true);
    setCanvasDragFlag(false);
    assert.equal(settles, 0, "settle never fires synchronously on drag release");
    setCanvasDragFlag(true);
    await wait(25);
    assert.equal(settles, 0, "restarted motion cancels pending settle");
    setCanvasDragFlag(false);
    assert.equal(settles, 0, "still 0 synchronously on final release");
    await wait(25);
    assert.equal(settles, 1, "fires once post-paint after final release");
  } finally {
    setRailTransitioning(token, false);
    setCanvasAnimating(false);
    setCanvasDragFlag(false);
    offChange();
    offSettle();
  }
});

test("MessageRail.fit() defers layout reads during canvas/window motion and runs post-paint (0 synchronous reads on l.onfinish release)", async () => {
  const sid = "s-viewport-msg-rail";
  useSessionStore.setState({
    currentSessionId: sid,
    rowsByView: {
      [sid]: {
        u1: { id: "u1", role: "user", content: "first" },
        a1: { id: "a1", role: "assistant", content: "reply1", status: "done" },
        u2: { id: "u2", role: "user", content: "second" },
        a2: { id: "a2", role: "assistant", content: "reply2", status: "done" },
      },
    },
    messageOrder: { [sid]: ["u1", "a1", "u2", "a2"] },
  });

  let areaEl;
  let containerEl;
  let iaEl;
  let fitRectReads = 0;
  let triggeringObserver = false;
  let areaHeight = 600;
  let iaTop = 520;

  function Host() {
    const areaRef = useRef(null);
    const containerRef = useRef(null);
    return h(
      "div",
      null,
      h(
        "div",
        { ref: (el) => { areaRef.current = el; areaEl = el; }, id: "vpChatArea" },
        h(MessageRail, { sessionId: sid, areaRef, containerRef }),
        h(
          "div",
          { ref: (el) => { containerRef.current = el; containerEl = el; }, id: "vpChatMsgs" },
          h("div", { "data-msg-id": "u1" }, "u1"),
          h("div", { "data-msg-id": "u2" }, "u2"),
        ),
      ),
      h("div", { ref: (el) => { iaEl = el; }, className: "inputArea" }),
    );
  }

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  const view = await render(h(Host));
  try {
    const railEl = view.container.querySelector(".msg-rail");
    Object.defineProperties(areaEl, {
      clientHeight: { configurable: true, get: () => areaHeight },
      scrollHeight: { configurable: true, get: () => 1200 },
      scrollTop: { configurable: true, get: () => 0 },
    });
    window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
      if (!triggeringObserver && (this === areaEl || this === iaEl)) fitRectReads += 1;
      if (this === areaEl) return { top: 0, bottom: areaHeight, left: 0, right: 900, width: 900, height: areaHeight };
      if (this === iaEl) return { top: iaTop, bottom: areaHeight, left: 0, right: 900, width: 900, height: areaHeight - iaTop };
      return origRect.call(this);
    };

    // Wait for initial mount post-paint to finish.
    await view.act(async () => { await wait(25); });
    fitRectReads = 0;

    // Simulate fullscreen glide (C4a): height changes while canvasPanesMoving() is true.
    setCanvasAnimating(true);
    areaHeight = 900;
    iaTop = 780;
    setRect(areaEl, { width: 1200, height: areaHeight });
    setRect(iaEl, { width: 1200, height: 120 });
    triggeringObserver = true;
    resizeObservers.trigger(areaEl);
    resizeObservers.trigger(iaEl);
    triggeringObserver = false;
    assert.equal(fitRectReads, 0, "0 layout reads while canvas fullscreen glide is active");

    // Release frame (l.onfinish): 0 synchronous layout reads!
    setCanvasAnimating(false);
    assert.equal(fitRectReads, 0, "0 synchronous getBoundingClientRect reads inside setCanvasAnimating(false)");

    // Rapid restart before paint cancels settle without losing fitDirty!
    setCanvasAnimating(true);
    await view.act(async () => { await wait(20); });
    assert.equal(fitRectReads, 0, "still 0 reads while motion resumed before paint");

    // Final release -> post-paint flush runs fit() once cleanly.
    setCanvasAnimating(false);
    assert.equal(fitRectReads, 0, "still 0 reads synchronously on final release");
    await view.act(async () => { await wait(25); });
    assert.ok(fitRectReads > 0, "fit() flushes cleanly post-paint");
    assert.equal(railEl.style.maxHeight, "726px", "rail maxHeight reflects settled viewport geometry");
  } finally {
    setCanvasAnimating(false);
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});

test("useCompactControlsRow and useCompactEnvironmentRow defer DOM cloning/measuring during canvas motion and window resize, flushing post-paint", async () => {
  let controlsRow;
  let envRow;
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
    if (this.hasAttribute("data-vp-c-chip")) return { left: 0, right: 180, width: 180, top: 0, bottom: 20, height: 20 };
    if (this.hasAttribute("data-vp-e-chip")) {
      if (this.parentElement?.dataset?.measuring) envMeasureSawAttr += 1;
      return { left: 0, right: 260, width: 260, top: 0, bottom: 20, height: 20 };
    }
    if (this === envRow) return { left: 0, right: 200, width: 200, top: 0, bottom: 20, height: 20 };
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
      h("div", { ref: (el) => { cRef.current = el; controlsRow = el; }, className: "vp-c" },
        h("span", { "data-vp-c-chip": "" }, "a"),
        h("span", { "data-vp-c-chip": "" }, "b"),
      ),
      h("div", { ref: (el) => { eRef.current = el; envRow = el; }, className: "vp-e" },
        h("span", { "data-vp-e-chip": "" }, "p"),
        h("span", { "data-vp-e-chip": "" }, "w"),
      ),
    );
  }

  // Mount during canvas split transition (C2).
  setCanvasAnimating(true);
  const view = await render(h(Host));
  try {
    Object.defineProperty(controlsRow, "clientWidth", { configurable: true, get: () => 200 });
    Object.defineProperty(envRow, "clientWidth", { configurable: true, get: () => 200 });
    resizeObservers.trigger(controlsRow);
    resizeObservers.trigger(envRow);
    await wait(25);
    assert.equal(clones, 0, "0 DOM clones during canvasPanesMoving()");
    assert.equal(envMeasureSawAttr, 0, "0 data-measuring loops during canvasPanesMoving()");

    // Transition seamlessly into window resize (C1): still 0 clones/measures.
    window.dispatchEvent(new window.Event("resize"));
    setCanvasAnimating(false);
    resizeObservers.trigger(controlsRow);
    resizeObservers.trigger(envRow);
    assert.equal(clones, 0, "0 synchronous clones on canvas release while window resizes");
    assert.equal(envMeasureSawAttr, 0, "0 synchronous env measures on canvas release while window resizes");

    await view.act(async () => { await wait(WINDOW_RESIZE_SETTLE_MS + 40); });
    assert.ok(clones > 0, "controls row measures cleanly post-paint once viewport settles");
    assert.ok(envMeasureSawAttr > 0, "environment row measures cleanly post-paint once viewport settles");
    assert.equal(controlsRow.dataset.compact, "true");
    assert.equal(envRow.dataset.compact, "true");
  } finally {
    setCanvasAnimating(false);
    window.HTMLElement.prototype.cloneNode = origClone;
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
    await view.unmount();
  }
});

test("useTuckBackdrop defers offsetTop/offsetHeight reads during viewportMoving() and flushes post-paint", async () => {
  let offsetReads = 0;
  let boxTop = 52;
  const listeners = new Set();
  const store = {
    state: { tucked: true, covering: true },
    get: () => store.state,
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    toggle() {},
    settle() {},
  };

  const origTop = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetTop");
  const origHeight = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetHeight");
  Object.defineProperty(window.HTMLElement.prototype, "offsetTop", {
    configurable: true,
    get() {
      if (this.hasAttribute?.("data-vp-tuck-el")) offsetReads += 1;
      return this.hasAttribute?.("data-vp-tuck-box") ? boxTop : Number(this.getAttribute?.("data-top") ?? 0);
    },
  });
  Object.defineProperty(window.HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    get() {
      if (this.hasAttribute?.("data-vp-tuck-el")) offsetReads += 1;
      return Number(this.getAttribute?.("data-height") ?? 0);
    },
  });

  function Area() {
    const areaRef = useRef(null);
    useTuckBackdrop(areaRef, store, true);
    return h(
      "div",
      { ref: areaRef, "data-vp-area": "" },
      h("div", { "data-vp-tuck-el": "", "data-height": 0 }),
      h("div", { "data-vp-tuck-el": "", "data-tuck-side": "above", "data-top": 12, "data-height": 40 }),
      h("div", { "data-vp-tuck-el": "", "data-vp-tuck-box": "", "data-height": 52 }),
    );
  }

  const view = await render(h(Area));
  try {
    const area = view.container.querySelector("[data-vp-area]");
    const box = view.container.querySelector("[data-vp-tuck-box]");
    assert.equal(area.style.getPropertyValue("--composer-tuck-shift"), "28px");

    let events = 0;
    area.addEventListener(COMPOSER_TUCK_SHIFT_EVENT, () => { events += 1; });
    offsetReads = 0;

    setCanvasDragFlag(true);
    boxTop = 64;
    resizeObservers.trigger(box);
    assert.equal(offsetReads, 0, "0 offsetTop/offsetHeight reads while canvas drags");
    assert.equal(events, 0);

    setCanvasDragFlag(false);
    assert.equal(offsetReads, 0, "0 synchronous offset reads on drag release");

    await view.act(async () => { await wait(25); });
    assert.ok(offsetReads > 0, "recomputes tuck shift post-paint");
    assert.equal(area.style.getPropertyValue("--composer-tuck-shift"), "40px");
    assert.equal(events, 1);
  } finally {
    setCanvasDragFlag(false);
    if (origTop) Object.defineProperty(window.HTMLElement.prototype, "offsetTop", origTop);
    else delete window.HTMLElement.prototype.offsetTop;
    if (origHeight) Object.defineProperty(window.HTMLElement.prototype, "offsetHeight", origHeight);
    else delete window.HTMLElement.prototype.offsetHeight;
    await view.unmount();
  }
});

test("overlay scrollbars, paneMotion, watchCenterBodySize, and center-tab-strip gate on windowResizing() / viewportMoving()", async () => {
  initOverlayScrollbars();
  const box = document.createElement("div");
  document.body.appendChild(box);
  let rectReads = 0;
  let measureDispatches = 0;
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
  box.addEventListener("overlay-scrollbar:measure", () => { measureDispatches += 1; });
  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    borderTopRightRadius: "0", borderBottomRightRadius: "0", zIndex: "auto", position: "static", display: "block",
  });

  const detach = attachOverlayScrollbar(box);

  // paneMotion + holdMeasureWhilePanesMove
  let editorMeasures = 0;
  const fakeView = { requestMeasure() { editorMeasures += 1; } };
  const stopHold = holdMeasureWhilePanesMove(fakeView, paneMotion);

  // center-body-size
  const bodyHost = document.createElement("div");
  const bodyEl = document.createElement("div");
  bodyHost.appendChild(bodyEl);
  document.body.appendChild(bodyHost);
  setCenterBodySize(1300, 800);
  const stopBody = watchCenterBodySize(bodyEl);
  let bodyNotifies = 0;
  const unsubBody = useCenterBodySize.subscribe(() => { bodyNotifies += 1; });

  try {
    // Seed visible scrollbar thumb.
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
    await wait(30);
    rectReads = 0;
    measureDispatches = 0;
    editorMeasures = 0;
    bodyNotifies = 0;

    // Burst of window resize events (C1): zero scrollbar forced reads, zero editor measures, zero body churn.
    for (const w of [1260, 1220, 1180, 1140]) {
      window.dispatchEvent(new window.Event("resize"));
      box.dispatchEvent(new window.Event("scroll", { bubbles: true }));
      fakeView.requestMeasure();
      setRect(bodyEl, { width: w, height: 800 });
      resizeObservers.trigger(bodyEl);
    }
    await wait(30);
    assert.equal(windowResizing(), true);
    assert.equal(rectReads, 0, "scrollbar does 0 getBoundingClientRect reads during windowResizing()");
    assert.equal(measureDispatches, 0, "window resize handler does not dispatch overlay-scrollbar:measure mid-resize");
    assert.equal(editorMeasures, 0, "paneMotion holds CodeMirror requestMeasure during windowResizing()");
    assert.equal(bodyNotifies, 0, "watchCenterBodySize batches single-pane notifications during windowResizing()");

    // After window resize settles, every observer flushes cleanly once.
    await wait(WINDOW_RESIZE_SETTLE_MS + 60);
    assert.equal(windowResizing(), false);
    assert.equal(useCenterBodySize.getState().width, 1140);
    assert.equal(bodyNotifies, 1);
    assert.equal(editorMeasures, 1);
    assert.equal(measureDispatches, 1);
    assert.ok(rectReads > 0);

    // Static check: center-tab-strip.tsx gates on viewportMoving() + onViewportMotionSettle.
    const tabStripSrc = readFileSync(new URL("../../../components/center-tabs/strip/center-tab-strip.tsx", import.meta.url), "utf8");
    assert.match(tabStripSrc, /import \{ onViewportMotionSettle, viewportMoving \} from "@\/lib\/tabs\/canvas\/rail-motion"/);
    assert.match(tabStripSrc, /if \(viewportMoving\(\)\)/);
    assert.match(tabStripSrc, /onViewportMotionSettle\(/);
  } finally {
    unsubBody();
    stopBody();
    stopHold();
    detach();
    box.remove();
    bodyHost.remove();
    if (origGCS) globalThis.getComputedStyle = window.getComputedStyle = origGCS;
    else delete globalThis.getComputedStyle;
  }
});
