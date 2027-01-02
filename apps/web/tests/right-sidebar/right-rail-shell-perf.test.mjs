/** Regression tests for WP-R1: Right Sidebar shell containment, Shadow-DOM &
 *  inactive-tab overlay scrollbar skipping, memoized/dormant inactive views,
 *  Frame-0 rail-motion deferral, xterm fit/theme gating, and Overview view
 *  persistence (#335). */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render, resizeObservers } from "../_support/dom.mjs";

let wsRequests = [];
let mockSocketListeners = new Set();
const mockSocket = {
  readyState: 1,
  sent: [],
  send(payload) { this.sent.push(payload); },
  addEventListener(type, fn) { if (type === "message") mockSocketListeners.add(fn); },
  removeEventListener(type, fn) { if (type === "message") mockSocketListeners.delete(fn); },
};

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/ws/ws-request": [
      "export async function wsRequest(action, payload) {",
      "  (globalThis.__wpR1WsRequests ||= []).push({ action, payload });",
      "  return { session_id: payload?.session_id ?? null, outputs: [], sources: [], subagents: [] };",
      "}",
    ].join("\n"),
    "@/lib/net/ws/socket": "export const getSocket = () => globalThis.__wpR1MockSocket;",
    "@/lib/net/ws/changes": "export const onReconnected = () => () => {}; export const useChanged = () => {};",
    "@/lib/files/files-shared": "export const useCurrentProject = () => null;",
    "@/components/chat/composer/inspect-sub-agent": "export const inspectSubAgent = async () => {};",
    "@/components/center-tabs/pages/terminal-context-menu": "export const TerminalContextMenu = ({ children }) => children;",
    "@/components/applications/export-dialog": "export const ExportDialog = () => null; export const exportable = () => false;",
    "@/components/applications/application-rows": "export const applicationRows = () => [];",
    "@/components/ui/folder-picker": "export const useFolderPicker = () => ({ pickFolder: async () => null, folderPickerDialog: null });",
    "@/lib/net/application-list": "export const getApplicationList = () => ({ applications: [], builtin: [], loaded: true }); export const useApplicationList = () => ({ applications: [], builtin: [], loaded: true }); export const refreshApplications = async () => [];",
    "@/lib/execution/use-managed-processes": "export const useManagedProcesses = (active) => { (globalThis.__wpR1ProcessHookCalls ||= []).push(Boolean(active)); return { items: [], calls: [], detail: null, loaded: true, stale: false, refresh: async () => true }; };",
    "@/lib/desktop/desktop-bridge": "export const desktopBridge = () => null; export const retryRestoreWebTab = async () => {};",
    "@/lib/browser/web-tab/web-page-management": "export const revealExistingWebTab = () => {};",
    "@/lib/browser/web-tab/web-resource-thumbnails": [
      "export const pruneWebResourceThumbnails = () => {};",
      "export const refreshWebResourceThumbnail = () => {};",
      "export const useWebResourceThumbnails = (sel) => sel({ shots: {} });",
      "export const watchWebResourceThumbnails = () => () => {};",
    ].join("\n"),
    "@/components/session-resources/application-resource": "export const ApplicationResourceView = () => null;",
    "@/components/session-resources/add-resource-menu": "export const AddResourceMenu = () => null;",
    "@/components/chat/messages/bubbles/markdown": "export const renderMarkdown = (s) => s; export const useMarkdownReady = () => true;",
    "@/components/chat/messages/execution/llm-node-content": "export const LlmNodeContent = () => null;",
    "@/components/chat/messages/execution/gui-tool-view": "export const guiToolView = () => null;",
    "@/components/right-sidebar/running/gui-tool-detail": "export const GuiToolDetail = () => null;",
  },
  replace: {
    "/application-resource.tsx": "export const ApplicationResourceView = () => null;",
    "/add-resource-menu.tsx": "export const AddResourceMenu = () => null;",
    "/audio-recorder.ts": "export class AudioRecorder {}",
  },
});

installDom();
const { window, document } = globalThis;
globalThis.__wpR1WsRequests = wsRequests;
globalThis.__wpR1MockSocket = mockSocket;
globalThis.__wpR1ProcessHookCalls = [];
if (typeof globalThis.WebSocket === "undefined") {
  globalThis.WebSocket = { OPEN: 1 };
}
if (typeof globalThis.getComputedStyle !== "function") {
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    color: "rgb(20, 20, 20)",
    borderTopRightRadius: "0px",
    borderBottomRightRadius: "0px",
    zIndex: "auto",
    position: "static",
    display: "block",
    getPropertyValue: (prop) => (prop === "--font-mono" ? "JetBrains Mono" : ""),
  });
}

const { createElement: h } = await import("react");
const { isHiddenBox, attachOverlayScrollbar } = await import("../../lib/runtime-bridge/dom/scrollbar.ts");
const { setRailSizing, setRailTransitioning } = await import("../../lib/tabs/canvas/rail-motion.ts");
const { useRailPanelActivity } = await import("../../components/right-sidebar/use-deferred-rail-active.ts");
const { SessionOverviewPanel } = await import("../../components/right-sidebar/overview/session-overview-panel.tsx");
const { SessionResourcesPanel } = await import("../../components/session-resources/session-resources-panel.tsx");
const { DetailPanel, SessionViewSwitch } = await import("../../components/right-sidebar/detail-panel.tsx");
const { ContextCommitTimeline } = await import("../../components/right-sidebar/context-commit-timeline/index.tsx");
const { observeTerminalFit, observeTerminalTheme, terminalTheme } = await import("../../components/session-resources/terminal-resources.tsx");
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");

const readSource = (rel) => readFileSync(new URL(`../../${rel}`, import.meta.url), "utf8");
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const REACT_MEMO_TYPE = Symbol.for("react.memo");

afterEach(() => {
  wsRequests.length = 0;
  mockSocket.sent.length = 0;
  mockSocketListeners.clear();
  globalThis.__wpR1ProcessHookCalls.length = 0;
  for (const el of [...document.querySelectorAll(".overlay-thumb")]) el.remove();
});

describe("WP-R1 CSS containment, dead-CSS cleanup, and memo boundaries", () => {
  test("right-sidebar view host, views, and panel scrollers declare contain: layout style and drop dead popoutWrap grid transitions", () => {
    const viewHost = readSource("app/styles/right-dock/view-host.css");
    assert.match(viewHost, /\.right-view-host\s*\{[^}]*contain:\s*layout style;/);
    assert.match(viewHost, /\.right-view\s*\{[^}]*contain:\s*layout style;/);
    assert.match(viewHost, /\.right-file-tree-host\s*\{[^}]*contain:\s*layout style;/);

    const detail = readSource("app/styles/right-dock/detail.css");
    assert.match(detail, /\.detail-body\s*\{[^}]*contain:\s*layout style;/);

    const resourcesCss = readSource("components/session-resources/session-resources.module.css");
    assert.match(resourcesCss, /\.list\s*\{[^}]*contain:\s*layout style;/);
    assert.match(resourcesCss, /\.dot\s*\{[^}]*background:\s*var\(--accent-blue\);/);
    assert.doesNotMatch(resourcesCss, /var\(--accent\)/);

    const rightTsx = readSource("components/right-sidebar/right-sidebar.tsx");
    assert.match(rightTsx, /px-\[8px\] pt-\[8px\] isolate/);
    assert.doesNotMatch(rightTsx, /<ActivePill[^>]*bg-bg-hover/);
    assert.match(rightTsx, /<ActivePill layoutId="right-sidebar-nav-active" className="bg-bg-selected"/);
    assert.match(rightTsx, /<SidebarNotice>[\s\S]*?Bind a project to browse files/);

    const overviewTsx = readSource("components/right-sidebar/overview/session-overview-panel.tsx");
    assert.doesNotMatch(overviewTsx, /text\("Overview",\s*"概览"\)/);
    assert.match(overviewTsx, /overflow-y-auto px-2 pb-4/);

    const resourcesTsx = readSource("components/session-resources/session-resources-panel.tsx");
    assert.match(resourcesTsx, /<SidebarNotice>\{text\("Open a conversation to see its resources\."/);
    assert.doesNotMatch(resourcesTsx, /\btitle=\{/);
    assert.match(resourcesTsx, /<HoverTip label=/);

    const timelineCss = readSource("components/right-sidebar/context-commit-timeline/styles.module.css");
    assert.doesNotMatch(timelineCss, /\.popoutWrap\b/);
    assert.doesNotMatch(timelineCss, /grid-template-rows/);
    assert.match(timelineCss, /\.popout\s*\{[^}]*padding:\s*4px;/);
  });

  test("Overview, Resources, Detail, SessionViewSwitch, and ContextCommitTimeline are wrapped in React.memo", () => {
    for (const [name, comp] of [
      ["SessionOverviewPanel", SessionOverviewPanel],
      ["SessionResourcesPanel", SessionResourcesPanel],
      ["DetailPanel", DetailPanel],
      ["SessionViewSwitch", SessionViewSwitch],
      ["ContextCommitTimeline", ContextCommitTimeline],
    ]) {
      assert.equal(comp.$$typeof, REACT_MEMO_TYPE, `${name} must be memoized`);
    }
  });
});

describe("WP-R1 Overlay scrollbar Shadow-DOM & inactive .right-view skipping", () => {
  test("isHiddenBox crosses ShadowRoot.host and detects collapsed [data-rail-hidden], [data-hidden], and inactive .right-view tabs with zero layout reads", async () => {
    const sidebar = document.createElement("aside");
    sidebar.className = "sidebar right-sidebar";
    sidebar.setAttribute("data-view", "overview");

    const host = document.createElement("div");
    host.className = "right-view-host rail-open-only rail-open-width";

    const filesView = document.createElement("div");
    filesView.className = "right-view";
    filesView.setAttribute("data-view", "files");

    const treeHost = document.createElement("div");
    treeHost.className = "right-file-tree-host";

    const treeContainer = document.createElement("div");
    // Simulate @pierre/trees <file-tree-container> shadow root + virtualized scroller.
    const shadowScroll = document.createElement("div");
    const fakeShadowRoot = { nodeType: 11, host: treeContainer };
    Object.defineProperty(shadowScroll, "parentElement", { configurable: true, get: () => null });
    Object.defineProperty(shadowScroll, "parentNode", { configurable: true, get: () => fakeShadowRoot });
    Object.defineProperty(shadowScroll, "isConnected", { configurable: true, get: () => treeContainer.isConnected });

    const overviewView = document.createElement("div");
    overviewView.className = "right-view";
    overviewView.setAttribute("data-view", "overview");
    const overviewScroll = document.createElement("div");
    overviewView.append(overviewScroll);

    treeHost.append(treeContainer);
    filesView.append(treeHost);
    host.append(filesView, overviewView);
    sidebar.append(host);
    document.body.append(sidebar);

    try {
      // Inactive Files view (sidebar is on "overview") -> shadowScroll hidden, overviewScroll visible.
      assert.equal(isHiddenBox(shadowScroll), true, "shadow scroller inside inactive .right-view is hidden");
      assert.equal(isHiddenBox(overviewScroll), false, "active .right-view scroller is visible");

      // Switch active view to "files" -> shadowScroll visible, overviewScroll hidden.
      sidebar.setAttribute("data-view", "files");
      assert.equal(isHiddenBox(shadowScroll), false, "shadow scroller becomes visible when files view is active");
      assert.equal(isHiddenBox(overviewScroll), true, "overview scroller becomes hidden when files view is active");

      // Collapse right rail ([data-rail-hidden] on .right-view-host) -> shadowScroll hidden across shadow boundary!
      host.setAttribute("data-rail-hidden", "");
      assert.equal(isHiddenBox(shadowScroll), true, "shadow scroller sees [data-rail-hidden] across ShadowRoot.host");
      host.removeAttribute("data-rail-hidden");
      assert.equal(isHiddenBox(shadowScroll), false);

      // Hide file tree host ([data-hidden]) -> shadowScroll hidden!
      treeHost.setAttribute("data-hidden", "");
      assert.equal(isHiddenBox(shadowScroll), true, "shadow scroller sees .right-file-tree-host[data-hidden]");
      treeHost.removeAttribute("data-hidden");

      // Verify attachOverlayScrollbar performs 0 getBoundingClientRect calls while hidden on another tab!
      let rectReads = 0;
      Object.assign(shadowScroll, { scrollHeight: 1200, clientHeight: 400, scrollTop: 0 });
      shadowScroll.getBoundingClientRect = () => {
        rectReads += 1;
        return { top: 0, left: 0, right: 280, bottom: 400, width: 280, height: 400 };
      };
      sidebar.setAttribute("data-view", "overview");
      const detach = attachOverlayScrollbar(shadowScroll);
      try {
        shadowScroll.dispatchEvent(new window.Event("overlay-scrollbar:measure"));
        window.dispatchEvent(new window.Event("resize"));
        await wait(160);
        assert.equal(rectReads, 0, "hidden shadow scroller performs 0 getBoundingClientRect reads on resize/measure");
      } finally {
        detach();
      }
    } finally {
      sidebar.remove();
    }
  });
});

describe("WP-R1 Frame-0 rail-motion deferral, close fade preservation, and inactive gating", () => {
  test("useRailPanelActivity defers open past railsMoving(), preserves close fade across transition, and drops live state on settle", async () => {
    const token = Symbol("rail-open-close");
    let state;
    function Probe({ active }) {
      state = useRailPanelActivity(active);
      return h("div", { "data-live": String(state.live), "data-keep": String(state.keepRendered) });
    }

    // 1. Mount inactive.
    const view = await render(h(Probe, { active: false }));
    try {
      assert.deepEqual(state, { live: false, keepRendered: false });

      // 2. Start rail open transition -> Frame 0 stays deferred until settle!
      setRailTransitioning(token, true);
      await view.rerender(h(Probe, { active: true }));
      assert.deepEqual(state, { live: false, keepRendered: false }, "Frame 0 of open during rail transition defers heavy activation");

      // Settle rail transition -> activates cleanly!
      setRailTransitioning(token, false);
      await view.act(async () => { await wait(35); });
      assert.deepEqual(state, { live: true, keepRendered: true }, "activates cleanly after onViewportMotionSettle");

      // 3. Start rail close transition -> drops live immediately, keeps rendered through fade!
      setRailTransitioning(token, true);
      await view.rerender(h(Probe, { active: false }));
      assert.deepEqual(state, { live: false, keepRendered: true }, "close fade keeps view rendered while stopping live work");

      // Settle close -> releases rendered state!
      setRailTransitioning(token, false);
      await view.act(async () => { await wait(35); });
      assert.deepEqual(state, { live: false, keepRendered: false }, "drops rendered state once close settles");
    } finally {
      setRailTransitioning(token, false);
      await view.unmount();
    }
  });

  test("SessionOverviewPanel skips WS fetch during Frame-0 rail open and runs once settled", async () => {
    const token = Symbol("overview-open");
    useSessionStore.setState({
      rowsByView: { "s-ov": { m1: { id: "m1", role: "assistant", blocks: [] } } },
      messageOrder: { "s-ov": ["m1"] },
    });

    const view = await render(h(SessionOverviewPanel, { sessionId: "s-ov", active: false }));
    try {
      assert.equal(wsRequests.length, 0, "inactive Overview fires 0 WS requests");
      setRailTransitioning(token, true);
      await view.rerender(h(SessionOverviewPanel, { sessionId: "s-ov", active: true }));
      await view.act(async () => { await wait(10); });
      assert.equal(wsRequests.length, 0, "Overview defers get_session_artifacts while right rail is opening");

      setRailTransitioning(token, false);
      await view.act(async () => { await wait(40); });
      assert.equal(wsRequests.filter((r) => r.action === "get_session_artifacts").length, 1, "fetches once after rail open settles");
    } finally {
      setRailTransitioning(token, false);
      await view.unmount();
    }
  });

  test("ContextCommitTimeline detaches its global WebSocket listener and skips refreshes when inactive", async () => {
    useSessionStore.setState({ currentSessionId: "s-ctx", wsStatus: "open", runningTasks: {} });
    const view = await render(h(ContextCommitTimeline, { active: false }));
    try {
      assert.equal(mockSocketListeners.size, 0, "inactive ContextCommitTimeline attaches 0 WS message listeners");
      assert.equal(mockSocket.sent.length, 0, "inactive ContextCommitTimeline sends 0 WS refreshes");

      await view.rerender(h(ContextCommitTimeline, { active: true }));
      await view.act(async () => { await wait(40); });
      assert.equal(mockSocketListeners.size, 1, "active ContextCommitTimeline attaches WS listener");
      assert.ok(mockSocket.sent.some((s) => s.includes("list_context_commits")), "active ContextCommitTimeline refreshes commits");

      await view.rerender(h(ContextCommitTimeline, { active: false }));
      await view.act(async () => { await wait(10); });
      assert.equal(mockSocketListeners.size, 0, "deactivated ContextCommitTimeline detaches WS listener cleanly");
    } finally {
      await view.unmount();
    }
  });

  test("SessionResourcesPanel stays dormant when inactive (0 process polls and 0 store re-renders on tab churn)", async () => {
    useCenterTabs.setState({ tabs: [{ id: "t1", kind: "session", sessionId: "s-res", title: "Chat" }], activeId: "t1", groups: [] });
    const view = await render(h(SessionResourcesPanel, { sessionId: "s-res", active: false }));
    try {
      assert.equal(globalThis.__wpR1ProcessHookCalls.length, 0, "dormant Resources panel never mounts SessionResourceList hooks");
      await view.act(async () => {
        useCenterTabs.setState({
          tabs: [
            { id: "t1", kind: "session", sessionId: "s-res", title: "Renamed" },
            { id: "t2", kind: "session", sessionId: "s-res-2", title: "Other" },
          ],
        });
      });
      assert.equal(globalThis.__wpR1ProcessHookCalls.length, 0, "unrelated tab updates do not wake dormant Resources panel");
    } finally {
      await view.unmount();
    }
  });
});

describe("WP-R1 Terminal fit gating, batched/cached terminalTheme, and Overview persistence", () => {
  test("observeTerminalFit defers fit() across viewportMoving() drag pixels, ignores 0x0 and unchanged boxes, and flushes once on settle", async () => {
    const token = Symbol("term-drag");
    const host = document.createElement("div");
    document.body.append(host);
    let fits = 0;
    const stop = observeTerminalFit(host, () => { fits += 1; }, () => false);
    const triggerSize = (width, height) => {
      for (const obs of resizeObservers.instances) {
        if (obs.targets.has(host)) {
          obs.callback([{ target: host, contentRect: { width, height } }], obs);
        }
      }
    };
    try {
      // 0x0 hidden pane -> ignored.
      triggerSize(0, 0);
      assert.equal(fits, 0);

      // Initial rest resize -> fits once.
      triggerSize(300, 220);
      assert.equal(fits, 1);

      // Same size again -> ignored.
      triggerSize(300, 220);
      assert.equal(fits, 1);

      // Continuous drag pixels during viewportMoving() -> 0 mid-drag fits!
      setRailSizing(token, true);
      for (const w of [340, 380, 420, 460, 500, 544]) {
        triggerSize(w, 220);
      }
      assert.equal(fits, 1, "0 xterm fit.fit() calls mid-drag while viewportMoving() is true");

      // Settle -> flushes exactly once!
      setRailSizing(token, false);
      await wait(40);
      assert.equal(fits, 2, "flushes exactly one fit.fit() after viewport motion settles");
    } finally {
      setRailSizing(token, false);
      stop();
      host.remove();
    }
  });

  test("terminalTheme batches all 21 probes into 1 mount, caches across identical signatures, and observeTerminalTheme ignores non-stylesheet <head> mutations", async () => {
    let bodyAppends = 0;
    const origAppend = document.body.append.bind(document.body);
    document.body.append = (...nodes) => {
      bodyAppends += 1;
      return origAppend(...nodes);
    };
    try {
      // Force fresh theme signature.
      document.documentElement.setAttribute("data-theme", "wp-r1-dark");
      const t1 = terminalTheme();
      assert.equal(bodyAppends, 1, "all 21 color probes mount under 1 single host node");
      assert.equal(t1.background, "rgb(20, 20, 20)");
      assert.equal(Object.keys(t1).length, 21);

      // Second call under identical signature hits cache with 0 DOM appends.
      const t2 = terminalTheme();
      assert.equal(t2, t1, "same theme signature returns cached ITheme");
      assert.equal(bodyAppends, 1, "cache hit performs 0 DOM probes");

      // observeTerminalTheme ignores <title>/<meta> mutations in <head>, reacts to data-theme change.
      let themeWrites = 0;
      const fakeTerminal = {
        options: new Proxy({}, {
          set(obj, prop, val) {
            if (prop === "theme") themeWrites += 1;
            obj[prop] = val;
            return true;
          },
        }),
      };
      const stop = observeTerminalTheme(() => fakeTerminal, () => false);
      try {
        const meta = document.createElement("meta");
        document.head.append(meta);
        await wait(30);
        assert.equal(themeWrites, 0, "non-stylesheet <head> mutation does not recompute terminal theme");
        meta.remove();

        document.documentElement.setAttribute("data-theme", "wp-r1-light");
        await wait(30);
        assert.equal(themeWrites, 1, "theme attribute change updates terminal theme once");

        document.documentElement.setAttribute("data-theme-style", "high-contrast");
        await wait(30);
        assert.equal(themeWrites, 2, "data-theme-style invalidates cached terminal theme");
        document.documentElement.setAttribute("data-font", "mono");
        await wait(30);
        assert.equal(themeWrites, 3, "data-font invalidates cached terminal theme");
        document.documentElement.setAttribute("data-custom-css", "1");
        await wait(30);
        assert.equal(themeWrites, 4, "data-custom-css invalidates cached terminal theme");
      } finally {
        stop();
      }
    } finally {
      document.body.append = origAppend;
      document.documentElement.removeAttribute("data-theme");
      document.documentElement.removeAttribute("data-theme-style");
      document.documentElement.removeAttribute("data-font");
      document.documentElement.removeAttribute("data-custom-css");
    }
  });

  test("session-store VALID_VIEWS persists 'overview' across rightDock updates", () => {
    const storeSrc = readSource("lib/session-store/index.ts");
    assert.match(storeSrc, /VALID_VIEWS\s*=\s*new Set\([^)]*"overview"/);
    useSessionStore.getState().setRightDockView("overview");
    assert.equal(useSessionStore.getState().rightDock.view, "overview");
    assert.equal(globalThis.localStorage.getItem("rightSidebarView"), "overview");
  });
});
