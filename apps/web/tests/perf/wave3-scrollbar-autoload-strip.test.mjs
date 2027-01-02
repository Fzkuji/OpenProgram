// Wave 3-D empirical CDP regression tests (#378 #2, #3, #4):
//   1. scrollbar.ts: active scroll measures post-paint (afterNextPaint), 0 pre-paint
//      rAF forced-layout reads, single scrollHeight/clientHeight read per axis,
//      and MutationObserver coalescing while thumb transform/visibility stay exact.
//   2. history-autoload.ts: uses viewportMoving() + onViewportMotionSettle() +
//      afterNextPaint(check), performing 0 layout reads synchronously or in
//      pre-paint rAF during rail/canvas/window motion or scroll.
//   3. canvas-controls.tsx: defers divider aria-valuenow writes out of live
//      drag frames (0 mid-drag writes) and syncs once on pointerup.
//   4. center-tab-strip.tsx: caches fixed chrome overhead so rail toggles and
//      onViewportMotionSettle perform 0 getComputedStyle() forced style recalcs
//      while still updating live tab density/overflow accurately.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const webRoot = join(dirname(fileURLToPath(import.meta.url)), "../..");
const readWeb = (rel) => readFileSync(join(webRoot, rel), "utf8");

installLoader({
  replace: {
    "/components/center-tabs/browser/toolbar/page-navigation.tsx": "export const PageNavigation = () => null;",
    "/components/center-tabs/strip/to-main-button.tsx": "export const ToMainButton = () => null;",
    "/components/center-tabs/strip/window-pin.tsx": "export const WindowPin = () => null;",
    "/components/center-tabs/strip/main-menu.tsx": "export const MainMenu = () => null;",
    "/components/layout/phone-drawer-button.tsx": "export const PhoneDrawerButton = () => null;",
    "/components/layout/phone-title-menu.tsx": "export const PhoneTitleMenu = () => null;",
    "/components/center-tabs/strip/tab-list-menu.tsx": "export const TabListMenu = () => null;",
    "/components/center-tabs/tab-actions/tab-context-menu.tsx": "export const TabContextMenu = () => null;",
    "/components/center-tabs/canvas/split-view-picker.tsx": "export const SplitViewPicker = () => null;",
    "/components/center-tabs/tab-actions/use-tab-lifecycle.ts": [
      "import { useCenterTabs } from '@/lib/tabs/center-tabs-store';",
      "export function useTabLifecycle() {",
      "  const tabs = useCenterTabs((s) => s.tabs);",
      "  return { tabs, enteringIds: new Set(), closingIds: new Set(), suppressedClickRef: { current: false }, onTabClickFromPointer: () => {}, onOpenNewTab: () => {}, onOpenOverview: () => {}, onTabClose: () => {}, onTabsClose: () => {}, finishClose: () => {} };",
      "}",
    ].join("\n"),
    "/components/center-tabs/tab-actions/use-tab-pointer-drag.ts":
      "export function useTabPointerDrag() { return { resourceDropError: null, draggedIds: new Set(), dropMarker: null, dragWidth: 0, detaching: false, onTabPointerDown: () => {}, clearDragState: () => {}, cancelDrag: () => {}, teardownPointerDrag: () => {} }; }",
    "/components/center-tabs/tab-actions/use-tab-menu.ts":
      "export function useTabMenu() { return { tabMenu: null, setTabMenu: () => {}, splitPickerTabId: null, splitPickerHost: null, setSplitPickerTabId: () => {}, openTabMenu: () => {}, returnFocusToMenuInvoker: () => {}, canMoveToNewWindow: false, canMoveMenuTab: () => false, moveMenuTab: () => {}, closeMenuTab: () => {}, closableTabsAround: () => [], closeMenuTabs: () => {}, canOpenSplitPicker: false, openSplitPicker: () => {}, removeMenuTabFromGroup: () => {}, moveMenuTabToNewWindow: () => {} }; }",
    "/components/center-tabs/tab-actions/use-tab-drop-actions.ts":
      "export function useTabDropActions() { return { targetBeforeId: () => null, applyDrop: () => {} }; }",
    "/components/center-tabs/strip/tab-items.tsx": [
      "import { createElement as h } from 'react';",
      "export const labelOf = (tab) => tab.title || tab.id;",
      "export const PaneDragLabel = () => null;",
      "export const TabItem = ({ tab }) => h('div', { 'data-tab-item': tab.id, role: 'tab', 'data-tab-id': tab.id }, tab.title || tab.id);",
      "export const CompoundTabItem = ({ group }) => h('div', { 'data-compound-item': group.id }, group.id);",
    ].join("\n"),
    "/components/center-tabs/canvas/canvas-tiling-drawer.tsx": "export const CanvasTilingDrawer = () => null;",
    "/components/center-tabs/canvas/pane-drag-label.tsx": "export const PaneDragLabel = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { attachOverlayScrollbar } = await import("../../lib/runtime-bridge/dom/scrollbar.ts");
const { startHistoryAutoload } = await import("../../lib/chat/history/history-autoload.ts");
const { setRailTransitioning, setRailSizing } = await import("../../lib/tabs/canvas/rail-motion.ts");
const { setCanvasAnimating } = await import("../../lib/tabs/canvas/canvas-motion.ts");
const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");
const { setCenterBodySize } = await import("../../lib/tabs/canvas/center-body-size.ts");
const { CanvasControls } = await import("../../components/center-tabs/canvas/canvas-controls.tsx");
const { CenterTabStrip } = await import("../../components/center-tabs/strip/center-tab-strip.tsx");

function installManualRaf() {
  const origRaf = globalThis.requestAnimationFrame;
  const origCancel = globalThis.cancelAnimationFrame;
  const queue = new Map();
  let nextId = 1;
  globalThis.requestAnimationFrame = window.requestAnimationFrame = (cb) => {
    const id = nextId++;
    queue.set(id, cb);
    return id;
  };
  globalThis.cancelAnimationFrame = window.cancelAnimationFrame = (id) => {
    queue.delete(id);
  };
  return {
    flush() {
      const due = [...queue.values()];
      queue.clear();
      for (const cb of due) cb(performance.now());
    },
    restore() {
      globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
    },
  };
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test("scrollbar.ts measures active scrolls post-paint (0 pre-paint rAF reads) and reads scrollHeight/clientHeight once per axis", async () => {
  const raf = installManualRaf();
  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    borderTopRightRadius: "0",
    borderBottomRightRadius: "0",
    zIndex: "auto",
    position: "static",
    display: "block",
  });
  window.innerWidth = 1000;

  const box = document.createElement("div");
  document.body.appendChild(box);
  let scrollHeightReads = 0;
  let clientHeightReads = 0;
  let rectReads = 0;
  let scrollTopVal = 0;
  Object.defineProperties(box, {
    scrollHeight: { configurable: true, get: () => { scrollHeightReads += 1; return 2000; } },
    clientHeight: { configurable: true, get: () => { clientHeightReads += 1; return 400; } },
    scrollWidth: { configurable: true, get: () => 300 },
    clientWidth: { configurable: true, get: () => 300 },
    scrollTop: { configurable: true, get: () => scrollTopVal, set: (v) => { scrollTopVal = v; } },
  });
  box.getBoundingClientRect = () => {
    rectReads += 1;
    return { top: 0, left: 0, right: 300, bottom: 400, width: 300, height: 400 };
  };

  const detach = attachOverlayScrollbar(box);
  try {
    // User wheel + scroll inside a virtualized scroller (like @pierre/trees).
    scrollHeightReads = 0;
    clientHeightReads = 0;
    rectReads = 0;
    box.dispatchEvent(new window.Event("wheel", { bubbles: true }));
    scrollTopVal = 400;
    box.dispatchEvent(new window.Event("scroll", { bubbles: true }));

    // Neither synchronous scroll nor pre-paint rAF may force Shadow DOM layout.
    assert.equal(scrollHeightReads, 0, "0 synchronous scrollHeight reads in scroll listener");
    assert.equal(rectReads, 0, "0 synchronous rect reads in scroll listener");
    raf.flush();
    assert.equal(scrollHeightReads, 0, "0 pre-paint rAF scrollHeight reads (deferred to post-paint task)");
    assert.equal(clientHeightReads, 0, "0 pre-paint rAF clientHeight reads");
    assert.equal(rectReads, 0, "0 pre-paint rAF getBoundingClientRect reads");

    // Post-paint task runs cleanly on a clean layout tree and reads each metric ONCE.
    await wait(15);
    assert.equal(scrollHeightReads, 1, "scrollHeight read once per vertical pass (not 3x)");
    assert.equal(clientHeightReads, 1, "clientHeight read once per vertical pass (not 3x)");
    assert.equal(rectReads, 1, "getBoundingClientRect read once");
    const thumb = document.querySelector(".overlay-thumb");
    assert.ok(thumb?.classList.contains("visible"), "overlay thumb reveals accurately");
    assert.equal(thumb?.style.transform, "translate(-702px, 80px) scaleY(2.5)");
  } finally {
    detach();
    box.remove();
    raf.restore();
    globalThis.getComputedStyle = window.getComputedStyle = origGCS;
  }
});

test("history-autoload.ts uses viewportMoving + onViewportMotionSettle + afterNextPaint with 0 pre-paint rAF reads", async () => {
  const src = readWeb("lib/chat/history/history-autoload.ts");
  assert.match(src, /afterNextPaint/);
  assert.match(src, /onViewportMotionSettle/);
  assert.match(src, /viewportMoving/);
  assert.doesNotMatch(src, /onRailMotionChange|onCanvasMotionChange/);

  const raf = installManualRaf();
  const token = Symbol("wave3d-autoload");
  const area = document.createElement("div");
  document.body.appendChild(area);
  let reads = 0;
  let scrollTopVal = 4000;
  Object.defineProperties(area, {
    scrollTop: { configurable: true, get: () => { reads += 1; return scrollTopVal; }, set: (v) => { scrollTopVal = v; } },
    scrollHeight: { configurable: true, get: () => { reads += 1; return 8000; } },
    clientHeight: { configurable: true, get: () => { reads += 1; return 500; } },
  });

  const loads = [];
  const stop = startHistoryAutoload(area, {
    read: () => ({ before: "older", after: null, head_id: "h", generation: 1, loading: false, error: false }),
    subscribe: () => () => {},
    load: (dir) => { loads.push(dir); return Promise.resolve(); },
  });
  try {
    // Drain initial scheduled check.
    raf.flush();
    await wait(15);
    reads = 0;
    loads.length = 0;

    // During rail motion: 0 reads.
    setRailTransitioning(token, true);
    scrollTopVal = 50;
    area.dispatchEvent(new window.Event("scroll"));
    raf.flush();
    await wait(15);
    assert.equal(reads, 0, "0 layout reads while viewportMoving() is true");

    // End rail motion: pre-paint rAF still performs 0 reads (waits for post-paint settle).
    setRailTransitioning(token, false);
    assert.equal(reads, 0, "0 synchronous reads when rail transition clears");
    raf.flush();
    assert.equal(reads, 0, "0 pre-paint rAF reads on motion settle");

    // Post-paint task runs one clean check and loads older history.
    await wait(15);
    assert.ok(reads > 0, "post-paint settle runs history check cleanly");
    assert.deepEqual(loads, ["older"]);

    // Same for canvas motion.
    reads = 0;
    setCanvasAnimating(true);
    area.dispatchEvent(new window.Event("scroll"));
    setCanvasAnimating(false);
    raf.flush();
    assert.equal(reads, 0, "0 pre-paint rAF reads after canvas motion");
    await wait(15);
    assert.ok(reads > 0, "flushes cleanly post-paint after canvas motion");
  } finally {
    setRailTransitioning(token, false);
    setCanvasAnimating(false);
    stop();
    area.remove();
    raf.restore();
  }
});

test("CanvasControls defers divider aria-valuenow writes during live drag and syncs once on pointerup", async () => {
  const raf = installManualRaf();
  setCenterBodySize(1200, 800);
  const split = {
    kind: "split",
    id: "split-1",
    dir: "row",
    sizes: [0.5, 0.5],
    children: [
      { kind: "pane", id: "pane-a", content: "tab-a" },
      { kind: "pane", id: "pane-b", content: "tab-b" },
    ],
  };
  const layout = { root: split, zoomedPaneId: null };
  useCenterTabs.setState({
    tabs: [
      { id: "tab-a", kind: "session", sessionId: "sa", title: "A" },
      { id: "tab-b", kind: "session", sessionId: "sb", title: "B" },
    ],
    activeId: "tab-a",
    groups: [{ id: "g1", memberIds: ["tab-a", "tab-b"], visibleIds: ["tab-a", "tab-b"], focusedId: "tab-a", canvas: layout }],
  });

  const view = await render(h("div", { "data-canvas-root": "true" },
    h("div", { "data-center-tab-id": "tab-a" }),
    h("div", { "data-center-tab-id": "tab-b" }),
    h(CanvasControls, { layout, targetId: "tab-a" }),
  ));
  try {
    const divider = view.container.querySelector("[data-canvas-divider]");
    assert.ok(divider);
    let ariaWrites = 0;
    const origSetAttr = divider.setAttribute.bind(divider);
    divider.setAttribute = (name, value) => {
      if (name === "aria-valuenow") ariaWrites += 1;
      return origSetAttr(name, value);
    };

    const pd = new window.Event("pointerdown", { bubbles: true, cancelable: true });
    Object.assign(pd, { button: 0, clientX: 600, clientY: 400 });
    await view.act(() => { divider.dispatchEvent(pd); });

    for (let step = 1; step <= 10; step++) {
      const pm = new window.Event("pointermove", { bubbles: true });
      Object.assign(pm, { buttons: 1, clientX: 600 + step * 15, clientY: 400 });
      await view.act(() => {
        window.dispatchEvent(pm);
        raf.flush();
      });
    }
    assert.equal(ariaWrites, 0, "0 aria-valuenow DOM attribute writes across 10 live drag frames");

    const pu = new window.Event("pointerup", { bubbles: true });
    await view.act(() => { window.dispatchEvent(pu); });
    assert.equal(ariaWrites, 1, "aria-valuenow written once on drag end");
    assert.ok(Number(divider.getAttribute("aria-valuenow")) > 50, "final aria-valuenow reflects new split ratio");
    await view.act(() => { raf.flush(); });
  } finally {
    await view.unmount();
    raf.restore();
  }
});

test("CenterTabStrip caches fixed overhead and performs 0 getComputedStyle calls across rail toggles and settle", async () => {
  const origRO = globalThis.ResizeObserver;
  const origGCS = globalThis.getComputedStyle;
  const observers = [];
  globalThis.ResizeObserver = window.ResizeObserver = class {
    constructor(cb) { this.cb = cb; this.targets = new Set(); observers.push(this); }
    observe(el) { this.targets.add(el); }
    disconnect() { this.targets.clear(); }
  };

  let stripWidth = 1000;
  let gcsCalls = 0;
  const padLeft = 8;
  const padRight = 10;
  globalThis.getComputedStyle = window.getComputedStyle = () => {
    gcsCalls += 1;
    return {
      paddingLeft: `${padLeft}px`,
      paddingRight: `${padRight}px`,
      columnGap: "8px",
      gap: "8px",
      position: "static",
      display: "flex",
    };
  };

  const tabs = Array.from({ length: 8 }, (_, i) => ({
    id: `t-${i}`, kind: "session", sessionId: `s-${i}`, title: `Tab ${i}`,
  }));
  useCenterTabs.setState({ tabs, activeId: "t-0", groups: [] });

  const view = await render(h(CenterTabStrip));
  const token = Symbol("wave3d-strip-rail");
  try {
    const strip = view.container.querySelector("[data-center-tab-strip]");
    const flow = strip.querySelector('[role="tablist"]');
    assert.ok(strip && flow);

    Object.defineProperty(strip, "clientWidth", { configurable: true, get: () => stripWidth });
    for (const child of Array.from(strip.children)) {
      if (child !== flow) {
        child.getBoundingClientRect = () => ({ width: 32, height: 32, top: 0, left: 0, right: 32, bottom: 32 });
      }
    }

    // ResizeObserver delivers content-box width (clientWidth - padLeft - padRight).
    const triggerStripResize = (clientW) => {
      stripWidth = clientW;
      const contentW = clientW - padLeft - padRight;
      for (const obs of observers) {
        if (obs.targets.has(strip)) {
          obs.cb([{ target: strip, contentRect: { width: contentW, height: 40 } }], obs);
        }
      }
    };

    // Initial post-mount resize primes fixedOverheadRef once.
    triggerStripResize(1000);
    assert.ok(gcsCalls > 0, "initial measurement establishes fixed chrome overhead");
    assert.equal(flow.getAttribute("data-tab-density"), "compact");

    // Verify 0px padding drift right on the compact->normal threshold!
    // Visible non-flow siblings in test stub: plusBtn + overviewBtn + dragAnnouncement = 3 * (32 + 8) = 120px overhead.
    // For 8 tabs, normal density needs availableWidth >= 8 * 108 + 7 * 8 = 920px.
    // Exact clientWidth = 920 + 120 + (8 + 10) = 1058px -> contentRect.width = 1040px.
    // Double-subtracting 18px padding would yield 902px (< 920 -> stays "compact"); exact 0px drift yields 920px ("normal")!
    gcsCalls = 0;
    triggerStripResize(1058);
    assert.equal(gcsCalls, 0, "width-only resize at rest uses cached content-box overhead with 0 getComputedStyle reads");
    assert.equal(flow.getAttribute("data-tab-density"), "normal", "exact 0px padding drift switches to normal at exact threshold 1058px (available=920px)");
    triggerStripResize(1057);
    assert.equal(flow.getAttribute("data-tab-density"), "compact", "1px below threshold (available=919px) stays compact");

    // Perform 3 rail toggle + settle cycles (narrowing to icon density & back to normal).
    gcsCalls = 0;
    for (const targetW of [420, 1200, 420]) {
      setRailTransitioning(token, true);
      triggerStripResize(targetW);
      assert.equal(gcsCalls, 0, `0 getComputedStyle reads during rail toggle to ${targetW}px`);
      setRailTransitioning(token, false);
      await wait(30);
      assert.equal(gcsCalls, 0, `0 getComputedStyle reads on onViewportMotionSettle at ${targetW}px`);
    }
    assert.equal(flow.getAttribute("data-tab-density"), "icon", "live density still updated accurately to icon mode at 420px");

    // Drag back wide -> returns to normal density with 0 getComputedStyle reads.
    setRailSizing(token, true);
    triggerStripResize(1058);
    setRailSizing(token, false);
    await wait(30);
    assert.equal(gcsCalls, 0, "0 getComputedStyle reads across rail drag + settle");
    assert.equal(flow.getAttribute("data-tab-density"), "normal", "live density returns accurately to normal at exact 1058px threshold");
  } finally {
    setRailTransitioning(token, false);
    setRailSizing(token, false);
    await view.unmount();
    globalThis.ResizeObserver = window.ResizeObserver = origRO;
    globalThis.getComputedStyle = window.getComputedStyle = origGCS;
  }
});
