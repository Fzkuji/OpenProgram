// Regression tests for 120Hz sidebar DOM, virtualization, and compositor
// implementation optimizations (preserving 100% identical animation timing,
// curves, triggers, and visual output):
// 1. useNavLinksReturn + NavScrollSnapshot: zero scrollTop reads after `.collapsed`
//    DOM mutation on Frame 0.
// 2. RailSummary + RailRunningLogo: single cached DPR-aware <canvas> strip per
//    running machine instead of 120–330 inline SVG primitives, zero `inert` toggle.
// 3. ListWindow coalescing (N runs reshaping in 1 commit = 1 settle pass) +
//    wide-mode masonry & squares virtualization with exact spacer geometry.
// 4. Lazy-mounted ConvRow/ProjectMenu popups, WAAPI StatusMarker (zero Framer
//    Motion per row), zero layoutScroll/navScrolled state in Sidebar, and
//    startTransition-wrapped session opening.
// 5. GPU-composited .title-fade (zero @property mask animation), transform-based
//    remote machine shift in ProjectGroupHeader, and zero :has() in sidebar.module.css.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render, setRect } from "../../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const read = (rel) => readFileSync(join(web, rel), "utf8");

let dropdownMounts = 0;
let convMenuMounts = 0;

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/ui/dropdown-menu": `
      import { createElement as h, useEffect } from "react";
      export const DropdownMenu = ({ open, children }) => {
        globalThis.__sidebarPerfCounters.dropdownRenders += 1;
        useEffect(() => {
          globalThis.__sidebarPerfCounters.dropdownMounts += 1;
          return () => { globalThis.__sidebarPerfCounters.dropdownMounts -= 1; };
        }, []);
        return h("div", { "data-mock-dropdown": open ? "open" : "closed" }, children);
      };
      export const DropdownMenuTrigger = ({ children }) => children;
      export const DropdownMenuContent = ({ children }) => h("div", { role: "menu" }, children);
      export const DropdownMenuItem = ({ children, onSelect }) => h("button", { type: "button", onClick: () => onSelect?.() }, children);
      export const DropdownMenuSeparator = () => h("hr");
      export const DropdownMenuSub = ({ children }) => children;
      export const DropdownMenuSubTrigger = ({ children }) => h("span", null, children);
      export const DropdownMenuSubContent = ({ children }) => children;
    `,
    "@/components/ui/active-pill": `
      import { createContext, createElement as h } from "react";
      export const ActivePillLayout = createContext("shared");
      export const ActivePill = ({ children }) => h("span", { "data-active-pill": "" }, children);
      export const HoverTrack = () => null;
    `,
    "@/components/channels/channel-logo": "export const ChannelLogo = () => null;",
    "@/lib/channels/channel-brands": "export const channelBrand = (c) => c || '';",
    "@/components/chat/top-bar/chips/model-mark": "export const AgentMark = () => null;",
    "@/lib/models/harnesses": "export const agentName = () => null;",
    "@/components/ui/spinner": `
      import { createElement as h } from "react";
      export const Spinner = (props) => h("span", { ...props, "data-spinner": "" });
    `,
    "@/components/projects/project-icon": "export const ProjectIcon = () => null;",
    "@/components/files/open-in-editor": "export const EditorDropdownItem = () => null;",
  },
  replace: {
    "/components/sidebar/sessions/conv-menu.tsx": `
      import { createElement as h, useEffect } from "react";
      export const ConvMenu = () => {
        useEffect(() => {
          globalThis.__sidebarPerfCounters.convMenuMounts += 1;
          return () => { globalThis.__sidebarPerfCounters.convMenuMounts -= 1; };
        }, []);
        return h("div", { role: "menu", "data-conv-menu": "" });
      };
      export const BulkConvMenu = () => h("div", { role: "menu", "data-bulk-conv-menu": "" });
    `,
    "/components/sidebar/sessions/row-machine.tsx": "export const RowMachine = () => null;",
    "/components/sidebar/sessions/running-glow.tsx": "export const RunningGlow = () => null;",
    "/components/sidebar/projects/project-editor.tsx": "export const ProjectEditor = () => null;",
    "/components/sidebar/projects/project-operation-dialog.tsx": "export const ProjectOperationDialog = () => null;",
    "/components/animated-icons/index.tsx": `
      import { createElement as h, forwardRef } from "react";
      const Icon = forwardRef((_p, _r) => h("i"));
      export const BellIcon = Icon;
    `,
  },
});

const window = installDom({ pathname: "/chat" });
globalThis.__sidebarPerfCounters = { dropdownRenders: 0, dropdownMounts: 0, convMenuMounts: 0 };

const { createElement: h, useRef, useState } = await import("react");
const { NavScrollSnapshot, useNavLinksReturn } = await import("../../../components/sidebar/use-nav-links-return.ts");
const {
  canRenderCanvas2D,
  RailRunningLogo,
  resetRailRunningLogoCache,
  stripGeometry,
} = await import("../../../components/sidebar/rail-running-logo.tsx");
const { setRailTransitioning } = await import("../../../lib/tabs/canvas/rail-motion.ts");
const { RailSummary } = await import("../../../components/sidebar/rail-summary.tsx");
const { useListWindow, useRun } = await import("../../../components/sidebar/sessions/list-window.ts");
const {
  computeColumnWindow,
  computeGridRowWindow,
  resetWideScrollerTracker,
  WIDE_OVERSCAN_PX,
} = await import("../../../components/sidebar/sessions/wide-window.ts");
const { ProjectRun } = await import("../../../components/sidebar/sessions/project-group.tsx");
const { ListContext } = await import("../../../components/sidebar/sessions/list-context.ts");
const { startListAt } = await import("../../../components/sidebar/use-wide-list.ts");
const { ConvRow } = await import("../../../components/sidebar/sessions/conv-item.tsx");
const { ProjectMenu } = await import("../../../components/sidebar/projects/project-menu.tsx");
const { StatusMarker } = await import("../../../components/sidebar/sessions/status-marker.tsx");
const { useMachines } = await import("../../../lib/machines/store.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");

test("Item 1: NavScrollSnapshot + useNavLinksReturn reads scrollTop only BEFORE .collapsed mutates DOM (0 post-mutation reads)", async () => {
  let scrollerEl;
  let linksEl;
  let shellEl;
  let setState;
  let currentScroll = 420;
  let readsAfterCollapsed = 0;

  function Harness() {
    const [state, setS] = useState({ open: true, settled: false });
    setState = setS;
    const scrollerRef = useRef(null);
    const linksRef = useRef(null);
    const capture = useNavLinksReturn(state.open, state.settled, scrollerRef, linksRef);
    return h(
      "div",
      null,
      h(NavScrollSnapshot, { watch: `${state.open}:${state.settled}`, onCapture: capture }),
      h(
        "div",
        { ref: (el) => { shellEl = el; }, className: state.open ? "sidebar" : "sidebar collapsed" },
        h(
          "div",
          { ref: (el) => { scrollerRef.current = el; scrollerEl = el; }, className: "rail-scroll" },
          h("div", { ref: (el) => { linksRef.current = el; linksEl = el; } }),
        ),
      ),
    );
  }

  const view = await render(h(Harness));
  try {
    Object.defineProperty(scrollerEl, "scrollTop", {
      configurable: true,
      get() {
        if (shellEl.classList.contains("collapsed")) readsAfterCollapsed += 1;
        return currentScroll;
      },
      set(v) {
        currentScroll = v;
      },
    });

    // Collapse without firing any scroll event beforehand: NavScrollSnapshot captures
    // scrollTop in getSnapshotBeforeUpdate while .collapsed is NOT yet applied.
    await view.act(async () => setState({ open: false, settled: false }));
    assert.equal(readsAfterCollapsed, 0, "must never read scrollTop after .collapsed mutates the DOM");
    assert.equal(linksEl.style.transform, "translateY(420px)");
    assert.equal(linksEl.hasAttribute("data-returning"), true);
    assert.equal(currentScroll, 420);

    // Reopen mid-close clears transform cleanly.
    await view.act(async () => setState({ open: true, settled: false }));
    assert.equal(linksEl.style.transform, "");
    assert.equal(linksEl.hasAttribute("data-returning"), false);

    // Close and settle resets scrollTop to 0.
    await view.act(async () => setState({ open: false, settled: false }));
    await view.act(async () => setState({ open: false, settled: true }));
    assert.equal(currentScroll, 0);
    assert.equal(linksEl.style.transform, "");
    assert.equal(linksEl.hasAttribute("data-returning"), false);
  } finally {
    await view.unmount();
  }
});

test("Item 2: RailSummary uses cached DPR-aware <canvas> strip (0 inline SVG primitives) and drops inert", async () => {
  const origPath2D = globalThis.Path2D;
  const origCreateElement = document.createElement.bind(document);
  const origAnimate = window.HTMLElement.prototype.animate;
  const origIO = globalThis.IntersectionObserver;
  const origGetComputedStyle = globalThis.getComputedStyle;
  let canvasContextsCreated = 0;
  let drawImageCalls = 0;
  let computedStyleCalls = 0;
  const anims = [];

  class MockPath2D {
    constructor(d) { this.d = d; }
  }
  const makeCtx = () => ({
    fillStyle: "",
    globalAlpha: 1,
    globalCompositeOperation: "source-over",
    save() {},
    restore() {},
    setTransform() {},
    translate() {},
    rotate() {},
    beginPath() {},
    moveTo() {},
    lineTo() {},
    quadraticCurveTo() {},
    closePath() {},
    clip() {},
    fill() {},
    clearRect() {},
    drawImage() { drawImageCalls += 1; },
  });

  globalThis.Path2D = MockPath2D;
  globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
  globalThis.getComputedStyle = () => {
    computedStyleCalls += 1;
    return {
      color: "#a1a1aa",
      getPropertyValue: (prop) => (prop === "--nav-color" ? "#a1a1aa" : "#ffffff"),
    };
  };
  document.createElement = function (tag, ...rest) {
    const el = origCreateElement(tag, ...rest);
    if (String(tag).toLowerCase() === "canvas") {
      el.getContext = (type) => {
        if (type !== "2d") return null;
        canvasContextsCreated += 1;
        return makeCtx();
      };
    }
    return el;
  };
  Object.defineProperty(window.HTMLElement.prototype, "animate", {
    configurable: true,
    value(keyframes, options) {
      anims.push({ el: this, keyframes, options });
      return { cancel() {}, pause() {}, startTime: null, playState: "running" };
    },
  });

  resetRailRunningLogoCache();
  try {
    assert.equal(canRenderCanvas2D(), true);
    useMachines.setState({
      loaded: true,
      items: [
        { id: "local", name: "Mac", system: "macos", enabled: true, connection: { kind: "local" }, status: { state: "connected" } },
        { id: "win", name: "Win", system: "windows", enabled: true, connection: { kind: "remote" }, status: { state: "connected" } },
        { id: "lin", name: "Lin", system: "linux", enabled: true, connection: { kind: "remote" }, status: { state: "connected" } },
      ],
    });
    useSessionStore.getState().setConversations([
      { id: "c1", title: "Local run", created_at: 1, updated_at: 1 },
      { id: "c2", title: "Win run", machine_id: "win", created_at: 1, updated_at: 1 },
      { id: "c3", title: "Lin run", machine_id: "lin", created_at: 1, updated_at: 1 },
    ]);
    useSessionStore.setState({
      runningTasks: {
        c1: { session_id: "c1" },
        c2: { session_id: "c2" },
        c3: { session_id: "c3" },
      },
    });

    const view = await render(h(RailSummary, { open: true, onOpen() {} }));
    const summary = view.container.querySelector("[data-rail-summary]");
    assert.equal(summary.hasAttribute("inert"), false, "must not toggle inert on collapse Frame 0");
    assert.equal(summary.getAttribute("aria-hidden"), "true");
    assert.equal(view.container.querySelector('[data-rail-item="local"]').getAttribute("tabindex"), "-1");
    const openCanvases = [...view.container.querySelectorAll("canvas[data-rail-logo-canvas]")];
    assert.equal(openCanvases.length, 3, "running canvases stay pre-mounted while open (zero mount on collapse)");
    assert.equal(anims.length, 0, "pre-mounted canvases run zero animations while open");
    assert.equal(view.container.querySelectorAll("[data-machine-running]").length, 0, "no active running marker while open");
    assert.ok(computedStyleCalls >= 1, "theme ink pre-cached while open & idle");
    assert.ok(drawImageCalls >= 3, "pre-mounted canvases pre-blitted while open & idle");
    for (const c of openCanvases) {
      assert.ok(Number(c.getAttribute("width")) > 0 && Number(c.getAttribute("height")) > 0, "static width/height JSX attributes set");
    }

    // Mutating unrelated :root style props (e.g. --sidebar-width) must NOT invalidate cached theme ink.
    document.documentElement.style.setProperty("--sidebar-width", "62px");
    await Promise.resolve();

    // Collapse Frame 0 must perform ZERO getComputedStyle(), ZERO getContext("2d"),
    // ZERO drawImage(), and ZERO canvas mount/unmount churn!
    const styleReadsBeforeCollapse = computedStyleCalls;
    const drawImageBeforeCollapse = drawImageCalls;
    const contextsBeforeCollapse = canvasContextsCreated;
    const collapseToken = Symbol("collapse-frame0");
    setRailTransitioning(collapseToken, true);
    try {
      await view.rerender(h(RailSummary, { open: false, onOpen() {} }));
    } finally {
      setRailTransitioning(collapseToken, false);
    }
    assert.equal(computedStyleCalls, styleReadsBeforeCollapse, "collapse Frame 0 performs 0 getComputedStyle reads");
    assert.equal(canvasContextsCreated, contextsBeforeCollapse, "collapse Frame 0 performs 0 getContext('2d') calls");
    assert.equal(drawImageCalls, drawImageBeforeCollapse, "collapse Frame 0 reuses pre-blitted canvases with 0 drawImage calls");
    assert.deepEqual([...view.container.querySelectorAll("canvas[data-rail-logo-canvas]")], openCanvases, "same canvas DOM nodes kept across collapse");
    assert.equal(summary.hasAttribute("aria-hidden"), false);
    assert.equal(view.container.querySelector('[data-rail-item="local"]').getAttribute("tabindex"), "0");
    assert.equal(view.container.querySelectorAll("[data-machine-running] svg").length, 0, "zero inline SVG primitives mounted for running canvas logos");
    assert.equal(anims.length, 3, "all 3 canvas strips run exact stepped moveWhileSeen motion");
    assert.deepEqual(anims.map((a) => a.options.easing), ["steps(45)", "steps(45)", "steps(33)"]);

    // Verify geometry matches SystemLogo's exact 28px cell and frame counts.
    assert.equal(stripGeometry("macos", 20).cell, 28);
    assert.equal(stripGeometry("macos", 20).frameCount, 24);
    assert.equal(stripGeometry("linux", 20).frameCount, 18);

    // Second collapse also keeps the exact same pre-mounted canvases with ZERO getContext("2d") and ZERO getComputedStyle().
    const contextsBefore = canvasContextsCreated;
    const styleBeforeSecond = computedStyleCalls;
    await view.rerender(h(RailSummary, { open: true, onOpen() {} }));
    await view.rerender(h(RailSummary, { open: false, onOpen() {} }));
    assert.equal(computedStyleCalls, styleBeforeSecond, "second collapse performs 0 getComputedStyle reads");
    assert.equal(canvasContextsCreated, contextsBefore, "second collapse performs 0 getContext('2d') calls");

    // Even on a cold mount during an active rail collapse, RailRunningLogo performs
    // ZERO getComputedStyle() and ZERO getContext("2d") until settle.
    await view.unmount();
    resetRailRunningLogoCache();
    computedStyleCalls = 0;
    const coldContextsBefore = canvasContextsCreated;
    const coldToken = Symbol("cold-collapse");
    setRailTransitioning(coldToken, true);
    const coldView = await render(h(RailRunningLogo, { system: "macos", state: null, size: 20 }));
    try {
      assert.equal(computedStyleCalls, 0, "cold cache still skips getComputedStyle while railsMoving() is true");
      assert.equal(canvasContextsCreated, coldContextsBefore, "cold mount skips getContext('2d') on Frame 0 while railsMoving()");
      await coldView.act(async () => setRailTransitioning(coldToken, false));
      assert.ok(computedStyleCalls >= 1, "backfills theme ink cleanly once rail motion settles");
      assert.ok(canvasContextsCreated > coldContextsBefore, "blits cleanly once rail motion settles");
    } finally {
      setRailTransitioning(coldToken, false);
      await coldView.unmount();
    }
  } finally {
    resetRailRunningLogoCache();
    globalThis.Path2D = origPath2D;
    document.createElement = origCreateElement;
    if (origAnimate) Object.defineProperty(window.HTMLElement.prototype, "animate", { configurable: true, value: origAnimate });
    else delete window.HTMLElement.prototype.animate;
    if (origIO) globalThis.IntersectionObserver = origIO;
    else delete globalThis.IntersectionObserver;
    if (origGetComputedStyle) globalThis.getComputedStyle = origGetComputedStyle;
    else delete globalThis.getComputedStyle;
  }
});

test("Item 3a: ListWindow coalesces N child reshaped() calls within one commit into 1 settle pass and caches metrics across scrolls", async () => {
  let scrollerEl;
  let setShape;
  let scrollerRectReads = 0;
  let convQueryCalls = 0;

  function ChildRun({ list, index, shape }) {
    const [ref] = useRun(list, "data-conv-row", () => 5, () => () => ({ from: 0, to: 5 }), `${index}:${shape}`);
    return h("div", { ref, "data-conv-row": `r${index}` });
  }

  function Host() {
    const [shape, setS] = useState(1);
    setShape = setS;
    const list = useListWindow(true);
    return h(
      "div",
      { ref: (el) => { scrollerEl = el; }, className: "overflow-y-auto" },
      h(
        "div",
        { id: "convList" },
        h(
          "div",
          { ref: list.scopeRef, className: "contents" },
          Array.from({ length: 12 }, (_, i) => h(ChildRun, { key: i, list, index: i, shape })),
        ),
      ),
    );
  }

  const origRect = window.HTMLElement.prototype.getBoundingClientRect;
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    if (this === scrollerEl) {
      scrollerRectReads += 1;
      return { top: 0, bottom: 600, height: 600, left: 0, right: 260, width: 260 };
    }
    if (this.hasAttribute("data-conv-row")) {
      return { top: 0, bottom: 30, height: 30, left: 0, right: 260, width: 260 };
    }
    return origRect.call(this);
  };

  const view = await render(h(Host));
  try {
    const scopeEl = scrollerEl.querySelector(".contents");
    const origQS = scopeEl.querySelector.bind(scopeEl);
    scopeEl.querySelector = (sel) => {
      if (sel.includes("data-conv-row")) convQueryCalls += 1;
      return origQS(sel);
    };

    scrollerRectReads = 0;
    // Reshape ALL 12 runs simultaneously in ONE commit: must settle ONCE, not 12 times!
    await view.act(async () => setShape(2));
    assert.equal(scrollerRectReads, 1, `12 runs reshaping in 1 commit must read scroller rect once (got ${scrollerRectReads})`);

    // Subsequent scrolls must NOT re-query already-measured [data-conv-row] height.
    convQueryCalls = 0;
    for (let i = 0; i < 5; i += 1) {
      await view.act(async () => scrollerEl.dispatchEvent(new window.Event("scroll")));
    }
    assert.equal(convQueryCalls, 0, "scrolling reuses cached row metric instead of re-querying DOM");
  } finally {
    window.HTMLElement.prototype.getBoundingClientRect = origRect;
    await view.unmount();
  }
});

test("Item 3b: Wide-mode masonry & squares virtualization bounds mounted cards, preserves exact spacer heights, and always keeps active/dragging cards", async () => {
  // Pure math verification for column & grid row windows.
  const colHeights = Array.from({ length: 20 }, () => 200);
  const colWin = computeColumnWindow(colHeights, { top: 1000, bottom: 2000 });
  assert.deepEqual([colWin.from, colWin.to], [5, 10]);
  assert.equal(colWin.tops[colWin.from] - colWin.tops[0], 1000, "top spacer matches exact sum of skipped cards");
  assert.equal(colWin.tops[20] - colWin.tops[colWin.to], 2000, "bottom spacer matches exact sum of skipped cards");

  const gridHeights = Array.from({ length: 30 }, () => 100);
  const gridWin = computeGridRowWindow(gridHeights, 3, { top: 300, bottom: 700 }, 8);
  assert.deepEqual([gridWin.from, gridWin.to], [2, 7]);
  assert.equal(gridWin.tops[gridWin.from] - gridWin.tops[0] - 8, 2 * 108 - 8, "grid spacer accounts for 8px gap");

  // Live ProjectRun mount with 40 projects in 2-column masonry AND 3-column squares mode.
  resetWideScrollerTracker();
  startListAt(520); // 520 - 16 - 16 = 488 -> 2 columns
  const makeItems = (squares) => Array.from({ length: 40 }, (_, i) => {
    const id = `p${String(i).padStart(2, "0")}`;
    const rows = Array.from({ length: 5 }, (_, r) => ({ id: `${id}-c${r}`, title: `Chat ${r}`, updated_at: 100 }));
    return {
      project: { id, name: `Project ${i}`, path: `/work/${id}`, is_default: false },
      groupKey: id,
      rows,
      start: i * 5,
      expanded: true,
      hidden: 0,
      unloaded: 0,
      pending: 0,
      canFold: false,
      footer: false,
      headerOffset: 0,
      offset: 0,
      offsetX: 0,
      dragging: i === 38,
      dropGrow: null,
      wide: true,
      squares,
      actions: {
        toggle() {}, open() {}, openBoard() {}, newSession() {}, saved() {}, move() {}, showMore() {}, showLess() {},
        headerProps: () => ({}),
      },
    };
  });

  const mockListState = {
    view: {
      groupOf: (id) => (id === "p39-c0" ? "p39" : null),
      indexIn: () => -1,
    },
    window: {
      heights: { row: 30, header: 30, footer: 24 },
      add: () => () => {},
      reshaped() {},
    },
    windowed: false,
    keep: ["p39-c0"],
    currentId: "p39-c0",
    selection: { ids: [] },
    running: new Set(),
    groups: [],
    projects: [],
    projectOf: () => undefined,
    keeperOf: () => "",
    activityAt: null,
    rowMachines: false,
    actions: {
      click() {}, openInNewTab() {}, rename() {}, autoRename() {}, togglePin() {}, toggleArchive() {},
      moveToGroup() {}, moveToProject() {}, copyLink() {}, remove() {}, moveSelectionToProject() {},
      moveSelectionToGroup() {}, archiveSelection() {}, removeSelection() {}, clearSelection() {},
    },
  };

  function WideHost({ squares }) {
    return h(
      "div",
      { className: "overflow-y-auto", style: { height: "600px" } },
      h(
        "div",
        { "data-wide-list": "true" },
        h(
          ListContext.Provider,
          { value: mockListState },
          h(ProjectRun, { name: "local", filter: "", items: makeItems(squares) }),
        ),
      ),
    );
  }

  const origClientHeight = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "clientHeight");
  Object.defineProperty(window.HTMLElement.prototype, "clientHeight", {
    configurable: true,
    get() { return this.classList?.contains("overflow-y-auto") ? 600 : 0; },
  });
  try {
    // 1. Wide masonry columns (2 columns × 20 cards × 209px = 4180px tall; viewport 600 + 500 overscan = 1100px -> ~12 cards + 2 kept).
    const view = await render(h(WideHost, { squares: false }));
    const mountedMasonry = [...view.container.querySelectorAll("[data-project-id]")].map((el) => el.getAttribute("data-project-id"));
    assert.ok(mountedMasonry.length < 25, `masonry virtualizes off-screen cards (mounted ${mountedMasonry.length}/40)`);
    assert.ok(mountedMasonry.includes("p00"), "top visible card is mounted");
    assert.ok(mountedMasonry.includes("p39"), "active chat's off-screen project card stays mounted");
    assert.ok(mountedMasonry.includes("p38"), "dragging off-screen project card stays mounted");
    const masonrySpacers = [...view.container.querySelectorAll('[data-undrawn="projects"]')];
    assert.ok(masonrySpacers.length >= 2, "each column renders spacer boxes for undrawn cards");
    const accountedMasonry = mountedMasonry.length + masonrySpacers.reduce((sum, el) => sum + Number(el.getAttribute("data-count")), 0);
    assert.equal(accountedMasonry, 40, "mounted + spacer counts equal total projects");

    // 2. Wide squares grid mode.
    await view.rerender(h(WideHost, { squares: true }));
    const grid = view.container.querySelector('[data-project-columns="grid"]');
    assert.ok(grid, "renders row-aligned CSS Grid in squares mode");
    const mountedSquares = [...grid.querySelectorAll("[data-project-id]")].map((el) => el.getAttribute("data-project-id"));
    const gridSpacers = [...grid.querySelectorAll('[data-undrawn="projects"]')];
    // 40 cards in 2 columns = 20 rows × ~80px = 1600px; viewport 600 + 500 overscan = 1100px -> skips bottom rows!
    assert.ok(mountedSquares.length < 40, `squares grid virtualizes off-screen rows (mounted ${mountedSquares.length}/40)`);
    assert.ok(mountedSquares.includes("p39"), "active project row stays mounted in squares mode");
    assert.ok(mountedSquares.includes("p38"), "dragging project row stays mounted in squares mode");
    assert.ok(gridSpacers.length >= 1 && gridSpacers[0].style.gridColumn === "1 / -1", "grid spacers span full grid width");
    const accountedSquares = mountedSquares.length + gridSpacers.reduce((sum, el) => sum + Number(el.getAttribute("data-count")), 0);
    assert.equal(accountedSquares, 40, "squares mounted + spacer counts equal total projects");
    assert.equal(WIDE_OVERSCAN_PX, 500);

    // 3. Round 2 guard: toggling squares <-> list (3a) and folding a card (3b) perform
    //    ZERO synchronous getBoundingClientRect() forced-layout reads inside commit/useEffect.
    let rectReads = 0;
    const origRect = window.HTMLElement.prototype.getBoundingClientRect;
    window.HTMLElement.prototype.getBoundingClientRect = function () {
      rectReads += 1;
      return { top: 0, bottom: 600, height: 600, left: 0, right: 800, width: 800 };
    };
    try {
      await view.rerender(h(WideHost, { squares: false }));
      await view.rerender(h(WideHost, { squares: true }));
      assert.equal(rectReads, 0, "wide-window performs 0 synchronous getBoundingClientRect() reads during list<->squares commits");
      // Post-paint afterNextPaint runs one clean batched offset sync once layout is settled.
      await view.act(async () => { await new Promise((resolve) => setTimeout(resolve, 40)); });
      assert.ok(rectReads > 0, "coalesced post-paint offset sync runs cleanly after paint");
    } finally {
      window.HTMLElement.prototype.getBoundingClientRect = origRect;
    }

    await view.unmount();
  } finally {
    if (origClientHeight) Object.defineProperty(window.HTMLElement.prototype, "clientHeight", origClientHeight);
    else delete window.HTMLElement.prototype.clientHeight;
    resetWideScrollerTracker();
  }
});

test("Item 4a: ConvRow and ProjectMenu lazy-mount Radix DropdownMenu + menu content strictly on open", async () => {
  globalThis.__sidebarPerfCounters = { dropdownRenders: 0, dropdownMounts: 0, convMenuMounts: 0 };
  const noop = () => {};
  const rowView = await render(h(ConvRow, {
    conv: { id: "c1", title: "Alpha" },
    label: "Alpha",
    active: false,
    running: false,
    groups: [],
    onClick: noop,
    onRename: noop,
    onAutoRename: noop,
    onTogglePin: noop,
    onToggleArchive: noop,
    onMoveToGroup: noop,
    onCopyLink: noop,
    onExport: noop,
    onDelete: noop,
  }));
  try {
    assert.equal(globalThis.__sidebarPerfCounters.dropdownMounts, 0, "idle ConvRow mounts zero DropdownMenu");
    assert.equal(globalThis.__sidebarPerfCounters.convMenuMounts, 0, "idle ConvRow mounts zero ConvMenu");
    const btn = rowView.container.querySelector('button[aria-haspopup="menu"]');
    assert.equal(btn.getAttribute("data-state"), "closed");

    // Click ⋯ opens menu on demand.
    await rowView.act(async () => btn.click());
    assert.equal(globalThis.__sidebarPerfCounters.dropdownMounts, 1, "opening mounts DropdownMenu");
    assert.equal(globalThis.__sidebarPerfCounters.convMenuMounts, 1, "opening mounts ConvMenu");
    assert.equal(btn.getAttribute("data-state"), "open");
    assert.ok(rowView.container.querySelector('[role="menu"]'));

    // Clicking ⋯ again closes and unmounts menu cleanly.
    await rowView.act(async () => btn.click());
    assert.equal(globalThis.__sidebarPerfCounters.dropdownMounts, 0, "closing unmounts DropdownMenu");
    assert.equal(globalThis.__sidebarPerfCounters.convMenuMounts, 0, "closing unmounts ConvMenu");
    assert.equal(btn.getAttribute("data-state"), "closed");
  } finally {
    await rowView.unmount();
  }

  // ProjectMenu lazy mount check.
  globalThis.__sidebarPerfCounters = { dropdownRenders: 0, dropdownMounts: 0, convMenuMounts: 0 };
  const projView = await render(h(ProjectMenu, {
    project: { id: "p1", name: "Proj", path: "/p1" },
    onOpen: noop,
    onNewSession: noop,
    onSaved: noop,
    children: (trigger) => h("div", { "data-hdr": "" }, trigger),
  }));
  try {
    assert.equal(globalThis.__sidebarPerfCounters.dropdownMounts, 0, "idle ProjectMenu mounts zero DropdownMenu");
    const trigger = projView.container.querySelector('button[aria-haspopup="menu"]');
    assert.equal(trigger.getAttribute("data-state"), "closed");

    await projView.act(async () => trigger.click());
    assert.equal(globalThis.__sidebarPerfCounters.dropdownMounts, 1, "opening ProjectMenu mounts popup on demand");
    assert.equal(trigger.getAttribute("data-state"), "open");
    assert.ok(projView.container.querySelector('[role="menu"]'));

    await projView.act(async () => trigger.click());
    assert.equal(globalThis.__sidebarPerfCounters.dropdownMounts, 0, "closing ProjectMenu unmounts popup");
  } finally {
    await projView.unmount();
  }
});

test("Item 4b: StatusMarker eliminates Framer Motion and plays exact 200ms WAAPI cross-fade only on state change", async () => {
  const src = read("components/sidebar/sessions/status-marker.tsx")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/\/\/[^\n]*/g, "");
  assert.doesNotMatch(src, /framer-motion|AnimatePresence|useReducedMotion/, "StatusMarker must not import Framer Motion");

  const calls = [];
  const origAnimate = window.HTMLElement.prototype.animate;
  Object.defineProperty(window.HTMLElement.prototype, "animate", {
    configurable: true,
    value(keyframes, options) {
      calls.push({ keyframes, options });
      return { cancel() {} };
    },
  });
  try {
    const view = await render(h(StatusMarker, { state: "idle" }));
    assert.equal(calls.length, 0, "initial mount plays zero WAAPI animations");
    assert.equal(view.container.querySelector("[data-marker]").getAttribute("data-marker"), "idle");

    await view.rerender(h(StatusMarker, { state: "working" }));
    assert.equal(calls.length, 2, "state transition animates both entering and exiting glyphs");
    assert.deepEqual(calls[0].keyframes, [{ opacity: 0, transform: "scale(0.4)" }, { opacity: 1, transform: "scale(1)" }]);
    assert.deepEqual(calls[1].keyframes, [{ opacity: 1, transform: "scale(1)" }, { opacity: 0, transform: "scale(0.4)" }]);
    assert.equal(calls[0].options.duration, 200);
    assert.equal(calls[0].options.easing, "cubic-bezier(0.2, 0.7, 0.2, 1)");
    await view.unmount();
  } finally {
    if (origAnimate) Object.defineProperty(window.HTMLElement.prototype, "animate", { configurable: true, value: origAnimate });
    else delete window.HTMLElement.prototype.animate;
  }
});

test("Item 4c & Item 5: Static compositor & style-thrash guards across sidebar.tsx, sessions-list.tsx, list-row.css, project-group-header.tsx, sidebar.module.css", () => {
  const sidebar = read("components/sidebar/sidebar.tsx");
  assert.doesNotMatch(sidebar, /from ["']framer-motion["']/, "sidebar.tsx must not import framer-motion");
  assert.doesNotMatch(sidebar, /\blayoutScroll\b/, "vestigial layoutScroll removed from .rail-scroll");
  assert.doesNotMatch(sidebar, /useState\s*\(\s*false\s*\)\s*;[\s\S]{0,60}navScrolled|setNavScrolled/, "navScrolled React state replaced with DOM attribute");
  assert.match(sidebar, /data-nav-scrolled/);

  const sessionsList = read("components/sidebar/sessions/sessions-list.tsx");
  assert.match(sessionsList, /startTransition\(\(\) => openFromList\(/, "session opening uses startTransition so ActivePill glides unblocked");

  const listRowCss = read("app/styles/base/list-row.css").replace(/\/\*[\s\S]*?\*\//g, "");
  assert.doesNotMatch(listRowCss, /@property\s+--fade-[ab]/, "no @property main-thread mask-image animation");
  assert.doesNotMatch(listRowCss, /transition:\s*--fade-a/, "no custom-property transition on .title-fade");
  assert.doesNotMatch(listRowCss, /:has\(/);
  assert.match(listRowCss, /\.title-fade::after\s*\{[\s\S]*?translate3d\(/, "GPU-composited ::after fade overlay");
  assert.match(listRowCss, /transition:\s*opacity var\(--motion-slow\) var\(--ease-standard\),\s*transform var\(--motion-slow\) var\(--ease-standard\);/);

  const header = read("components/sidebar/sessions/project-group-header.tsx");
  assert.doesNotMatch(header, /transition-\[margin\]|marginRight/, "remote machine badge uses GPU transform instead of margin transition");
  assert.match(header, /transition-transform duration-150 group-hover:-translate-x-\[var\(--project-actions-w\)\]/);

  const sidebarCss = read("components/sidebar/sidebar.module.css").replace(/\/\*[\s\S]*?\*\//g, "");
  assert.doesNotMatch(sidebarCss, /:has\(/, "zero :has() selectors remain in sidebar.module.css");
  assert.match(sidebarCss, /\.projectGroup \.projectHeader\[data-menu-open\]/);
  assert.match(sidebarCss, /\.view\[data-detail-state="open"\] \.detailRoom \{ height: 167px; \}/);
  assert.match(sidebarCss, /\.view\[data-detail-state="wide"\] \.detailRoom \{ height: 107px; \}/);
  assert.match(sidebarCss, /\.view\[data-detail-state="folded"\] \.detailRoom \{ height: 35px; \}/);
  assert.match(sidebarCss, /\.topStrip:not\(\[data-nav-scrolled\]\) \.topEdge \{ opacity: 0; \}/);
  assert.match(sidebarCss, /\.railSummary\s*\{[\s\S]*?contain:\s*layout style;/);
  assert.doesNotMatch(
    sidebarCss,
    /(?:\.collapsed|data-rail-)[^\{\n]*\*\s*\{/,
    "no .collapsed / data-rail-* rule in sidebar.module.css may end in `*` (marks Blink invalidation whole-subtree-invalid)",
  );
  assert.match(
    sidebarCss,
    /:global\(\.rail-shell\.collapsed\)\s+\.detail\s*>\s*:is\(\.detailHead,\s*\.detailBody,\s*\.detailFold\)\s*\{\s*opacity:\s*0;\s*\}/,
  );

  const railLogoSrc = read("components/sidebar/rail-running-logo.tsx");
  const layoutEffectBody = railLogoSrc.match(/useLayoutEffect\(\(\) => \{([\s\S]*?)\}, \[/)?.[1] ?? "";
  assert.doesNotMatch(layoutEffectBody, /\bblit\(|getContext\(|canvas\.width|canvas\.height/, "RailRunningLogo useLayoutEffect must never mutate canvas size or call getContext('2d')");

  const primaryNav = read("components/sidebar/sidebar-primary-nav.tsx");
  assert.doesNotMatch(primaryNav, /from ["']framer-motion["']|<LayoutGroup/, "SidebarPrimaryNav must not wrap pure-WAAPI ActivePill in dead Framer Motion LayoutGroup");

  const pdfCss = read("components/files/preview/pdf-preview.module.css");
  assert.match(pdfCss, /\.viewport\s*\{[^}]*contain:\s*layout style paint;/, "PDF viewport isolates canvas/textLayer layout, style, and paint");

  const detail = read("components/sidebar/sessions/session-detail.tsx");
  assert.match(detail, /setAttribute\("data-detail-state", detailState\)/);
});
