/** Wave 3-E regression tests (#381 / #378 #5):
 *  1. use-chat-area-stick.ts: shared module-level pre-paint deeper-observer
 *     live-pin batcher (0 FrcS/FrcL across 2-pane drags & window resize,
 *     0 frame lag, clean MessageChannel fallback for empty/mocked lists, clean
 *     cancellation & ref-counted teardown).
 *  2. use-wide-list.ts: startTransition fan-out (zero SyncLane ResizeObserver
 *     blocks), boolean useWideList() (0 renders on 674/896px ticks), and
 *     useProjectColumns(false) (0 renders in Date/State/Flat modes).
 *  3. list-window.ts: persistent ResizeObserver across wide <-> narrow toggles
 *     (stays ahead of transient Moves.waiting ROs), zero mid-drag flushSync,
 *     and enabled=false skip in useRun().
 *  4. wide-window.ts + project-group.tsx + favorites-list.tsx + list-context.ts:
 *     WIDE_DRAG_OVERSCAN_PX tighter drag virtualization, cached sectionTop across
 *     crossings, squares virtualization threshold, ListWindowContext split, and
 *     lazy-mounted FavoritesList DropdownMenu. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const read = (rel) => readFileSync(join(web, rel), "utf8");

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/nav/use-app-router": "export const useAppRouter = () => ({ push() {}, replace() {} });",
    "@/components/ui/dropdown-menu": `
      import { createElement as h, useEffect } from "react";
      export const DropdownMenu = ({ open, children }) => {
        useEffect(() => {
          globalThis.__wave3Counters.favDropdownMounts += 1;
          return () => { globalThis.__wave3Counters.favDropdownMounts -= 1; };
        }, []);
        return h("div", { "data-mock-dd": open ? "open" : "closed" }, children);
      };
      export const DropdownMenuTrigger = ({ children }) => children;
      export const DropdownMenuContent = ({ children }) => h("div", { role: "menu" }, children);
      export const DropdownMenuItem = ({ children, onSelect }) =>
        h("button", { type: "button", role: "menuitem", onClick: () => onSelect?.() }, children);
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
    "@/components/ui/spinner": "import { createElement as h } from 'react'; export const Spinner = (p) => h('span', p);",
    "@/components/projects/project-icon": "export const ProjectIcon = () => null;",
    "@/components/files/open-in-editor": "export const EditorDropdownItem = () => null;",
    "@/components/applications/application-icon": "export const ApplicationIcon = () => null;",
    "@/components/applications/use-application-launcher": "export const useApplicationLauncher = () => ({ dialog: null, launch() {} });",
    "@/lib/abilities/functions-actions": "export const openFunctionForm = async () => {};",
    "@/lib/abilities/pinned-items": "export const mergeReorderedKeys = (a) => a; export const persistProgramsMeta = async () => {}; export const unpinKey = async () => {};",
    "@/lib/execution/use-pending-run-function": "export const setPendingRunFunction = () => {};",
    "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ openBuiltinTab() {} }) };",
  },
  replace: {
    "/components/sidebar/sessions/conv-menu.tsx": "export const ConvMenu = () => null; export const BulkConvMenu = () => null;",
    "/components/sidebar/sessions/row-machine.tsx": "export const RowMachine = () => null;",
    "/components/sidebar/sessions/running-glow.tsx": "export const RunningGlow = () => null;",
    "/components/sidebar/projects/project-editor.tsx": "export const ProjectEditor = () => null;",
    "/components/sidebar/projects/project-operation-dialog.tsx": "export const ProjectOperationDialog = () => null;",
    "/components/animated-icons/index.tsx": `
      import { createElement as h, forwardRef } from "react";
      const Icon = forwardRef((_p, _r) => h("i"));
      export const BellIcon = Icon;
    `,
    "/components/sidebar/sessions/function-icons.ts": `
      import { createElement as h, forwardRef } from "react";
      const Icon = forwardRef((_p, _r) => h("i"));
      export const FUNCTION_ICONS = { bolt: Icon };
      export const normalizeIcon = () => "bolt";
    `,
    "/components/sidebar/use-pinned-entries.ts": `
      export const usePinnedEntries = () => ({
        entries: [
          { key: "fn:alpha", kind: "workflow", label: "Alpha", tip: "Alpha", fn: { name: "alpha", category: "user" } },
          { key: "fn:beta", kind: "workflow", label: "Beta", tip: "Beta", fn: { name: "beta", category: "user" } },
        ],
        meta: { favorites: ["fn:alpha", "fn:beta"], folders: {}, icons: {} },
      });
    `,
  },
});

const window = installDom({ pathname: "/chat" });
globalThis.__wave3Counters = { favDropdownMounts: 0 };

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
    getPropertyValue: () => "",
  });
}

function triggerBox(el, width, height) {
  setRect(el, { width, height });
  for (const obs of [...resizeObservers.instances]) {
    if (obs.targets.has(el)) {
      obs.callback([{
        target: el,
        contentRect: { width, height, top: 0, left: 0, right: width, bottom: height },
        borderBoxSize: [{ inlineSize: width, blockSize: height }],
      }], obs);
    }
  }
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

const { createElement: h, useRef, useState } = await import("react");
const { useChatAreaStick } = await import("../../components/chat/messages/list/use-chat-area-stick.ts");
const { setRailSizing } = await import("../../lib/tabs/canvas/rail-motion.ts");
const {
  startListAt,
  useLineRoom,
  useListColumns,
  useProjectColumns,
  useSearchField,
  useWideList,
} = await import("../../components/sidebar/use-wide-list.ts");
const { useListWindow, useRun } = await import("../../components/sidebar/sessions/list-window.ts");
const {
  cachedWideSectionTop,
  resetWideScrollerTracker,
  WIDE_DRAG_OVERSCAN_PX,
  WIDE_OVERSCAN_PX,
  WIDE_SQUARES_VIRTUAL_MIN_PROJECTS,
} = await import("../../components/sidebar/sessions/wide-window.ts");
const { ProjectRun } = await import("../../components/sidebar/sessions/project-group.tsx");
const { ListContext, ListWindowContext } = await import("../../components/sidebar/sessions/list-context.ts");
const { FavoritesList } = await import("../../components/sidebar/sessions/favorites-list.tsx");

describe("Wave 3-E #1: use-chat-area-stick.ts pre-paint shared live-pin batcher", () => {
  test("batches 2-pane live bottom-pin onto one persistent deeper-sentinel ResizeObserver before Paint with 0 fallback writes and clean cancellation", async () => {
    const token = Symbol("wave3-livepin-2pane");
    const panes = {
      a: { area: null, msgs: null, stage: null, scrollHeight: 1600, scrollTop: 1000, writes: 0, reads: 0 },
      b: { area: null, msgs: null, stage: null, scrollHeight: 1800, scrollTop: 1200, writes: 0, reads: 0 },
    };

    function Pane({ name }) {
      const areaRef = useRef(null);
      const colRef = useRef(null);
      useChatAreaStick(`wave3-${name}`, "t1", true, {
        sessionId: `wave3-${name}`,
        areaRef,
        columnRef: colRef,
      });
      return h(
        "div",
        {
          ref: (el) => {
            areaRef.current = el;
            panes[name].area = el;
            if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
              Object.defineProperties(el, {
                clientWidth: { configurable: true, get: () => { panes[name].reads += 1; return 500; } },
                clientHeight: { configurable: true, get: () => { panes[name].reads += 1; return 600; } },
                scrollHeight: { configurable: true, get: () => { panes[name].reads += 1; return panes[name].scrollHeight; } },
                scrollTop: {
                  configurable: true,
                  get: () => { panes[name].reads += 1; return panes[name].scrollTop; },
                  set: (v) => {
                    panes[name].writes += 1;
                    panes[name].scrollTop = Math.max(0, Math.min(Math.max(0, panes[name].scrollHeight - 600), v));
                  },
                },
              });
            }
          },
        },
        h(
          "div",
          { ref: (el) => { colRef.current = el; panes[name].msgs = el; } },
          h("div", {
            "data-turn-stage": "",
            style: { height: "0px" },
            ref: (el) => { panes[name].stage = el; },
          }),
        ),
      );
    }

    const view = await render(h("div", null, h(Pane, { name: "a" }), h(Pane, { name: "b" })));
    try {
      await view.act(async () => {
        triggerBox(panes.a.area, 500, 600);
        triggerBox(panes.a.msgs, 500, 1600);
        triggerBox(panes.b.area, 500, 600);
        triggerBox(panes.b.msgs, 500, 1800);
      });

      panes.a.reads = panes.b.reads = 0;
      panes.a.writes = panes.b.writes = 0;

      // Active left-rail drag narrows BOTH panes simultaneously.
      setRailSizing(token, true);
      panes.a.scrollHeight = 1920;
      panes.b.scrollHeight = 2240;
      triggerBox(panes.a.msgs, 420, 1920);
      triggerBox(panes.b.msgs, 420, 2240);

      // 0 synchronous scrollTop writes inside iteration-1 ResizeObserver!
      assert.equal(panes.a.writes, 0, "pane A performs 0 synchronous scrollTop writes in RO iteration 1");
      assert.equal(panes.b.writes, 0, "pane B performs 0 synchronous scrollTop writes in RO iteration 1");

      // Persistent module-level livePinObserver observes both deeper sentinels ([data-turn-stage]).
      const liveObservers = [...resizeObservers.instances].filter(
        (obs) => obs.targets.has(panes.a.stage) || obs.targets.has(panes.b.stage),
      );
      assert.equal(liveObservers.length, 1, "both panes share ONE persistent pre-paint livePinObserver");
      const sharedObs = liveObservers[0];

      // Iteration 2 (pre-paint, clean Blink layout): firing shared observer pins BOTH panes in one pass!
      sharedObs.callback([{ target: panes.a.stage, contentRect: { width: 420, height: 0 } }], sharedObs);
      assert.equal(panes.a.scrollTop, 1320, "pane A pinned to distFromBottom === 0 before Paint");
      assert.equal(panes.b.scrollTop, 1640, "pane B pinned to distFromBottom === 0 before Paint");
      assert.equal(panes.a.writes, 1);
      assert.equal(panes.b.writes, 1);
      assert.equal(sharedObs.targets.size, 0, "shared livePinObserver disconnects immediately after flush");

      // Fallback MessageChannel runs after Paint as a zero-DOM-touch early return!
      await wait(0);
      assert.equal(panes.a.writes, 1, "post-paint fallback performs 0 redundant writes for pane A");
      assert.equal(panes.b.writes, 1, "post-paint fallback performs 0 redundant writes for pane B");
      assert.equal(panes.a.reads, 0, "0 layout reads during live bottom-pin");
      assert.equal(panes.b.reads, 0, "0 layout reads during live bottom-pin");

      // Reuse the EXACT same persistent ResizeObserver instance on the next drag frame
      // (stays registered ahead of any newly-created Moves.waiting RO).
      panes.a.scrollHeight = 2060;
      panes.b.scrollHeight = 2400;
      triggerBox(panes.a.msgs, 380, 2060);
      triggerBox(panes.b.msgs, 380, 2400);
      const nextObservers = [...resizeObservers.instances].filter(
        (obs) => obs.targets.has(panes.a.stage) || obs.targets.has(panes.b.stage),
      );
      assert.equal(nextObservers.length, 1);
      assert.equal(nextObservers[0], sharedObs, "reuses the exact same persistent observer instance across frames");

      // If pane A cancels (wheel up) before flush, only pane B pins!
      panes.a.area.dispatchEvent(Object.assign(new window.Event("wheel", { bubbles: true }), { deltaY: -120 }));
      sharedObs.callback([{ target: panes.b.stage, contentRect: { width: 380, height: 0 } }], sharedObs);
      assert.equal(panes.a.scrollTop, 1320, "cancelled pane A is not pulled to bottom");
      assert.equal(panes.b.scrollTop, 1800, "pane B still pins cleanly to distFromBottom === 0");
      await wait(0);
      assert.equal(panes.a.writes, 1);
      assert.equal(panes.b.writes, 2);
    } finally {
      setRailSizing(token, false);
      await view.unmount();
    }
  });
});

describe("Wave 3-E #2: use-wide-list.ts transition fan-out & zero-waste subscribers", () => {
  test("uses startTransition fan-out (no SyncLane uSES), keeps useWideList silent across 2<->3<->4, and silences useProjectColumns when disabled", async () => {
    const src = read("components/sidebar/use-wide-list.ts");
    assert.match(src, /startTransition\(/, "notify() wraps breakpoint fan-out in startTransition");
    assert.doesNotMatch(src, /useSyncExternalStore/, "does not force React SyncLane inside ResizeObserver");

    const sidebar = document.createElement("div");
    sidebar.id = "sidebar";
    const box = document.createElement("div");
    box.id = "convSection";
    sidebar.appendChild(box);
    document.body.appendChild(sidebar);

    let colRenders = 0;
    let wideRenders = 0;
    let projRenders = 0;
    let latest = { cols: 0, wide: false, projCols: 0 };
    let setProjMode;

    function Probes() {
      const [projMode, setPM] = useState(false);
      setProjMode = setPM;
      return h(
        "div",
        null,
        h(function ColLeaf() { colRenders += 1; latest.cols = useListColumns(); return null; }),
        h(function WideLeaf() { wideRenders += 1; latest.wide = useWideList(); return null; }),
        h(function ProjLeaf() { projRenders += 1; latest.projCols = useProjectColumns(projMode); return null; }),
        h(function RoomLeaf() { useLineRoom(2); useSearchField(2); return null; }),
      );
    }

    const resize = async (width) => {
      setRect(box, { width, height: 600 });
      await view.act(async () => { resizeObservers.trigger(box); });
    };

    const view = await render(h(Probes));
    try {
      await resize(280);
      assert.equal(latest.cols, 0);
      assert.equal(latest.wide, false);
      assert.equal(latest.projCols, 0);

      const projBeforeDrag = projRenders;
      // Enter 2 columns (416 -> 400px content).
      await resize(416);
      assert.equal(latest.cols, 2);
      assert.equal(latest.wide, true);
      assert.equal(latest.projCols, 0, "useProjectColumns(false) stays 0 in Date/State/Flat modes");
      assert.equal(projRenders, projBeforeDrag, "Date/State/Flat mode performs 0 re-renders on 400px crossing");

      // Cross 674px (2 -> 3) and 896px (3 -> 4): useWideList() stays true with 0 re-renders!
      const wideAt2 = wideRenders;
      const colsAt2 = colRenders;
      await resize(690);
      assert.equal(latest.cols, 3);
      assert.equal(latest.wide, true);
      assert.equal(colRenders, colsAt2 + 1);
      assert.equal(wideRenders, wideAt2, "useWideList performs 0 re-renders on 2 -> 3 crossing");
      assert.equal(projRenders, projBeforeDrag, "useProjectColumns(false) performs 0 re-renders on 2 -> 3 crossing");

      await resize(912);
      assert.equal(latest.cols, 4);
      assert.equal(wideRenders, wideAt2, "useWideList performs 0 re-renders on 3 -> 4 crossing");

      // Switching projectMode false -> true immediately syncs to live columns === 4!
      await view.act(async () => { setProjMode(true); });
      assert.equal(latest.projCols, 4, "useProjectColumns(true) immediately adopts live column count");

      // Exact return to 0 at 399px (415px box).
      await resize(415);
      assert.equal(latest.cols, 0);
      assert.equal(latest.wide, false);
      assert.equal(latest.projCols, 0);
    } finally {
      await view.unmount();
      sidebar.remove();
    }
  });
});

describe("Wave 3-E #3: list-window.ts persistent ResizeObserver & zero mid-drag flushSync", () => {
  test("reuses one persistent ResizeObserver across wide <-> narrow toggles and skips useRun work when disabled", async () => {
    const src = read("components/sidebar/sessions/list-window.ts");
    assert.match(src, /else if \(railsSizing\(\)\) startTransition\(show\);/, "mid-drag resize settle uses startTransition instead of flushSync");

    let scrollerEl;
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
        windowed ? "narrow" : "wide",
        windowed,
      );
      return h(
        "div",
        { ref: (el) => { scrollerEl = el; }, className: "overflow-y-auto" },
        h(
          "div",
          { id: "convList" },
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
      if (this === scrollerEl) return { top: 0, bottom: 600, height: 600, left: 0, right: 280, width: 280 };
      return origRect.call(this);
    };

    const token = Symbol("list-window-persist");
    const view = await render(h(Host, { windowed: true }));
    try {
      const obsAtMount = [...resizeObservers.instances].filter((obs) => obs.targets.has(scrollerEl));
      assert.equal(obsAtMount.length, 1, "mounts one persistent ResizeObserver");
      const firstObs = obsAtMount[0];

      // Flip narrow -> wide -> narrow while dragging: MUST keep the exact same observer instance!
      setRailSizing(token, true);
      await view.rerender(h(Host, { windowed: false }));
      measureCalls = 0;
      firstObs.callback([{ target: scrollerEl, contentRect: { width: 520, height: 600 } }], firstObs);
      assert.equal(measureCalls, 0, "persistent RO is a no-op while windowed === false");

      await view.rerender(h(Host, { windowed: true }));
      const obsAfterToggle = [...resizeObservers.instances].filter((obs) => obs.targets.has(scrollerEl));
      assert.equal(obsAfterToggle.length, 1);
      assert.equal(obsAfterToggle[0], firstObs, "reuses exact same ResizeObserver across wide <-> narrow so it stays ahead of Moves.waiting");
    } finally {
      setRailSizing(token, false);
      window.HTMLElement.prototype.getBoundingClientRect = origRect;
      await view.unmount();
    }
  });
});

describe("Wave 3-E #4: wide-window drag overscan, cached sectionTop, ListWindowContext split & FavoritesList lazy menu", () => {
  test("tightens wide overscan during railsSizing(), expands on settle, caches off-screen sectionTop, and virtualizes >=4 squares projects", async () => {
    resetWideScrollerTracker();
    startListAt(520); // 2 columns

    const makeItems = (count, squares) => Array.from({ length: count }, (_, i) => {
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
        dragging: false,
        dropGrow: null,
        wide: true,
        squares,
        actions: {
          toggle() {}, open() {}, openBoard() {}, newSession() {}, saved() {}, move() {}, showMore() {}, showLess() {},
          headerProps: () => ({}),
        },
      };
    });

    const windowState = {
      view: { groupOf: () => null, indexIn: () => -1 },
      window: { heights: { row: 30, header: 30, footer: 24 }, add: () => () => {}, reshaped() {} },
      windowed: false,
      keep: [],
    };
    const listState = {
      currentId: null,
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

    const origClientHeight = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "clientHeight");
    Object.defineProperty(window.HTMLElement.prototype, "clientHeight", {
      configurable: true,
      get() { return this.classList?.contains("overflow-y-auto") ? 600 : 0; },
    });

    const token = Symbol("wide-drag-overscan");
    try {
      assert.ok(WIDE_DRAG_OVERSCAN_PX < WIDE_OVERSCAN_PX, "drag overscan is strictly tighter than rest overscan");
      assert.equal(WIDE_SQUARES_VIRTUAL_MIN_PROJECTS, 4);

      function Host({ count, squares, sectionName }) {
        return h(
          "div",
          { className: "overflow-y-auto", style: { height: "600px" } },
          h(
            ListWindowContext.Provider,
            { value: windowState },
            h(
              ListContext.Provider,
              { value: listState },
              h(ProjectRun, { name: sectionName, filter: "", items: makeItems(count, squares) }),
            ),
          ),
        );
      }

      // Mount during active rail drag -> uses WIDE_DRAG_OVERSCAN_PX (160px) instead of 500px!
      setRailSizing(token, true);
      const view = await render(h(Host, { count: 40, squares: false, sectionName: "sec-main" }));
      const mountedDuringDrag = view.container.querySelectorAll("[data-project-id]").length;
      const spacersDuringDrag = [...view.container.querySelectorAll('[data-undrawn="projects"]')];
      const totalDuringDrag = mountedDuringDrag + spacersDuringDrag.reduce((s, el) => s + Number(el.getAttribute("data-count")), 0);
      assert.equal(totalDuringDrag, 40, "drag virtualization preserves exact total project count");

      // Settling rail drag expands cleanly to full WIDE_OVERSCAN_PX (500px)!
      await view.act(async () => { setRailSizing(token, false); });
      const mountedAtRest = view.container.querySelectorAll("[data-project-id]").length;
      assert.ok(
        mountedDuringDrag < mountedAtRest,
        `drag overscan mounts fewer off-screen cards (${mountedDuringDrag}) than rest overscan (${mountedAtRest})`,
      );
      await view.unmount();

      // Off-screen sectionTop caching: measure an off-screen 6-project squares section at y = 2000px.
      const origRect = window.HTMLElement.prototype.getBoundingClientRect;
      window.HTMLElement.prototype.getBoundingClientRect = function () {
        if (this.classList?.contains("overflow-y-auto")) return { top: 0, bottom: 600, height: 600, left: 0, right: 800, width: 800 };
        if (this.getAttribute("data-project-columns") === "grid") return { top: 2000, bottom: 2600, height: 600, left: 0, right: 800, width: 800 };
        return origRect.call(this);
      };
      try {
        const offView = await render(h(Host, { count: 6, squares: true, sectionName: "sec-offscreen" }));
        await offView.act(async () => { await wait(40); });
        assert.equal(cachedWideSectionTop("sec-offscreen"), 2000, "caches measured off-screen sectionTop by section key");
        assert.equal(offView.container.querySelectorAll("[data-project-id]").length, 0, "off-screen 6-project squares section virtualizes all 6 cards");
        await offView.unmount();

        // Remounting the off-screen section (e.g. next narrow -> wide crossing) starts with 0 mounted cards on Frame 0!
        const remounted = await render(h(Host, { count: 6, squares: true, sectionName: "sec-offscreen" }));
        assert.equal(
          remounted.container.querySelectorAll("[data-project-id]").length,
          0,
          "subsequent narrow -> wide crossing uses cached sectionTop on Frame 0 (0 off-screen cards mounted)",
        );
        await remounted.unmount();
      } finally {
        window.HTMLElement.prototype.getBoundingClientRect = origRect;
      }
    } finally {
      setRailSizing(token, false);
      if (origClientHeight) Object.defineProperty(window.HTMLElement.prototype, "clientHeight", origClientHeight);
      else delete window.HTMLElement.prototype.clientHeight;
      resetWideScrollerTracker();
    }
  });

  test("FavoritesList lazy-mounts Radix DropdownMenu strictly on open and ProjectGroupHeader uses targeted machine selector", async () => {
    globalThis.__wave3Counters.favDropdownMounts = 0;
    const view = await render(h(FavoritesList, { line: false }));
    try {
      assert.equal(globalThis.__wave3Counters.favDropdownMounts, 0, "idle FavoritesList mounts 0 Radix DropdownMenus");
      const btn = view.container.querySelector('button[aria-haspopup="menu"]');
      assert.ok(btn);
      await view.act(async () => { btn.click(); });
      assert.equal(globalThis.__wave3Counters.favDropdownMounts, 1, "clicking options button mounts DropdownMenu on demand");
      await view.act(async () => { btn.click(); });
      assert.equal(globalThis.__wave3Counters.favDropdownMounts, 0, "closing options unmounts DropdownMenu cleanly");
    } finally {
      await view.unmount();
    }

    const headerSrc = read("components/sidebar/sessions/project-group-header.tsx");
    assert.match(
      headerSrc,
      /useMachines\(\(s\) => \(remote \? findMachine\(s\.items, machineId\) : null\)\)/,
      "ProjectGroupHeader selects only its own remote machine instead of subscribing local headers to all machines",
    );
    const sessionsSrc = read("components/sidebar/sessions/sessions-list.tsx");
    assert.match(sessionsSrc, /useProjectColumns\(projectMode\)/, "SessionsList uses projectMode-gated column subscription");
    assert.match(sessionsSrc, /ListWindowContext\.Provider/, "SessionsList isolates windowing slice from row ListContext");
  });
});
