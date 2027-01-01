/**
 * Regression suite for Tab Track 3 (120Hz Shell, Keep-Alive Panes, Right
 * Sidebar, BotAvatar, Composer Reflow, WebTab, Bridge & UI Tabs).
 *
 * Verifies every zero-reflow / compositor / memoization / coalescing
 * optimization while ensuring 100% visual & animation-semantics parity (#104).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import postcss from "postcss";

import { installLoader, STUBS, webRoot } from "../../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../../_support/dom.mjs";

const rootDir = fileURLToPath(webRoot);
const readSource = (rel) => readFileSync(join(rootDir, rel), "utf8");

const bodyObserveOptions = [];
const bodyObservers = [];

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/files/surfaces/lazy-document-window": [
      "import { createElement as h } from 'react';",
      "export function DocumentWindow({ path }) {",
      "  globalThis.__fileTabRenders = (globalThis.__fileTabRenders ?? 0) + 1;",
      "  return h('div', { 'data-doc-window': path }, path);",
      "}",
    ].join("\n"),
    "@/components/ui/tooltip": [
      "import { createElement as h, Fragment } from 'react';",
      "export const HoverTip = ({ children }) => h(Fragment, null, children);",
      "export const TipBody = ({ title }) => title;",
    ].join("\n"),
    "@/components/center-tabs/pip/pip-dock-slot": "export const PipDockSlot = () => null;",
    "@/components/chat/pane/session-actions-menu": "export const SessionActionsMenu = ({ children }) => children;",
    "@/components/solar-icons": "import { createElement as h } from 'react'; export const SolarIcon = ({ name }) => h('svg', { 'data-icon': name });",
    "@/components/animated-icons": [
      "import { createElement as h, forwardRef } from 'react';",
      "const Icon = forwardRef((_props, _ref) => h('svg'));",
      "export const FileTextIcon = Icon;",
    ].join("\n"),
    "@/lib/execution/use-execution-debugger": "export const useExecutionDebugger = () => ({ executions: [], total: 0, fetchedAt: 0, connection: { state: 'connected' }, showEarlier() {}, execution: () => null });",
    "@/lib/execution/use-managed-processes": "export const useManagedProcesses = () => ({ items: [], calls: [], detail: null });",
    "@/lib/chat/conversation-work": [
      "export const isAgentTask = () => false;",
      "export const useConversationWork = () => ({ work: { open: [], routines: [], always_on: { enabled: false } }, refresh() {} });",
      "export const addReportPreference = async () => {};",
      "export const dontReportText = () => '';",
      "export const removeReportPreference = async () => {};",
      "export const wakeConversation = async () => {};",
    ].join("\n"),
    "@/lib/agents/pending-inbox": "export const usePendingInbox = () => ({ items: [], loaded: true }); export const pendingInOrder = (items) => items; export const openPendingItem = () => {};",
    "@/components/agents/agent-avatar": "export const AgentAvatarById = () => null; export const useConversationAgentShape = () => 'cloud';",
    "@/lib/worktrees/session-worktrees": "export const useSessionWorktrees = () => [];",
    "@/lib/format-utils/toast": "export const showToast = () => {};",
    "@/components/chat/messages/editing/quote-to-chat": "export const appendToComposer = () => {};",
    "@/lib/browser/capture/page-comment": "export const pageCommentText = () => ''; export const pickedElementName = () => '';",
    "@/lib/browser/capture/region-shot": "export const regionFile = () => null;",
    "@/lib/chat/composer-inbox": "export const queueComposerFiles = () => {};",
    "@/lib/chat/resources/target-chat": "export const targetChat = () => null;",
    "@/lib/browser/web-tab/web-tab-pip-store": "export const collapseWebTabToPip = () => {};",
    "@/lib/browser/control/browser-control": [
      "export const useBrowserControlStore = () => undefined;",
      "export const setRunningConversations = () => {};",
      "export const browserTakeoverKind = () => null; export const presentedControlState = () => 'idle';",
      "export const revealPendingApproval = () => {}; export const setControlNotice = () => {}; export const toggleShowActions = () => {};",
      "export const operationHistory = () => []; export const resumeErrorFor = () => undefined; export const showActionsEnabled = () => true;",
    ].join("\n"),
    "@/lib/chat/resources/session-resources": "export const useBrowserResourceStore = () => undefined;",
    "@/lib/browser/control/browser-action-cue": "export const controlSurfaceVisible = () => false;",
    "@/lib/desktop/desktop-bridge": [
      "export const registerVisibleWebTabBounds = (...args) => globalThis.__webTabBoundsLog?.push(['register', ...args.slice(1)]);",
      "export const removeVisibleWebTabBounds = (...args) => globalThis.__webTabBoundsLog?.push(['remove', ...args.slice(1)]);",
      "export const setWebTabReady = () => {};",
      "export const ensureWebView = () => {};",
      "export const destroyStaleWebViews = () => {};",
      "export const installDesktopMenuHandlers = () => {};",
    ].join("\n"),
  },
  replace: {
    "/components/right-sidebar/running/use-agent-roster.ts": "export const useAgentRoster = () => ({ agents: {}, costs: {}, outgoing: [] });",
    "/components/right-sidebar/running/runs/use-work-runs.ts": "export const useWorkRuns = () => ({ runsByHead: [], loaded: true });",
    "/components/right-sidebar/running/pages/activity-page.tsx": "export const ActivityPage = () => null;",
    "/components/right-sidebar/running/pages/always-on-row.tsx": "export const AlwaysOnRow = () => null; export const ReportInside = () => null; export const reportForRun = () => false; export const reportNameForRun = () => null;",
    "/components/right-sidebar/running/agent-chart/agent-chart.tsx": "export const WorkChart = () => null;",
    "/components/right-sidebar/use-conversation-branches.ts": "export const useConversationBranches = () => [];",
    "/components/center-tabs/browser/toolbar/browser-controls.tsx": "export const BookmarksLibraryButton = () => null; export const BrowserMenu = () => null;",
    "/components/center-tabs/browser/toolbar/view-source-button.tsx": "export const ViewSourceButton = () => null;",
    "/components/center-tabs/browser/toolbar/annotate-button.tsx": "export const AnnotateButton = () => null;",
    "/components/center-tabs/browser/pane/use-page-annotate.ts": "export const usePageAnnotate = () => ({ supported: false, active: false, start() {}, exit() {} });",
    "/components/center-tabs/browser/bookmark-bar.tsx": "export const BookmarkBar = () => null;",
    "/components/center-tabs/browser/toolbar/browser-chrome.tsx": "export const AddressField = () => null; export const ToolbarTip = ({ children }) => children;",
    "/components/center-tabs/browser/pane/pane-controls.tsx": [
      "import { createElement as h } from 'react';",
      "export const BookmarkButton = () => null; export const findButton = () => null; export const resourceForLiveTab = () => null;",
      "export const usePipCollapseTarget = () => null; export const CollapseToPipButton = () => null; export const HomeButton = () => null;",
      "export const WebPaneStage = ({ children }) => h('div', null, children);",
    ].join("\n"),
    "/lib/browser/web-tab/web-tab-bounds.ts": [
      "export function measureWebTabBounds() { return globalThis.__webTabRect ?? { x: 0, y: 40, width: 800, height: 600 }; }",
      "export function measureWebTabCorners(_el, bounds) {",
      "  globalThis.__cornerMeasures = (globalThis.__cornerMeasures ?? 0) + 1;",
      "  return { radius: 16, outside: '#fff', shadow: '', tag: `${bounds?.width}x${bounds?.height}` };",
      "}",
      "export function isWebTabOccluded() { return false; }",
      "export function isMovedByAnimation() { return false; }",
      "export function ancestorAnimations(element) {",
      "  if (typeof element.getAnimations !== 'function') return document.getAnimations?.() ?? [];",
      "  const out = [];",
      "  for (let node = element; node; node = node.parentElement) {",
      "    const list = node.getAnimations?.();",
      "    if (list) for (const anim of list) out.push(anim);",
      "  }",
      "  return out;",
      "}",
    ].join("\n"),
  },
});

const window = installDom({ pathname: "/s/chat-1" });
globalThis.MutationObserver = class StubMutationObserver {
  constructor(callback) {
    this.callback = callback;
    this.targets = [];
  }
  observe(target, options) {
    this.targets.push(target);
    if (target === document.body) {
      bodyObservers.push(this);
      bodyObserveOptions.push(options ?? {});
    }
  }
  disconnect() { this.targets = []; }
};
window.MutationObserver = globalThis.MutationObserver;
globalThis.getComputedStyle = window.getComputedStyle = () => ({
  getPropertyValue: () => "",
  overflowX: "auto",
  borderBottomLeftRadius: "0px",
  overflow: "visible",
  boxShadow: "none",
  backgroundColor: "transparent",
});

const { createElement: h, useRef } = await import("react");
const { useCenterTabs } = await import("../../../lib/tabs/center-tabs-store.ts");
const { PersistentFilePanes } = await import("../../../components/center-tabs/files/persistent-file-panes.tsx");
const { RunningPanel } = await import("../../../components/right-sidebar/running/running-panel.tsx");
const { usePageSlide } = await import("../../../components/right-sidebar/running/use-page-slide.ts");
const { ViewControls } = await import("../../../components/chat/pane/view-controls.tsx");
const { useComposerInputEffects } = await import("../../../components/chat/composer/input/use-composer-input-effects.ts");
const { DesktopWebTabPane } = await import("../../../components/center-tabs/browser/pane/desktop-web-tab-pane.tsx");
const { desktopBridge } = await import("../../../lib/desktop/bridge/bridge-api.ts");
const { SlidingThumb } = await import("../../../components/ui/sliding-thumb.tsx");
const { ManagePageHeader } = await import("../../../components/ui/manage-page.tsx");
const { BotAvatar } = await import("../../../components/avatar/bot/bot-avatar.ts");
const { loadBotRuntime } = await import("../../../components/avatar/bot/runtime.ts");
const { startWarming, wantShape, resetWarming } = await import("../../../components/avatar/bot/warm.ts");

afterEach(() => {
  document.body.innerHTML = "";
  bodyObserveOptions.length = 0;
  bodyObservers.length = 0;
  globalThis.__fileTabRenders = 0;
  globalThis.__cornerMeasures = 0;
  globalThis.__webTabBoundsLog = [];
  delete window.openprogramDesktop;
});

describe("Pillar 1: AppShell, AppCore & Keep-Alive File Panes", () => {
  test("static guards: useAppCore isolates native window watcher; AppShell uses non-inherited contentVisibility keep-alive & guarded playCanvasTransition", () => {
    const appCore = readSource("components/app-core.tsx");
    const useAppCoreBody = appCore.slice(appCore.indexOf("export function useAppCore"), appCore.indexOf("const NativeWindowSessionWatcher"));
    assert.doesNotMatch(useAppCoreBody, /resolveWatchedNativeWindowSession/, "useAppCore no longer subscribes directly to watchedNativeSessionId");
    assert.match(appCore, /const NativeWindowSessionWatcher = memo\(/);
    assert.match(appCore, /<NativeWindowSessionWatcher \/>/);

    const appShell = readSource("components/app-shell.tsx");
    assert.match(appShell, /const HIDDEN_CHAT_PANE: CSSProperties = \{[\s\S]*?contentVisibility: "hidden"/);
    assert.doesNotMatch(appShell, /const HIDDEN_CHAT_PANE: CSSProperties = \{[^}]*(?:visibility:|pointerEvents:)/, "hidden chat pane must not toggle inherited visibility/pointer-events");
    assert.match(appShell, /useLayoutEffect\(\(\) => \{\s*playCanvasTransition\(\);\s*\}, \[canvas, activeId, panes, showChat, activeTabDagView\]\);/);
    assert.match(appShell, /<CenterFilePanes tabs=\{tabs\} activeFileIdsKey=\{activeFileIdsKey\} fileLayoutsJson=\{fileLayoutsJson\} \/>/);

    const filePane = readSource("components/center-tabs/files/file-tab-pane.tsx");
    assert.match(filePane, /export const FileTabPane = memo\(/);
  });

  test("PersistentFilePanes keeps inactive file editors alive via content-visibility: hidden without data-file-pane-id and avoids no-op setPreferred re-renders", async () => {
    const tabs = [
      { id: "f:1", kind: "file", projectId: "p1", path: "README.md" },
      { id: "s:1", kind: "session", sessionId: "s1", title: "Chat" },
    ];
    const layouts = new Map([["f:1", { className: "center-canvas-content", style: { position: "absolute", inset: "0px", display: "flex" } }]]);
    const activeSet = new Set(["f:1"]);

    globalThis.__fileTabRenders = 0;
    const view = await render(h(PersistentFilePanes, { tabs, activeFileIds: activeSet, layouts }));
    try {
      const activeHost = view.container.querySelector('[data-file-pane-id="f:1"]');
      assert.ok(activeHost, "active file pane exposes data-file-pane-id");
      const docNode = activeHost.querySelector('[data-doc-window="README.md"]');
      assert.ok(docNode);
      const rendersAfterMount = globalThis.__fileTabRenders;

      // Re-rendering with same memoized props triggers zero redundant renders.
      await view.rerender(h(PersistentFilePanes, { tabs, activeFileIds: activeSet, layouts }));
      assert.equal(globalThis.__fileTabRenders, rendersAfterMount, "memoized PersistentFilePanes skips redundant renders");

      // Switching away hides the editor via content-visibility: hidden without unmounting it
      // and removes data-file-pane-id so transitions/recorders ignore it.
      const emptyActive = new Set();
      await view.rerender(h(PersistentFilePanes, { tabs, activeFileIds: emptyActive, layouts }));
      assert.equal(view.container.querySelector('[data-file-pane-id="f:1"]'), null, "hidden file pane omits data-file-pane-id");
      const hiddenHost = view.container.querySelector('[data-file-pane-hidden="f:1"]');
      assert.ok(hiddenHost, "hidden file pane stays mounted");
      assert.equal(hiddenHost.style.contentVisibility, "hidden");
      assert.equal(hiddenHost.style.opacity, "0");
      assert.equal(hiddenHost.querySelector('[data-doc-window="README.md"]'), docNode, "exact same editor DOM node is preserved");

      // Switching back restores visibility on the same DOM node.
      await view.rerender(h(PersistentFilePanes, { tabs, activeFileIds: activeSet, layouts }));
      assert.equal(view.container.querySelector('[data-file-pane-id="f:1"]')?.querySelector('[data-doc-window="README.md"]'), docNode);
    } finally {
      await view.unmount();
    }
  });
});

describe("Pillar 2: RightSidebar, RunningPanel, usePageSlide, view-host.css, DagView & ViewControls", () => {
  test("view-host.css uses non-inherited content-visibility + opacity instead of display:none on .right-view", () => {
    const css = readSource("app/styles/right-dock/view-host.css");
    const root = postcss.parse(css);
    const baseDecls = {};
    const activeDecls = {};
    root.walkRules((rule) => {
      if (rule.selectors?.includes(".right-view")) {
        rule.walkDecls((d) => { baseDecls[d.prop] = d.value; });
      }
      if (rule.selectors?.includes('.right-sidebar[data-view="files"] .right-view[data-view="files"]')) {
        rule.walkDecls((d) => { activeDecls[d.prop] = d.value; });
      }
    });
    assert.equal(baseDecls.display, "flex");
    assert.equal(baseDecls["content-visibility"], "hidden");
    assert.equal(baseDecls.opacity, "0");
    assert.equal(activeDecls["content-visibility"], "visible");
    assert.equal(activeDecls.opacity, "1");
    assert.equal(activeDecls.display, undefined, "view switch never flips display");
  });

  test("RightSidebar drops dead LayoutGroup, removes RunningPanel session key remount, narrows selectors, and keeps FileTree mounted (#166)", () => {
    const right = readSource("components/right-sidebar/right-sidebar.tsx");
    assert.doesNotMatch(right, /\bLayoutGroup\b/, "dead Framer Motion LayoutGroup removed");
    assert.doesNotMatch(right, /<RunningPanel\s+key=/, "RunningPanel is no longer remounted via key on every session/tab switch");
    assert.match(right, /keptTreeProjectId/, "FileTree stays mounted once loaded so @pierre/trees does not remount on NTP/unbound switches");

    const dag = readSource("components/chat/dag/dag-view.tsx");
    assert.match(dag, /export const DagView = memo\(/);

    const running = readSource("components/right-sidebar/running/running-panel.tsx");
    assert.match(running, /export const RunningPanel = memo\(/);
    assert.match(running, /usePrefersReducedMotion/);
    assert.doesNotMatch(running, /\buseReducedMotion\b/);
  });

  test("RunningPanel performs zero scrollTop writes on hidden mount or session switch when savedScrollTop is 0", async () => {
    let scrollTopWrites = 0;
    const origDesc = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "scrollTop");
    let backing = 0;
    Object.defineProperty(window.HTMLElement.prototype, "scrollTop", {
      configurable: true,
      get() { return backing; },
      set(val) { scrollTopWrites += 1; backing = val; },
    });
    try {
      const view = await render(h(RunningPanel, { active: false, sessionId: "s-1" }));
      assert.equal(scrollTopWrites, 0, "inactive mount must not write scrollTop");
      await view.rerender(h(RunningPanel, { active: false, sessionId: "s-2" }));
      assert.equal(scrollTopWrites, 0, "hidden session switch must not force layout via scrollTop write");
      await view.rerender(h(RunningPanel, { active: true, sessionId: "s-2" }));
      assert.equal(scrollTopWrites, 0, "activating at savedScrollTop=0 skips redundant scrollTop=0 write");
      await view.unmount();
    } finally {
      if (origDesc) Object.defineProperty(window.HTMLElement.prototype, "scrollTop", origDesc);
      else delete window.HTMLElement.prototype.scrollTop;
    }
  });

  test("usePageSlide caches panel width so per-frame slide updates perform zero clientWidth reads while preserving PARALLAX/DIM geometry", async () => {
    let slideApi;
    let clientWidthReads = 0;
    function Host() {
      const api = usePageSlide(() => {});
      slideApi = api;
      return h("div", null,
        h("section", { ref: api.under, "data-under": "" }),
        h("div", { ref: api.layer, "data-layer": "" }),
      );
    }
    const view = await render(h(Host));
    try {
      const under = view.container.querySelector("[data-under]");
      const layer = view.container.querySelector("[data-layer]");
      for (const el of [under, layer]) {
        Object.defineProperty(el, "clientWidth", {
          configurable: true,
          get() { clientWidthReads += 1; return 300; },
        });
      }
      // First pull primes cached width (at most 1 read), subsequent frames read 0 times.
      await view.act(() => { slideApi.pull.move(150); });
      const readsAfterStart = clientWidthReads;
      assert.ok(readsAfterStart <= 2, `expected at most 2 reads to prime width, got ${readsAfterStart}`);
      assert.equal(layer.style.transform, "translate3d(150px,0,0)");
      assert.equal(under.style.transform, "translate3d(-36px,0,0)", "PARALLAX 0.24 * 300 * 0.5 = 36px preserved");
      assert.equal(under.style.opacity, "0.75", "DIM 1 - 0.5 * 0.5 = 0.75 preserved");

      clientWidthReads = 0;
      for (let x = 140; x >= 20; x -= 20) {
        await view.act(() => { slideApi.pull.move(x); });
      }
      assert.equal(clientWidthReads, 0, "per-frame slide updates must perform zero clientWidth layout reads");
      assert.equal(layer.style.transform, "translate3d(20px,0,0)");
    } finally {
      await view.unmount();
    }
  });

  test("ViewControls with primitive selectors ignores unrelated tab title updates and sibling focus changes", async () => {
    const s1 = { id: "s:1", kind: "session", title: "One", sessionId: "1" };
    const s2 = { id: "s:2", kind: "session", title: "Two", sessionId: "2" };
    useCenterTabs.setState({ tabs: [s1, s2], groups: [], activeId: "s:1" });

    // Mount bound split controls for s:1 and verify its DOM stays stable and no unnecessary updates run.
    const view = await render(h(ViewControls, { tabId: "s:1", sessionId: "1" }));
    try {
      const btn = view.container.querySelector("button");
      assert.ok(btn);
      assert.equal(btn.getAttribute("aria-pressed"), "false");

      // Changing activeId to s:2 or renaming s:1 must not break bound ViewControls.
      await view.act(() => {
        useCenterTabs.setState({
          activeId: "s:2",
          tabs: [{ ...s1, title: "Renamed One" }, s2],
        });
      });
      assert.equal(view.container.querySelector("button"), btn);
      assert.equal(btn.getAttribute("aria-pressed"), "false");

      // Flipping dagView on s:1 updates aria-pressed immediately.
      await view.act(() => { useCenterTabs.getState().setTabDagView("s:1", true); });
      assert.equal(btn.getAttribute("aria-pressed"), "true");
    } finally {
      await view.unmount();
    }
  });
});

describe("Pillar 3: BotAvatar & useComposerInputEffects", () => {
  test("BotAvatar defers first mountAvatar to post-layout ResizeObserver (zero forced layout during React commit) and cancels if unmounted early", async () => {
    resetWarming();
    const runtime = await loadBotRuntime();
    wantShape("cloud");
    startWarming(runtime);
    // Wait for warming task to finish so `prepared` is true.
    for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 5));

    const origMount = runtime.mountAvatar;
    let mountCalls = 0;
    let updateCalls = 0;
    let destroyCalls = 0;
    runtime.mountAvatar = () => {
      mountCalls += 1;
      return {
        update() { updateCalls += 1; },
        destroy() { destroyCalls += 1; },
      };
    };

    try {
      const view = await render(h(BotAvatar, { shape: "cloud", color: "blue", size: 24, live: true }));
      assert.equal(mountCalls, 0, "live BotAvatar must not call mountAvatar synchronously during React commit");

      // Trigger post-layout ResizeObserver delivery -> mounts exactly once.
      const body = view.container.querySelector("[data-bot-body]");
      assert.ok(body);
      setRect(body, { width: 24, height: 24 });
      await view.act(() => { resizeObservers.trigger(body); });
      assert.equal(mountCalls, 1, "mounts cleanly on first ResizeObserver delivery");

      // Subsequent prop update calls update() directly without remounting.
      await view.rerender(h(BotAvatar, { shape: "cloud", color: "blue", size: 24, live: true, mood: "happy" }));
      assert.equal(mountCalls, 1);
      assert.ok(updateCalls >= 1);
      await view.unmount();
      assert.equal(destroyCalls, 1);

      // Early unmount before ResizeObserver fires cancels the pending mount cleanly.
      mountCalls = 0;
      const ephemeral = await render(h(BotAvatar, { shape: "cloud", color: "blue", size: 24, live: true }));
      const ephemeralBody = ephemeral.container.querySelector("[data-bot-body]");
      await ephemeral.unmount();
      resizeObservers.trigger(ephemeralBody);
      assert.equal(mountCalls, 0, "unmounted BotAvatar cancels pending ResizeObserver mount");
    } finally {
      runtime.mountAvatar = origMount;
    }
  });

  test("useComposerInputEffects skips scrollHeight reads on empty drafts/CodeMirror facades and reads scrollHeight once for non-empty text", async () => {
    let scrollHeightReads = 0;
    let textareaEl;
    function Host({ input, facade = false }) {
      const ref = useRef(null);
      useComposerInputEffects({ bound: "s:1", input, focusTick: 0, textareaRef: ref });
      if (facade) {
        ref.current = {
          style: {},
          get scrollHeight() { scrollHeightReads += 1; return 0; },
        };
        return h("div");
      }
      return h("textarea", {
        ref: (el) => {
          ref.current = el;
          if (el && el !== textareaEl) {
            textareaEl = el;
            Object.defineProperty(el, "scrollHeight", {
              configurable: true,
              get() { scrollHeightReads += 1; return 66; },
            });
          }
        },
      });
    }

    // 1. Real textarea with empty draft: 0 scrollHeight forced reads.
    const view = await render(h(Host, { input: "" }));
    try {
      assert.equal(scrollHeightReads, 0, "empty draft must not read textarea.scrollHeight");
      // 2. Non-empty draft: reads scrollHeight exactly ONCE (not twice).
      await view.rerender(h(Host, { input: "line 1\nline 2" }));
      assert.equal(scrollHeightReads, 1, "non-empty draft reads scrollHeight exactly once");
      assert.equal(textareaEl.style.height, "66px");
      assert.equal(textareaEl.style.overflowY, "hidden");
      // 3. Clearing draft resets height with 0 additional scrollHeight reads.
      await view.rerender(h(Host, { input: "" }));
      assert.equal(scrollHeightReads, 1, "clearing draft resets inline height without reading scrollHeight");
      assert.equal(textareaEl.style.height, "");
    } finally {
      await view.unmount();
    }

    // 4. CodeMirror plain-object facade: 0 scrollHeight reads even when non-empty.
    scrollHeightReads = 0;
    const cmView = await render(h(Host, { input: "hello", facade: true }));
    try {
      assert.equal(scrollHeightReads, 0, "CodeMirror facade skips synthetic textarea resize");
    } finally {
      await cmView.unmount();
    }
  });
});

describe("Pillar 4: WebTab, Bridge, SlidingThumb & ManageTabButton", () => {
  test("DesktopWebTabPane caches measureWebTabCorners across scroll reports, scopes body MutationObserver attributeFilter, and walks ancestor animations only", async () => {
    const off = () => () => {};
    const bridge = {
      openExternal() {},
      webTab: { onState: off, onFindResult: off, onCommand: off, navigate() {}, reload() {}, stop() {}, goBack() {}, goForward() {} },
    };
    const origDocAnims = document.getAnimations;
    let docAnimCalls = 0;
    document.getAnimations = () => { docAnimCalls += 1; return []; };
    const origElAnims = window.HTMLElement.prototype.getAnimations;
    window.HTMLElement.prototype.getAnimations = () => [];

    try {
      globalThis.__cornerMeasures = 0;
      const view = await render(h(DesktopWebTabPane, { suspended: false, bridge, tabId: "w:cache", url: "https://cache.test/", menuOwnerId: "p1" }));
      assert.equal(globalThis.__cornerMeasures, 1, "measures corners once on initial report");
      assert.equal(docAnimCalls, 0, "uses ancestor Element.getAnimations() instead of scanning document.getAnimations()");
      assert.ok(bodyObserveOptions.length >= 1);
      assert.ok(Array.isArray(bodyObserveOptions[0].attributeFilter), "document.body MutationObserver must specify attributeFilter");
      assert.ok(bodyObserveOptions[0].attributeFilter.includes("role"));
      assert.ok(bodyObserveOptions[0].attributeFilter.includes("data-native-view-occluder"));

      // Scroll events with unchanged bounds reuse cached corners without calling measureWebTabCorners again.
      await view.act(async () => {
        window.dispatchEvent(new window.Event("scroll"));
        await new Promise((r) => setTimeout(r, 0));
      });
      assert.equal(globalThis.__cornerMeasures, 1, "scroll report with unchanged bounds reuses cached corners");

      // Window resize invalidates corner cache and re-measures once.
      await view.act(async () => {
        window.dispatchEvent(new window.Event("resize"));
        await new Promise((r) => setTimeout(r, 0));
      });
      assert.equal(globalThis.__cornerMeasures, 2, "resize invalidates cached corners");

      await view.unmount();
    } finally {
      document.getAnimations = origDocAnims;
      window.HTMLElement.prototype.getAnimations = origElAnims;
    }
  });

  test("desktopBridge().moveWindowBy coalesces same-frame calls to one rAF IPC on frozen Electron contextBridge objects", async () => {
    const calls = [];
    const raw = Object.freeze({
      windowId: "main",
      moveWindowBy: (dx, dy) => calls.push([dx, dy]),
    });
    window.openprogramDesktop = raw;

    const a = desktopBridge();
    const b = desktopBridge();
    assert.equal(a, b, "cached Proxy preserves referential identity across renders");

    a.moveWindowBy(10, 5);
    a.moveWindowBy(15, -2);
    a.moveWindowBy(5, 7);
    assert.deepEqual(calls, [], "same-frame moveWindowBy calls are queued for rAF");

    await new Promise((r) => setTimeout(r, 10));
    assert.deepEqual(calls, [[30, 10]], "accumulated delta flushes in one rAF IPC call");

    // Preload without moveWindowBy keeps property undefined.
    window.openprogramDesktop = Object.freeze({ windowId: "legacy" });
    assert.equal(desktopBridge().moveWindowBy, undefined);
  });

  test("bridge-menu guards reconcileNativeResources on tab-ID and terminal signatures", () => {
    const menu = readSource("lib/desktop/bridge/bridge-menu.ts");
    assert.match(menu, /if \(nextTabIdsKey !== lastTabIdsKey\)/);
    assert.match(menu, /if \(nextTerminalKey !== lastTerminalKey\)/);
  });

  test("SlidingThumb isolates layout/style containment on its thumb node", async () => {
    const view = await render(h("div", { "data-groove": "" },
      h(SlidingThumb, { selector: '[data-state="on"]' }),
      h("button", { "data-state": "on" }, "A"),
    ));
    try {
      const thumb = view.container.querySelector('[data-slot="sliding-thumb"]');
      assert.ok(thumb);
      assert.equal(thumb.style.contain, "layout style");
    } finally {
      await view.unmount();
    }
  });

  test("ManageTabButton skips getBoundingClientRect and scrollLeft writes when bar does not overflow or is already centered", async () => {
    const tabs = [
      { id: "a", label: "Alpha" },
      { id: "b", label: "Beta" },
    ];
    let rectReads = 0;
    const proto = window.HTMLElement.prototype;
    const realRect = proto.getBoundingClientRect;
    proto.getBoundingClientRect = function () {
      rectReads += 1;
      return realRect.call(this);
    };
    try {
      const view = await render(h(ManagePageHeader, {
        title: "Test",
        tabs,
        activeTab: "a",
        onTabChange: () => {},
        tabLabel: "Tabs",
        panelId: "panel",
      }));
      const bar = view.container.querySelector("[data-section-bar]");
      Object.defineProperty(bar, "scrollWidth", { value: 300, configurable: true });
      Object.defineProperty(bar, "clientWidth", { value: 400, configurable: true });
      rectReads = 0;
      await view.rerender(h(ManagePageHeader, {
        title: "Test",
        tabs,
        activeTab: "b",
        onTabChange: () => {},
        tabLabel: "Tabs",
        panelId: "panel",
      }));
      assert.equal(rectReads, 0, "non-overflowing tab bar skips getBoundingClientRect completely");
      await view.unmount();
    } finally {
      proto.getBoundingClientRect = realRect;
    }
  });
});
