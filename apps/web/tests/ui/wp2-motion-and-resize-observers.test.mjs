// Regression tests for Wave B2 WP-2:
// - useResizableRail zero-render window resize when shownWidth & floating breakpoint stay constant
// - moveDesktopWindowImmediate single-rAF flush (no double-rAF lag on lone-tab window drags)
// - Unified rail-motion.ts across all 7 migrated consumers (no duplicate window-resize.ts / 140ms timers)
// - BrowserMenu discrete responsive tier + borderBoxSize + viewportMoving() gating
// - BookmarkBar cached child widths + borderBoxSize + viewportMoving() gating
// - ContextBadge useLaidOut post-paint effect + hidden-ancestor / borderBoxSize zero-getClientRects path
// - ToastHost & ConnectionBanner viewportMoving() gating + post-paint settle
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../_support/dom.mjs";

const DROPDOWN = `
import { createElement as h } from "react";
const pass = ({ children }) => h("div", null, children);
export const DropdownMenu = pass;
export const DropdownMenuTrigger = ({ children }) => children;
export const DropdownMenuContent = ({ children }) => { globalThis.__menuContentRenders = (globalThis.__menuContentRenders ?? 0) + 1; return h("div", { role: "menu" }, children); };
export const DropdownMenuItem = ({ children, onSelect, disabled }) =>
  h("div", { role: "menuitem", "aria-disabled": disabled ? "true" : undefined, onClick: () => { if (!disabled) onSelect?.(); } }, children);
export const DropdownMenuSeparator = () => h("hr");
export const DropdownMenuSub = ({ children }) => h("div", { "data-submenu": "" }, children);
export const DropdownMenuSubTrigger = ({ children }) => h("div", { role: "menuitem" }, children);
export const DropdownMenuSubContent = ({ children }) => h("div", { role: "menu" }, children);
`;

installLoader({
  replace: {
    "/components/ui/dropdown-menu.tsx": DROPDOWN,
    "/components/center-tabs/strip/tab-favicon.tsx": "import { createElement as h } from 'react'; export const TabFavicon = () => h('i');",
    "/components/center-tabs/browser/toolbar/browser-chrome.tsx": "export const ToolbarTip = ({ children }) => children;",
  },
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/nav/use-app-router": "export const useAppRouter = () => ({ push() {}, replace() {} });",
    "@/lib/prefs/appearance/theme-pref": "export const activeThemeId = () => 'light'; export const isThemeId = () => false;",
    "@/components/solar-icons": "import { createElement as h } from 'react'; export const SolarIcon = ({ name }) => h('i', { 'data-glyph': name }); export const SOLAR_BODIES = {};",
  },
});

const window = installDom({
  html: '<!doctype html><html><head></head><body><div class="center-col"></div><div id="root"></div></body></html>',
});
globalThis.getComputedStyle = window.getComputedStyle = () => ({
  columnGap: "0px",
  getPropertyValue: () => "",
});
Object.defineProperty(document.documentElement, "clientWidth", { value: 1200, configurable: true });
globalThis.innerWidth = window.innerWidth = 1440;
globalThis.innerHeight = window.innerHeight = 900;
globalThis.WebSocket ??= { OPEN: 1 };

const { createElement: h } = await import("react");
const {
  WINDOW_RESIZE_SETTLE_MS,
  resetWindowResizeStateForTests,
  setRailTransitioning,
  viewportMoving,
  windowResizing,
} = await import("../../lib/tabs/canvas/rail-motion.ts");
const { setCanvasDragFlag } = await import("../../lib/tabs/canvas/canvas-motion.ts");
const { desktopBridge } = await import("../../lib/desktop/desktop-bridge.ts");
const { useResizableRail } = await import("../../components/layout/use-resizable-rail.ts");
const { BrowserMenu } = await import("../../components/center-tabs/browser/toolbar/browser-controls.tsx");
const { BookmarkBar } = await import("../../components/center-tabs/browser/bookmark-bar.tsx");
const bookmarks = await import("../../lib/tabs/browser/bookmarks.ts");
const { ToastHost } = await import("../../components/ui/toast-host.tsx");
const { TOAST_EVENT } = await import("../../lib/format-utils/toast.ts");
const { ConnectionBanner } = await import("../../components/ui/connection-banner.tsx");
const { ContextBadge } = await import("../../components/chat/badges/context-badge.tsx");
const { SessionScopeProvider, useSessionScope } = await import("../../lib/session-store/session-scope.tsx");
const { useSessionStore } = await import("../../lib/session-store/index.ts");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const readSrc = (rel) => readFileSync(new URL(`../../${rel}`, import.meta.url), "utf8");

afterEach(() => {
  resetWindowResizeStateForTests();
  setCanvasDragFlag(false);
  delete window.openprogramDesktop;
  globalThis.innerWidth = window.innerWidth = 1440;
  document.documentElement.removeAttribute("data-canvas-fullscreen");
});

test("motion consolidation: window-resize.ts is deleted and all 7 consumers share rail-motion.ts", () => {
  assert.equal(existsSync(new URL("../../lib/chat/history/window-resize.ts", import.meta.url)), false);
  const migrated = [
    "components/chat/messages/list/use-message-viewport.ts",
    "components/chat/messages/list/rows/message-rows.tsx",
    "lib/chat/markdown/written-parts.ts",
    "components/chat/messages/list/keep-place.tsx",
    "components/center-tabs/canvas/canvas-overview.tsx",
    "components/chat/pane/peer-session-pane.tsx",
    "components/chat/messages/attachments/file-card-previews.tsx",
  ];
  for (const rel of migrated) {
    const src = readSrc(rel);
    assert.doesNotMatch(src, /window-resize/, `${rel} must not import removed window-resize.ts`);
    assert.match(src, /viewportMoving\(\)/, `${rel} uses unified viewportMoving()`);
  }
  assert.doesNotMatch(readSrc("components/center-tabs/canvas/canvas-overview.tsx"), /setTimeout\([\s\S]*?140/);
  assert.doesNotMatch(readSrc("components/chat/pane/peer-session-pane.tsx"), /setTimeout\([\s\S]*?140/);
  assert.doesNotMatch(readSrc("components/chat/composer/controls/use-tucked-controls.ts"), /useLayoutEffect\(\(\) => \{\s*const box = boxRef\.current/);
  assert.doesNotMatch(readSrc("components/chat/badges/context-badge.tsx"), /useLayoutEffect/);
  assert.doesNotMatch(readSrc("components/ui/toast-host.tsx"), /useLayoutEffect/);
});

test("desktopBridge().moveWindowBy.immediate merges queued deltas and flushes in one synchronous IPC", async () => {
  const sent = [];
  window.openprogramDesktop = {
    windowId: "main",
    moveWindowBy: (dx, dy) => sent.push([dx, dy]),
  };
  const bridge = desktopBridge();
  bridge.moveWindowBy(12, 8);
  bridge.moveWindowBy(3, -2);
  assert.deepEqual(sent, [], "moveWindowBy stays rAF-coalesced");

  bridge.moveWindowBy.immediate(5, 4);
  assert.deepEqual(sent, [[20, 10]], "immediate flush combines queued deltas and sends once");

  await wait(20);
  assert.deepEqual(sent, [[20, 10]], "cancelled rAF never replays stale deltas");
});

test("useResizableRail causes 0 React re-renders during steady window resize, clamps immediately when needed, and syncs aria-valuemax on settle", async () => {
  window.innerWidth = 1440;
  let renders = 0;
  let railApi;

  function Host() {
    renders += 1;
    railApi = useResizableRail({
      open: true,
      minWidth: 200,
      maxWidth: 800,
      defaultWidth: 288,
      direction: 1,
      railId: "left",
      storageKey: "wp2-rail-test",
      maxWindowShare: 0.6,
    });
    return h("div", { style: railApi.style, ...railApi.shellProps });
  }

  const view = await render(h(Host));
  try {
    const baseRenders = renders;
    assert.equal(railApi.openWidth, 288);
    assert.equal(railApi.resizeHandleProps["aria-valuemax"], 800);

    // Steady resize across desktop widths where 288px never clamps and floating (>900) stays false -> 0 re-renders!
    for (const w of [1400, 1340, 1280, 1200, 1100]) {
      window.innerWidth = w;
      await view.act(() => { window.dispatchEvent(new window.Event("resize")); });
    }
    assert.equal(renders, baseRenders, "0 React re-renders while shownWidth and floating breakpoint are unchanged");
    assert.equal(windowResizing(), true);

    // Once resize settles, aria-valuemax syncs cleanly once for 1100px (floor(1100 * 0.6) = 660).
    await view.act(() => wait(WINDOW_RESIZE_SETTLE_MS + 40));
    assert.equal(windowResizing(), false);
    assert.equal(railApi.resizeHandleProps["aria-valuemax"], 660, "aria-valuemax syncs once post-paint on settle");
    assert.equal(renders, baseRenders + 1, "at most 1 post-settle sync render");

    // Crossing the 900px floating breakpoint updates immediately without waiting for settle!
    const beforeFloat = renders;
    window.innerWidth = 880;
    await view.act(() => { window.dispatchEvent(new window.Event("resize")); });
    assert.ok(renders > beforeFloat, "crossing <=900px floating breakpoint updates immediately");
    assert.equal(railApi.pace.easing, "cubic-bezier(0, 0, 0.2, 1)");
  } finally {
    await view.unmount();
  }
});

test("BrowserMenu uses discrete responsive tiers (0 intra-tier re-renders, 0 RO getBoundingClientRect) and defers during viewportMoving()", async () => {
  let rectReads = 0;
  const actions = { home() {}, forward() {}, openExternal() {} };

  function Host() {
    return h(
      "div",
      { className: "webPane" },
      h(BrowserMenu, { ownerId: "wp2-browser", actions }),
    );
  }

  globalThis.__menuContentRenders = 0;
  const beforeObs = new Set(resizeObservers.instances);
  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
    if (this.className === "webPane") {
      rectReads += 1;
      return { left: 0, top: 0, width: 1200, height: 600, right: 1200, bottom: 600 };
    }
    return origRect.call(this);
  };
  const view = await render(h(Host));
  try {
    const pane = view.container.firstElementChild;
    const ro = [...resizeObservers.instances].find((inst) => !beforeObs.has(inst));
    assert.ok(ro, "BrowserMenu attaches ResizeObserver to webPane");
    window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
      if (this === pane) rectReads += 1;
      return { left: 0, top: 0, width: 500, height: 600, right: 500, bottom: 600 };
    };
    const baseRenders = globalThis.__menuContentRenders;
    rectReads = 0;

    // Intra-tier wide pixels (1200 -> 900 -> 720): 0 re-renders and 0 getBoundingClientRect reads!
    for (const w of [1200, 960, 800, 720]) {
      await view.act(() => {
        ro.callback([{ target: pane, borderBoxSize: [{ inlineSize: w, blockSize: 600 }], contentRect: { width: w, height: 600 } }]);
      });
    }
    assert.equal(globalThis.__menuContentRenders, baseRenders, "0 re-renders across intra-tier width changes");
    assert.equal(rectReads, 0, "0 getBoundingClientRect forced layouts inside ResizeObserver");

    // Crossing into medium (<= 719) re-renders once and reveals Home in menu.
    await view.act(() => {
      ro.callback([{ target: pane, borderBoxSize: [{ inlineSize: 700, blockSize: 600 }], contentRect: { width: 700, height: 600 } }]);
    });
    assert.equal(globalThis.__menuContentRenders, baseRenders + 1);
    assert.match(view.container.textContent, /Home/);
    assert.doesNotMatch(view.container.textContent, /Forward/);

    // Mid-motion resize into narrow (<= 519) is deferred until viewport settles!
    const midMotionRenders = globalThis.__menuContentRenders;
    setCanvasDragFlag(true);
    await view.act(() => {
      ro.callback([{ target: pane, borderBoxSize: [{ inlineSize: 480, blockSize: 600 }], contentRect: { width: 480, height: 600 } }]);
    });
    assert.equal(globalThis.__menuContentRenders, midMotionRenders, "mid-motion ResizeObserver is deferred");
    setCanvasDragFlag(false);
    await view.act(() => wait(30));
    assert.match(view.container.textContent, /Forward/, "narrow tier commits cleanly on post-paint settle");
  } finally {
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});

test("BookmarkBar caches child widths across resizes, avoids offsetWidth storms, and gates on viewportMoving()", async () => {
  localStorage.setItem(bookmarks.BOOKMARKS_STORAGE_KEY, JSON.stringify({
    version: bookmarks.BOOKMARKS_VERSION,
    root: {
      kind: "folder",
      id: bookmarks.BOOKMARKS_ROOT_ID,
      title: "",
      children: [{
        kind: "folder",
        id: "bar",
        title: "Bookmarks bar",
        children: [
          { kind: "bookmark", id: "b1", title: "One", url: "https://one.test/" },
          { kind: "bookmark", id: "b2", title: "Two", url: "https://two.test/" },
          { kind: "bookmark", id: "b3", title: "Three", url: "https://three.test/" },
        ],
      }],
    },
  }));

  let offsetReads = 0;
  let itemOffsetWidth = 100;
  let containerClientWidth = 400;
  const origOffset = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetWidth");
  const origClient = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "clientWidth");
  Object.defineProperty(window.HTMLElement.prototype, "offsetWidth", {
    configurable: true,
    get() { offsetReads += 1; return itemOffsetWidth; },
  });
  Object.defineProperty(window.HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return containerClientWidth; },
  });

  // Hidden background tab mount (0px width / 0px items) must not poison cached widths!
  itemOffsetWidth = 0;
  containerClientWidth = 0;
  const hiddenBeforeObs = new Set(resizeObservers.instances);
  const hiddenView = await render(h(BookmarkBar, { ownerId: "wp2-bm-hidden", onNavigate() {} }));
  try {
    const hiddenRo = [...resizeObservers.instances].find((inst) => !hiddenBeforeObs.has(inst));
    assert.ok(hiddenRo, "hidden BookmarkBar attaches ResizeObserver");
    const hiddenContainer = [...hiddenRo.targets][0];
    assert.equal(hiddenView.container.querySelector('button[aria-label="Show hidden bookmarks"]'), null);

    // Tab becomes visible: real item widths (100px) & narrow container (250px) compute overflow cleanly!
    itemOffsetWidth = 100;
    containerClientWidth = 250;
    await hiddenView.act(() => {
      hiddenRo.callback([{ target: hiddenContainer, borderBoxSize: [{ inlineSize: 250, blockSize: 28 }], contentRect: { width: 250, height: 28 } }]);
    });
    assert.ok(hiddenView.container.querySelector('button[aria-label="Show hidden bookmarks"]'), "overflow activates after hidden-tab reveal");

    // Once real widths are cached, subsequent resizes still perform 0 offsetWidth reads.
    offsetReads = 0;
    await hiddenView.act(() => {
      hiddenRo.callback([{ target: hiddenContainer, borderBoxSize: [{ inlineSize: 400, blockSize: 28 }], contentRect: { width: 400, height: 28 } }]);
    });
    assert.equal(offsetReads, 0, "0 offsetWidth reads after hidden-tab reveal populates cache");
    assert.equal(hiddenView.container.querySelector('button[aria-label="Show hidden bookmarks"]'), null);
  } finally {
    await hiddenView.unmount();
  }

  itemOffsetWidth = 100;
  containerClientWidth = 400;
  const beforeObs = new Set(resizeObservers.instances);
  const view = await render(h(BookmarkBar, { ownerId: "wp2-bm", onNavigate() {} }));
  try {
    const ro = [...resizeObservers.instances].find((inst) => !beforeObs.has(inst));
    assert.ok(ro, "BookmarkBar observes container");
    const container = [...ro.targets][0];

    // After initial measure, subsequent resizes reuse cached child widths -> 0 offsetWidth reads!
    offsetReads = 0;
    await view.act(() => {
      ro.callback([{ target: container, borderBoxSize: [{ inlineSize: 250, blockSize: 28 }], contentRect: { width: 250, height: 28 } }]);
    });
    assert.equal(offsetReads, 0, "0 offsetWidth reads on subsequent resize");
    assert.ok(view.container.querySelector('button[aria-label="Show hidden bookmarks"]'), "overflow button appears at 250px");

    // During viewportMoving(), ResizeObserver defers and flushes on settle.
    const token = Symbol("bm-motion");
    setRailTransitioning(token, true);
    containerClientWidth = 500;
    await view.act(() => {
      ro.callback([{ target: container, borderBoxSize: [{ inlineSize: 500, blockSize: 28 }], contentRect: { width: 500, height: 28 } }]);
    });
    assert.ok(view.container.querySelector('button[aria-label="Show hidden bookmarks"]'), "deferred during rail motion");
    setRailTransitioning(token, false);
    await view.act(() => wait(30));
    assert.equal(view.container.querySelector('button[aria-label="Show hidden bookmarks"]'), null, "flushes on settle");
  } finally {
    if (origOffset) Object.defineProperty(window.HTMLElement.prototype, "offsetWidth", origOffset);
    else delete window.HTMLElement.prototype.offsetWidth;
    if (origClient) Object.defineProperty(window.HTMLElement.prototype, "clientWidth", origClient);
    else delete window.HTMLElement.prototype.clientWidth;
    await view.unmount();
  }
});

test("ContextBadge useLaidOut skips getClientRects for display:none ancestors and uses borderBoxSize in ResizeObserver", async () => {
  globalThis.fetch = async () => ({ json: async () => ({ total_used: 1, window: 10 }) });
  useSessionStore.setState({ currentSessionId: "cb-wp2", heads: {}, tokens: {}, contextWindow: {}, runningTasks: {} });

  let clientRectReads = 0;
  const origGetClientRects = window.Element.prototype.getClientRects;
  window.Element.prototype.getClientRects = function getClientRects() {
    clientRectReads += 1;
    return [{ left: 0, top: 0, width: 20, height: 20 }];
  };

  let openPanel;
  function Opener() {
    const setOpen = useSessionScope((s) => s.setContextPanelOpen);
    openPanel = () => setOpen(true);
    return null;
  }

  const beforeObs = new Set(resizeObservers.instances);
  const view = await render(
    h(
      "div",
      null,
      h("div", { className: "hidden-host", style: { display: "none" } },
        h(SessionScopeProvider, { sid: "cb-wp2" }, h(Opener), h(ContextBadge, { sessionId: "cb-wp2" }))),
    ),
  );
  try {
    clientRectReads = 0;
    await view.act(() => openPanel());
    assert.equal(clientRectReads, 0, "hidden ancestor returns false without forcing getClientRects()");

    const ro = [...resizeObservers.instances].find((inst) => !beforeObs.has(inst));
    assert.ok(ro, "useLaidOut attaches ResizeObserver");
    const ring = view.container.querySelector(".context-ring-badge");
    view.container.querySelector(".hidden-host").style.display = "";
    await view.act(() => {
      ro.callback([{ target: ring, borderBoxSize: [{ inlineSize: 20, blockSize: 20 }], contentRect: { width: 20, height: 20 } }]);
    });
    assert.equal(clientRectReads, 0, "borderBoxSize path in ResizeObserver performs 0 getClientRects() calls");
    assert.equal(ring.getAttribute("aria-expanded"), "true");
  } finally {
    window.Element.prototype.getClientRects = origGetClientRects;
    await view.unmount();
  }
});

test("ToastHost and ConnectionBanner defer resize placement reads during viewportMoving() and settle post-paint", async () => {
  const col = document.querySelector(".center-col");
  setRect(col, { left: 200, top: 40, width: 800, height: 700 });
  const origOffsetWidth = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetWidth");
  Object.defineProperty(window.HTMLElement.prototype, "offsetWidth", { configurable: true, get: () => 200 });

  const view = await render(
    h("div", null, h(ToastHost), h(ConnectionBanner, { graceMs: 15 })),
  );
  try {
    await view.act(async () => {
      window.dispatchEvent(new window.CustomEvent(TOAST_EVENT, { detail: { message: "Saved", duration: 60_000 } }));
      window.dispatchEvent(new window.CustomEvent("op:browser-connection", { detail: { connected: false } }));
      await wait(35);
    });
    const toastHost = document.querySelector("[data-toast-host]");
    const bannerHost = document.querySelector("[data-connection-banner]")?.parentElement;
    assert.ok(toastHost && bannerHost, "both ToastHost and ConnectionBanner are mounted");
    assert.equal(toastHost.style.left, "600px");
    assert.equal(bannerHost.style.left, "600px");

    let anchorRectReads = 0;
    let triggeringObserver = false;
    const origRect = window.HTMLElement.prototype.getBoundingClientRect;
    window.HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
      if (!triggeringObserver && this === col) anchorRectReads += 1;
      return origRect.call(this);
    };

    try {
      const token = Symbol("popup-motion");
      setRailTransitioning(token, true);
      assert.equal(viewportMoving(), true);
      setRect(col, { left: 100, top: 40, width: 600, height: 700 });
      anchorRectReads = 0;

      // ResizeObserver + window resize during motion must do 0 forced layout reads.
      await view.act(() => {
        triggeringObserver = true;
        resizeObservers.trigger(col);
        triggeringObserver = false;
        window.dispatchEvent(new window.Event("resize"));
      });
      assert.equal(anchorRectReads, 0, "0 anchor getBoundingClientRect reads during viewportMoving()");
      assert.equal(toastHost.style.left, "600px");
      assert.equal(bannerHost.style.left, "600px");

      // After both rail transition and window resize settle, both update post-paint to 100 + 600/2 = 400px!
      setRailTransitioning(token, false);
      await view.act(() => wait(WINDOW_RESIZE_SETTLE_MS + 40));
      assert.equal(viewportMoving(), false);
      assert.equal(toastHost.style.left, "400px", "ToastHost repositions cleanly after settle");
      assert.equal(bannerHost.style.left, "400px", "ConnectionBanner repositions cleanly after settle");
    } finally {
      window.HTMLElement.prototype.getBoundingClientRect = origRect;
    }
  } finally {
    if (origOffsetWidth) Object.defineProperty(window.HTMLElement.prototype, "offsetWidth", origOffsetWidth);
    else delete window.HTMLElement.prototype.offsetWidth;
    await view.unmount();
  }
});
