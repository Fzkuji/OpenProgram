import assert from "node:assert/strict";
import test from "node:test";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";
import { parseHTML } from "linkedom";

import { scratchDir } from "../../scratch-dir.mjs";

const webPath = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const dir = scratchDir(webPath, "resources-test");
const bundle = join(dir, "panel.mjs");
await build({
  absWorkingDir: webPath,
  stdin: { contents: `
    export { SessionResourcesPanel } from "./components/session-resources/session-resources-panel";
    export { useCenterTabs } from "./lib/tabs/center-tabs-store";
    export { useWebTabPip } from "./lib/browser/web-tab/web-tab-pip-store";
    export { topLevelTabs } from "./lib/browser/web-tab/web-page-management";
    export { resetBrowserResources, getPreviewPreference, hideResourcePreview } from "./lib/chat/resources/session-resources";
    export { useBrowserControlStore, resetBrowserControl } from "./lib/browser/control/browser-control";
    export { useTerminalResources } from "./lib/desktop/terminal-resources";
    export { setLocale } from "./lib/i18n";
    export { executeInterface } from "./lib/framework/commands";
  `, resolveDir: webPath },
  bundle: true, format: "esm", jsx: "automatic", outfile: bundle,
  packages: "external", platform: "node", tsconfig: join(webPath, "tsconfig.json"),
  loader: { ".css": "empty" },
  plugins: [{ name: "panel-services", setup(b) {
    b.onResolve({ filter: /^(next\/navigation|next\/dynamic|@\/lib\/chat\/resources\/use-session-resources|@\/lib\/execution\/use-managed-processes)$/ }, a => ({ path: a.path, namespace: "test-services" }));
    b.onResolve({ filter: /desktop-bridge/ }, () => ({ path: "desktop-bridge", namespace: "test-services" }));
    b.onLoad({ filter: /.*/, namespace: "test-services" }, a => {
      if (a.path === "next/navigation") {
        return { contents: "export const useRouter = () => ({ push() {} });" };
      }
      if (a.path === "next/dynamic") {
        return { contents: "export default () => () => null;" };
      }
      if (a.path === "@/lib/execution/use-managed-processes") {
        return { contents: `export const useManagedProcesses = () => globalThis.managedProcesses || { items: [], calls: [], detail: null, loaded: true, stale: false, refresh: async () => true };` };
      }
      if (a.path === "desktop-bridge") {
        return { contents: `
          export function desktopBridge() { return globalThis.openprogramDesktop || { windowId: "main" }; }
          export const useDesktopBridge = desktopBridge;
          export function retryRestoreWebTab(bridge, tabId) {
            (globalThis.retryRestoreCalls ||= []).push(tabId);
            return globalThis.retryRestoreResult
              ? globalThis.retryRestoreResult(bridge, tabId)
              : Promise.resolve();
          }
          export function surfaceOriginForChat() { return undefined; }
          export function surfaceRefForChat() { return null; }
          export function wakeShownWebViews() {}
        ` };
      }
      return { contents: `export const useSessionResources = () => globalThis.resourceBackend || { rows: [], currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true };` };
    });
  }}],
});
const { window } = parseHTML("<html><body></body></html>");
globalThis.window = window;
globalThis.document = window.document;
document.oninput = null;
globalThis.CustomEvent = window.CustomEvent;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.localStorage = {
  store: {},
  getItem(key) { return this.store[key] ?? null; },
  setItem(key, value) { this.store[key] = String(value); },
  removeItem(key) { delete this.store[key]; },
};
Object.defineProperty(window, "location", { value: { pathname: "/chat", hash: "", search: "", origin: "http://localhost" } });
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const {
  SessionResourcesPanel, useCenterTabs, useWebTabPip, topLevelTabs,
  resetBrowserResources, getPreviewPreference, hideResourcePreview,
  useBrowserControlStore, resetBrowserControl, setLocale, useTerminalResources,
  executeInterface,
} = await import(pathToFileURL(bundle));

function pageTab(id, sessionId, url, extra = {}) {
  return { id, kind: "web", agentOpened: true, agentSessionId: sessionId, url, title: url, ...extra };
}

test("resource click selects a read-only preview without pinning or changing the live tab", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:a", "a", "https://example.org");
  const pinned = pageTab("w:pin", "a", "https://pinned.test", { webPinned: true, title: "Pinned" });
  const manual = { id: "w:manual", kind: "web", title: "Manual", url: "https://manual.test" };
  useCenterTabs.setState({
    tabs: [session, page, pinned, manual, { id: "s:b", kind: "session", sessionId: "b", title: "Chat B" }],
    activeId: session.id, groups: [], splitWebTabId: null,
  });
  useWebTabPip.getState().end();
  globalThis.resourceBackend = {
    rows: [{
      id: "assoc-a", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Example Domain",
      target: page.url, status: "open", source: "browser", sourceId: page.id, resourceId: "page-a",
      tabId: page.id, branchId: "br-a", branchName: "Research", agentName: "Research Agent",
      controlState: "active", generation: 1, sequence: 1,
    }],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.equal([...host.querySelectorAll("button")].some(b => /pin to top|remove from top/i.test(`${b.title}${b.getAttribute("aria-label") || ""}`)), false);
    assert.match(host.textContent, /Research/);
    const button = [...host.querySelectorAll("button")].find(b => b.title === page.url);
    assert.ok(button);
    assert.ok(previewInConversationButton(host, "Example Domain"));
    assert.equal([...host.querySelectorAll("button")].some(b => b.textContent === "↗"), false);
    await act(async () => button.click());
    const state = useCenterTabs.getState();
    assert.equal(state.activeId, session.id);
    assert.equal(state.tabs.find(t => t.id === page.id).webPinned, undefined);
    assert.ok(topLevelTabs(state.tabs, state.groups).some(t => t.id === pinned.id));
    assert.ok(topLevelTabs(state.tabs, state.groups).some(t => t.id === manual.id));
    assert.ok(!topLevelTabs(state.tabs, state.groups).some(t => t.id === page.id));
    assert.equal(useWebTabPip.getState().tabId, page.id);
    assert.equal(useWebTabPip.getState().ownerTabId, session.id);
    // Choosing a row shows it without pinning; the next Agent operation moves on.
    assert.equal(getPreviewPreference("a", "br-a").mode, "follow");
    await act(async () => button.click());
    assert.equal(useCenterTabs.getState().tabs.length, 5);
    assert.equal(useWebTabPip.getState().tabId, page.id);
  } finally {
    await act(async () => root.unmount()); host.remove();
    useWebTabPip.getState().end();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

function openInTabButton(host, title) {
  return [...host.querySelectorAll("button")]
    .find(button => button.getAttribute("aria-label") === `Open in tab: ${title}`);
}

function previewInConversationButton(host, title) {
  return [...host.querySelectorAll("button")]
    .find(button => button.getAttribute("aria-label") === `Preview in conversation: ${title}`);
}

function keydown(key) {
  const event = new window.Event("keydown", { bubbles: true, cancelable: true });
  Object.defineProperty(event, "key", { value: key });
  return event;
}

function hasSearchInput(host) {
  return host.querySelector('input[aria-label="Search resources"]');
}

function hasStandaloneShowPreview(host) {
  return [...host.querySelectorAll("button")].some(button => /show preview/i.test(button.textContent || ""));
}

test("five agent-opened session pages stay out of the top strip by default", () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const hidden = [0, 1, 2, 3, 4].map(index =>
    pageTab(`w:hidden-${index}`, "a", `https://hidden.test/${index}`, { title: `Hidden ${index}` }));
  const pinned = pageTab("w:pin", "a", "https://pinned.test", { webPinned: true, title: "Pinned" });
  const manual = { id: "w:manual", kind: "web", title: "Manual", url: "https://manual.test" };
  const tabs = [session, ...hidden, pinned, manual];
  useCenterTabs.setState({ tabs, activeId: session.id, groups: [], splitWebTabId: null });
  const visible = topLevelTabs(useCenterTabs.getState().tabs, []).map(tab => tab.id);
  assert.deepEqual(visible, [session.id, pinned.id, manual.id]);
  assert.equal(useCenterTabs.getState().tabs.length, 8);
  useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
  resetBrowserResources();
});

test("Open in tab reveals the exact existing page as the current top tab", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:exclusive-page", "a", "https://page.test/1", { title: "Page 1" });
  const hidden = [0, 1, 2, 3, 4].map(index =>
    pageTab(`w:hidden-${index}`, "a", `https://hidden.test/${index}`, { title: `Hidden ${index}` }));
  const pinned = pageTab("w:pin", "a", "https://pinned.test", { webPinned: true, title: "Pinned" });
  const manual = { id: "w:manual", kind: "web", title: "Manual", url: "https://manual.test" };
  const groupedSession = { id: "s:group", kind: "session", sessionId: "g", title: "Grouped chat" };
  const groupedPage = pageTab("w:grouped", "a", "https://grouped.test", { title: "Grouped page" });
  const groups = [{
    id: "g:split",
    memberIds: [groupedSession.id, groupedPage.id],
    visibleIds: [groupedSession.id, groupedPage.id],
    focusedId: groupedSession.id,
  }];
  const documentIdsBefore = [
    session.id, page.id, ...hidden.map(tab => tab.id), pinned.id, manual.id,
    groupedSession.id, groupedPage.id,
  ];
  useCenterTabs.setState({
    tabs: [session, page, ...hidden, pinned, manual, groupedSession, groupedPage],
    activeId: session.id, groups, splitWebTabId: null,
  });
  useWebTabPip.getState().end();
  globalThis.resourceBackend = {
    rows: [{
      id: "assoc-branch", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Page 1",
      target: page.url, status: "open", source: "browser", sourceId: page.id, resourceId: "page-1",
      tabId: null, branchId: "br-a", branchName: "Research", agentName: "Research Agent",
      controlState: "idle", generation: 1, sequence: 1,
    }],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.match(host.textContent, /Webpage/);
    assert.equal([...host.querySelectorAll("button")].some(b => /pin to top|remove from top/i.test(`${b.title}${b.getAttribute("aria-label") || ""}`)), false);
    const visibleBefore = topLevelTabs(useCenterTabs.getState().tabs, groups).map(tab => tab.id);
    assert.ok(!visibleBefore.includes(page.id));
    hidden.forEach(tab => assert.ok(!visibleBefore.includes(tab.id)));
    const button = openInTabButton(host, "Page 1");
    assert.ok(button);
    await act(async () => button.click());
    const state = useCenterTabs.getState();
    assert.deepEqual(state.tabs.map(tab => tab.id), documentIdsBefore);
    const opened = state.tabs.find(tab => tab.id === page.id);
    assert.equal(opened.id, page.id);
    assert.equal(opened.url, page.url);
    assert.equal(opened.agentOpened, true);
    assert.equal(opened.agentSessionId, "a");
    assert.equal(state.activeId, page.id);
    const visible = topLevelTabs(state.tabs, state.groups).map(tab => tab.id);
    assert.ok(visible.includes(page.id), "explicit Open in tab must add the existing page to the top strip");
    assert.equal(visible.filter(id => id === page.id).length, 1);
    hidden.forEach(tab => assert.ok(!visible.includes(tab.id)));
    assert.ok(visible.includes(pinned.id));
    assert.ok(visible.includes(manual.id));
    assert.ok(visible.includes(groupedPage.id));
    assert.equal(state.tabs.find(tab => tab.id === pinned.id).webPinned, true);
    assert.equal(state.tabs.find(tab => tab.id === groupedPage.id).webPinned, undefined);
    // Opening a hidden page leaves the existing group intact (its canvas is the
    // one migrated from the legacy two-member pair).
    assert.deepEqual(state.groups.map(({ canvas, ...group }) => group), groups);
    assert.deepEqual(
      state.groups[0].canvas.root.children.map(pane => pane.content),
      [groupedSession.id, groupedPage.id],
    );
    assert.equal(state.splitWebTabId, null);
    await act(async () => button.click());
    const again = useCenterTabs.getState();
    assert.deepEqual(again.tabs.map(tab => tab.id), documentIdsBefore);
    assert.equal(again.activeId, page.id);
    assert.equal(again.tabs.find(tab => tab.id === page.id).url, page.url);
    assert.ok(topLevelTabs(again.tabs, again.groups).some(tab => tab.id === page.id));
  } finally {
    await act(async () => root.unmount()); host.remove();
    useWebTabPip.getState().end();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

test("explicit Preview in conversation keeps the hidden Page identity and adds no top tab", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:preview-hidden", "a", "https://hidden.preview.test/", { title: "Hidden preview" });
  const documentIds = [session.id, page.id];
  useCenterTabs.setState({ tabs: [session, page], activeId: session.id, groups: [], splitWebTabId: null });
  useWebTabPip.getState().end();
  globalThis.resourceBackend = {
    rows: [{
      id: "assoc-preview", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Hidden preview",
      target: page.url, status: "open", source: "browser", sourceId: page.id, resourceId: "page-preview",
      tabId: page.id, branchId: "br-a", branchName: "Research",
      controlState: "idle", generation: 1, sequence: 1,
    }],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.ok(!topLevelTabs(useCenterTabs.getState().tabs, []).some(tab => tab.id === page.id));
    const button = previewInConversationButton(host, "Hidden preview");
    assert.ok(button);
    await act(async () => button.click());
    const state = useCenterTabs.getState();
    assert.deepEqual(state.tabs.map(tab => tab.id), documentIds);
    assert.equal(state.tabs.find(tab => tab.id === page.id).url, page.url);
    assert.equal(state.activeId, session.id);
    assert.ok(!topLevelTabs(state.tabs, state.groups).some(tab => tab.id === page.id));
    assert.equal(useWebTabPip.getState().tabId, page.id);
    assert.equal(useWebTabPip.getState().ownerTabId, session.id);
    // Choosing a row shows it without pinning; the next Agent operation moves on.
    assert.equal(getPreviewPreference("a", "br-a").mode, "follow");
    assert.equal(getPreviewPreference("a", "br-a").targetId, "assoc-preview");
    assert.equal(getPreviewPreference("a", "br-a").hidden, false);
  } finally {
    await act(async () => root.unmount()); host.remove();
    useWebTabPip.getState().end();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

test("Preview in conversation from an active webpage returns to the owning session", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:live-preview", "a", "https://live.preview.test/", { title: "Live preview", webPinned: true });
  useCenterTabs.setState({ tabs: [session, page], activeId: page.id, groups: [], splitWebTabId: null });
  useWebTabPip.getState().end();
  globalThis.resourceBackend = {
    rows: [{
      id: "assoc-live", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Live preview",
      target: page.url, status: "open", source: "browser", sourceId: page.id, resourceId: "page-live",
      tabId: page.id, branchId: "br-a", branchName: "Research",
      controlState: "idle", generation: 1, sequence: 1,
    }],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    const before = useCenterTabs.getState();
    assert.equal(before.activeId, page.id);
    assert.ok(topLevelTabs(before.tabs, before.groups).some(tab => tab.id === page.id));
    const button = previewInConversationButton(host, "Live preview");
    assert.ok(button);
    await act(async () => button.click());
    const state = useCenterTabs.getState();
    assert.equal(state.activeId, session.id);
    assert.equal(state.tabs.filter(tab => tab.id === page.id).length, 1);
    assert.equal(state.tabs.find(tab => tab.id === page.id).url, page.url);
    assert.equal(state.tabs.find(tab => tab.id === page.id).webPinned, true);
    assert.equal(useWebTabPip.getState().tabId, page.id);
    assert.equal(useWebTabPip.getState().ownerTabId, session.id);
    // Choosing a row shows it without pinning; the next Agent operation moves on.
    assert.equal(getPreviewPreference("a", "br-a").mode, "follow");
    assert.equal(getPreviewPreference("a", "br-a").targetId, "assoc-live");
  } finally {
    await act(async () => root.unmount()); host.remove();
    useWebTabPip.getState().end();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

test("hidden preview restores the same page from the row preview icon", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:restore", "a", "https://restore.preview.test/", { title: "Restore preview" });
  const documentIds = [session.id, page.id];
  useCenterTabs.setState({ tabs: [session, page], activeId: session.id, groups: [], splitWebTabId: null });
  useWebTabPip.getState().end();
  globalThis.resourceBackend = {
    rows: [{
      id: "assoc-restore", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Restore preview",
      target: page.url, status: "open", source: "browser", sourceId: page.id, resourceId: "page-restore",
      tabId: page.id, branchId: "br-a", branchName: "Research",
      controlState: "idle", generation: 1, sequence: 1,
    }],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.equal(hasSearchInput(host), null);
    assert.equal(hasStandaloneShowPreview(host), false);
    const button = previewInConversationButton(host, "Restore preview");
    assert.ok(button);
    await act(async () => button.click());
    assert.equal(useWebTabPip.getState().tabId, page.id);
    hideResourcePreview("a", "br-a");
    useWebTabPip.getState().hide();
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.equal(useWebTabPip.getState().tabId, null);
    assert.equal(useWebTabPip.getState().backgroundTabId, page.id);
    assert.equal(useCenterTabs.getState().tabs.some(tab => tab.id === page.id), true);
    assert.ok(previewInConversationButton(host, "Restore preview"));
    assert.equal(hasStandaloneShowPreview(host), false);
    assert.equal(hasSearchInput(host), null);
    assert.equal(getPreviewPreference("a", "br-a").hidden, true);
    await act(async () => previewInConversationButton(host, "Restore preview").click());
    const state = useCenterTabs.getState();
    assert.deepEqual(state.tabs.map(tab => tab.id), documentIds);
    assert.equal(state.tabs.filter(tab => tab.id === page.id).length, 1);
    assert.equal(state.tabs.find(tab => tab.id === page.id).url, page.url);
    assert.equal(state.activeId, session.id);
    assert.ok(!topLevelTabs(state.tabs, state.groups).some(tab => tab.id === page.id));
    assert.equal(useWebTabPip.getState().tabId, page.id);
    assert.equal(useWebTabPip.getState().ownerTabId, session.id);
    assert.equal(getPreviewPreference("a", "br-a").hidden, false);
    assert.equal(getPreviewPreference("a", "br-a").targetId, "assoc-restore");
    // Choosing a row shows it without pinning; the next Agent operation moves on.
    assert.equal(getPreviewPreference("a", "br-a").mode, "follow");
  } finally {
    await act(async () => root.unmount()); host.remove();
    useWebTabPip.getState().end();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

test("hide keeps the page and does not change the live tab identity", () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:a", "a", "https://example.org");
  useCenterTabs.setState({ tabs: [session, page], activeId: session.id, groups: [], splitWebTabId: null });
  useWebTabPip.getState().show(page.id, session.id);
  hideResourcePreview("a", "br-a");
  useWebTabPip.getState().hide();
  assert.equal(useCenterTabs.getState().tabs.some(t => t.id === page.id), true);
  assert.equal(useCenterTabs.getState().activeId, session.id);
  assert.equal(useWebTabPip.getState().tabId, null);
  assert.equal(useWebTabPip.getState().backgroundTabId, page.id);
  useWebTabPip.getState().end();
  useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
  resetBrowserResources();
});

test("resource type group uses a title-adjacent section chevron and keyboard-collapses without hiding other groups", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const currentPage = pageTab("w:a", "a", "https://example.org", { title: "Example Domain" });
  const otherPage = pageTab("w:b", "a", "https://other.test", { title: "Other page" });
  useCenterTabs.setState({
    tabs: [session, currentPage, otherPage],
    activeId: session.id, groups: [], splitWebTabId: null,
  });
  globalThis.resourceBackend = {
    rows: [{
      id: "assoc-a", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Example Domain",
      target: currentPage.url, status: "open", source: "browser", sourceId: currentPage.id, resourceId: "page-a",
      tabId: currentPage.id, branchId: "br-a", branchName: "Research",
      controlState: "idle", generation: 1, sequence: 1,
    }, {
      id: "assoc-b", sessionId: "a", scopeSessionId: "a", kind: "machine", title: "Other page",
      target: otherPage.url, status: "open", source: "usage", sourceId: otherPage.id, resourceId: "page-b",
      tabId: otherPage.id, branchId: "br-b", branchName: "Preview live check",
      controlState: "idle", generation: 1, sequence: 1,
    }],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    const currentBlock = host.querySelector('[data-resource-group="web"]');
    const otherBlock = host.querySelector('[data-resource-group="machine"]');
    const current = currentBlock?.querySelector("[aria-expanded]");
    const other = otherBlock?.querySelector("[aria-expanded]");
    assert.equal(currentBlock.getAttribute("data-current"), null);
    assert.equal(otherBlock.getAttribute("data-current"), null);
    assert.equal(current.getAttribute("role"), "button");
    assert.equal(current.getAttribute("aria-expanded"), "true");
    const title = current.firstElementChild;
    assert.equal(title?.textContent, "Webpage");
    const chevron = title.nextElementSibling;
    assert.equal(chevron?.tagName.toLowerCase(), "svg", "chevron sits immediately after the title");
    assert.ok(!chevron.textContent.trim());
    assert.equal(currentBlock.querySelector("small")?.textContent, "1");
    assert.ok(!current.contains(currentBlock.querySelector("small")), "Current trails the section, not the chevron");
    assert.equal(other.getAttribute("aria-expanded"), "true");
    assert.ok(host.querySelector('[title="https://example.org"]'));
    await act(async () => {
      current.focus();
      current.dispatchEvent(keydown("Enter"));
    });
    assert.equal(current.getAttribute("aria-expanded"), "false", "Enter toggles the group once");
    assert.equal(host.querySelector('[title="https://example.org"]'), null);
    assert.equal(other.getAttribute("aria-expanded"), "true");
    assert.ok(host.querySelector('[title="https://other.test"]'));
    assert.equal(hasSearchInput(host), null);
    assert.equal(hasStandaloneShowPreview(host), false);
    await act(async () => {
      current.focus();
      current.dispatchEvent(keydown(" "));
    });
    assert.equal(current.getAttribute("aria-expanded"), "true", "Space toggles the group once");
    assert.ok(host.querySelector('[title="https://example.org"]'));
    assert.equal(other.getAttribute("aria-expanded"), "true");
  } finally {
    await act(async () => root.unmount()); host.remove();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

function mountPanel() {
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  return { host, root };
}

test("pending close notices use plain pause failure labels without internal counts", async () => {
  resetBrowserResources();
  resetBrowserControl();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  useCenterTabs.setState({ tabs: [session], activeId: session.id, groups: [], splitWebTabId: null });
  globalThis.resourceBackend = {
    rows: [], currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const pending = {
    tabId: "w:a", resourceId: "page-a", generation: 1,
    associationIds: ["assoc-a", "assoc-b"], executionIds: ["exec-a"],
  };
  const { host, root } = mountPanel();
  try {
    useBrowserControlStore.setState({ pendingCloses: [{ ...pending }] });
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.match(host.textContent, /Waiting for Agent to pause before closing the page…/);
    assert.doesNotMatch(host.textContent, /references|executions|2|1/);

    useBrowserControlStore.setState({ pendingCloses: [{ ...pending, error: "Stop unconfirmed" }] });
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.match(host.textContent, /Could not pause Agent\. The page is still open\./);
    assert.doesNotMatch(host.textContent, /Stop unconfirmed|Unknown/);

    useBrowserControlStore.setState({ pendingCloses: [{ ...pending, error: "Unknown" }] });
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.match(host.textContent, /Could not confirm the page status\. Check the connection and try again\./);
    assert.doesNotMatch(host.textContent, /Stop unconfirmed|Unknown|Could not pause Agent/);
  } finally {
    await act(async () => root.unmount()); host.remove();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserControl();
    resetBrowserResources();
  }
});

test("restore statuses stay on the original branch with localized labels", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:a", "a", "https://arxiv.org/abs/1", { title: "arXiv" });
  useCenterTabs.setState({ tabs: [session, page], activeId: session.id, groups: [], splitWebTabId: null });
  hideResourcePreview("a", "br-a");
  globalThis.resourceBackend = {
    rows: [
      {
        id: "assoc-restoring", sessionId: "a", scopeSessionId: "a", kind: "web", title: "arXiv",
        target: "https://arxiv.org/abs/1", status: "restoring", source: "browser", sourceId: page.id,
        resourceId: "page-a", tabId: page.id, branchId: "br-a", branchName: "Research",
        controlState: "unknown", generation: 2, sequence: 4,
      },
      {
        id: "assoc-failed", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Plans overview",
        target: "https://a.test", status: "restore_failed", source: "browser", sourceId: "w:b",
        resourceId: "page-b", tabId: "w:b", branchId: "br-a", branchName: "Research",
        controlState: "unknown", generation: 2, sequence: 5,
      },
      {
        id: "assoc-unknown", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Needs reconnect",
        target: "https://reconnect.test", status: "unknown", source: "browser", sourceId: "w:c",
        resourceId: "page-c", tabId: "w:c", branchId: "br-a", branchName: "Research",
        controlState: "closed", generation: 2, sequence: 6,
      },
      {
        id: "assoc-closed", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Old tab",
        target: "https://closed.test", status: "closed", source: "browser", sourceId: "w:d",
        resourceId: "page-d", tabId: "w:d", branchId: "br-a", branchName: "Research",
        controlState: "closed", generation: 1, sequence: 1,
      },
    ],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const { host, root } = mountPanel();
  try {
    await act(async () => { setLocale("en"); root.render(createElement(SessionResourcesPanel)); });
    const branch = host.querySelector('[data-resource-group="web"]');
    const closed = host.querySelector('[data-resource-group="unavailable"]');
    assert.ok(branch);
    assert.equal(closed, null);
    assert.match(branch.textContent, /Restoring page…/);
    assert.match(branch.textContent, /Could not restore page/);
    assert.match(branch.textContent, /Reconnect/);
    assert.match(branch.textContent, /arXiv/);
    assert.doesNotMatch(branch.textContent, /Old tab/);
    assert.doesNotMatch(host.textContent, /Unavailable/);
    assert.equal(getPreviewPreference("a", "br-a").hidden, true);
    await act(async () => { setLocale("zh"); });
    assert.match(host.querySelector('[data-resource-group="web"]').textContent, /正在恢复网页…/);
    assert.match(host.querySelector('[data-resource-group="web"]').textContent, /网页恢复失败/);
    assert.match(host.querySelector('[data-resource-group="web"]').textContent, /需要重新连接/);
    assert.equal(host.querySelector('[data-resource-group="unavailable"]'), null);
    assert.match(host.textContent, /arXiv/);
  } finally {
    setLocale("en");
    await act(async () => root.unmount()); host.remove();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

test("labels follow App language without remount; user titles stay verbatim", async () => {
  resetBrowserResources();
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const page = pageTab("w:google", "a", "https://google.com/", { title: "Google" });
  useCenterTabs.setState({ tabs: [session, page], activeId: session.id, groups: [], splitWebTabId: null });
  globalThis.resourceBackend = {
    rows: [{
      id: "assoc-google", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Google",
      target: page.url, status: "open", source: "browser", sourceId: page.id, resourceId: "page-google",
      tabId: page.id, branchId: "br-a", branchName: "研究分支", agentName: "main",
      controlState: "idle", generation: 1, sequence: 1,
    }, {
      id: "assoc-lab", sessionId: "a", scopeSessionId: "a", kind: "machine", title: "Lab VM",
      target: "http://192.168.64.2:5000", status: "in_use", source: "usage", resourceId: "lab-1",
      branchId: "br-a", branchName: "研究分支", agentName: "Research Agent",
      controlState: "idle", generation: 1, sequence: 1,
    }],
    currentBranchId: "br-a", currentBranchName: "研究分支", unavailable: false, loaded: true,
  };
  const { host, root } = mountPanel();
  const snapshot = () => host.textContent || "";
  try {
    await act(async () => { setLocale("en"); root.render(createElement(SessionResourcesPanel)); });
    assert.doesNotMatch(snapshot(), /Current/);
    assert.match(snapshot(), /Webpage/);
    assert.match(snapshot(), /Open/);
    assert.match(snapshot(), /Main agent/);
    assert.equal(
      host.querySelector('[data-resource-kind="machine"] small').textContent,
      "Device · In use · Research Agent",
    );
    assert.ok(previewInConversationButton(host, "Google"));
    assert.match(snapshot(), /Google/);
    assert.doesNotMatch(snapshot(), /研究分支/);
    assert.match(snapshot(), /Research Agent/);
    assert.doesNotMatch(snapshot(), /当前|网页|已打开|主 Agent|设备/);

    await act(async () => { setLocale("zh"); });
    assert.doesNotMatch(snapshot(), /当前/);
    assert.match(snapshot(), /网页/);
    assert.match(snapshot(), /已打开/);
    assert.match(snapshot(), /主 Agent/);
    assert.match(snapshot(), /设备 · 使用中/);
    assert.equal(
      [...host.querySelectorAll("button")].some(b =>
        b.getAttribute("aria-label") === "在对话中预览: Google"),
      true,
    );
    assert.match(snapshot(), /Google/);
    assert.doesNotMatch(snapshot(), /研究分支/);
    assert.match(snapshot(), /Research Agent/);
    assert.doesNotMatch(snapshot(), /Current|Webpage|\bOpen\b|Main agent/);

    await act(async () => { setLocale("en"); });
    assert.doesNotMatch(snapshot(), /Current/);
    assert.match(snapshot(), /Webpage/);
    assert.match(snapshot(), /Open/);
    assert.match(snapshot(), /Main agent/);
    assert.equal(
      host.querySelector('[data-resource-kind="machine"] small').textContent,
      "Device · In use · Research Agent",
    );
    assert.ok(previewInConversationButton(host, "Google"));
    assert.match(snapshot(), /Google/);
    assert.doesNotMatch(snapshot(), /研究分支/);
    assert.match(snapshot(), /Research Agent/);
  } finally {
    setLocale("en");
    await act(async () => root.unmount()); host.remove();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});

test("preview and Open in tab retry only recoverable pages with the exact tab id", async () => {
  resetBrowserResources();
  globalThis.retryRestoreCalls = [];
  globalThis.retryRestoreResult = undefined;
  const session = { id: "s:a", kind: "session", sessionId: "a", title: "Chat A" };
  const other = { id: "s:b", kind: "session", sessionId: "b", title: "Chat B" };
  const failed = pageTab("w:fail", "a", "https://arxiv.org/abs/1", { title: "arXiv" });
  const unknown = pageTab("w:unknown", "a", "https://reconnect.test", { title: "Needs reconnect" });
  const healthy = pageTab("w:ok", "a", "https://ok.test", { title: "Healthy" });
  const closed = pageTab("w:closed", "a", "https://closed.test", { title: "Old tab" });
  const restoring = pageTab("w:restoring", "a", "https://restoring.test", { title: "Restoring" });
  const documentIds = [session.id, other.id, failed.id, unknown.id, healthy.id, closed.id, restoring.id];
  useCenterTabs.setState({
    tabs: [session, other, failed, unknown, healthy, closed, restoring],
    activeId: session.id, groups: [], splitWebTabId: null,
  });
  hideResourcePreview("a", "br-a");
  globalThis.resourceBackend = {
    rows: [
      {
        id: "assoc-fail", sessionId: "a", scopeSessionId: "a", kind: "web", title: "arXiv",
        target: failed.url, status: "restore_failed", source: "browser", sourceId: "page-fail",
        resourceId: "page-fail", tabId: failed.id, branchId: "br-a", branchName: "Research",
        controlState: "unknown", generation: 2, sequence: 4,
      },
      {
        id: "assoc-unknown", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Needs reconnect",
        target: unknown.url, status: "unknown", source: "browser", sourceId: "page-u",
        resourceId: "page-u", tabId: unknown.id, branchId: "br-a", branchName: "Research",
        controlState: "unknown", generation: 2, sequence: 5,
      },
      {
        id: "assoc-ok", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Healthy",
        target: healthy.url, status: "open", source: "browser", sourceId: "page-ok",
        resourceId: "page-ok", tabId: healthy.id, branchId: "br-a", branchName: "Research",
        controlState: "idle", generation: 1, sequence: 1,
      },
      {
        id: "assoc-closed", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Old tab",
        target: closed.url, status: "closed", source: "browser", sourceId: "page-closed",
        resourceId: "page-closed", tabId: closed.id, branchId: "br-a", branchName: "Research",
        controlState: "closed", generation: 1, sequence: 1,
      },
      {
        id: "assoc-restoring", sessionId: "a", scopeSessionId: "a", kind: "web", title: "Restoring",
        target: restoring.url, status: "restoring", source: "browser", sourceId: "page-r",
        resourceId: "page-r", tabId: restoring.id, branchId: "br-a", branchName: "Research",
        controlState: "unknown", generation: 2, sequence: 6,
      },
    ],
    currentBranchId: "br-a", currentBranchName: "Research", unavailable: false, loaded: true,
  };
  const { host, root } = mountPanel();
  try {
    await act(async () => { setLocale("en"); root.render(createElement(SessionResourcesPanel)); });
    const closedGroup = host.querySelector('[data-resource-group="unavailable"]');
    assert.equal(closedGroup, null);

    await act(async () => previewInConversationButton(host, "Healthy").click());
    await act(async () => openInTabButton(host, "Healthy").click());
    assert.equal(previewInConversationButton(host, "Old tab"), undefined);
    assert.equal(openInTabButton(host, "Old tab"), undefined);
    await act(async () => previewInConversationButton(host, "Restoring").click());
    assert.deepEqual(globalThis.retryRestoreCalls, []);
    assert.equal(getPreviewPreference("a", "br-a").hidden, false);

    hideResourcePreview("a", "br-a");
    await act(async () => [...host.querySelectorAll("button")].find(button => button.title === failed.url).click());
    assert.deepEqual(globalThis.retryRestoreCalls, [failed.id]);
    globalThis.retryRestoreCalls = [];
    globalThis.retryRestoreResult = () => Promise.reject(new Error("restore failed"));
    await act(async () => previewInConversationButton(host, "arXiv").click());
    assert.deepEqual(globalThis.retryRestoreCalls, [failed.id]);
    globalThis.retryRestoreResult = undefined;
    globalThis.retryRestoreCalls = [];
    await act(async () => previewInConversationButton(host, "arXiv").click());
    assert.deepEqual(globalThis.retryRestoreCalls, [failed.id]);
    assert.equal(useWebTabPip.getState().tabId, failed.id);
    assert.equal(useCenterTabs.getState().activeId, session.id);
    assert.deepEqual(useCenterTabs.getState().tabs.map(tab => tab.id), documentIds);
    assert.equal(getPreviewPreference("a", "br-a").hidden, false);

    globalThis.retryRestoreCalls = [];
    await act(async () => openInTabButton(host, "Needs reconnect").click());
    assert.deepEqual(globalThis.retryRestoreCalls, [unknown.id]);
    assert.equal(useCenterTabs.getState().activeId, unknown.id);
    assert.deepEqual(useCenterTabs.getState().tabs.map(tab => tab.id), documentIds);
    assert.equal(useCenterTabs.getState().tabs.filter(tab => tab.url === unknown.url).length, 1);

    let finish;
    globalThis.retryRestoreCalls = [];
    globalThis.retryRestoreResult = () => new Promise((resolve) => { finish = resolve; });
    useCenterTabs.setState({ activeId: session.id });
    await act(async () => previewInConversationButton(host, "arXiv").click());
    assert.deepEqual(globalThis.retryRestoreCalls, [failed.id]);
    useCenterTabs.setState({ activeId: other.id });
    await act(async () => finish());
    assert.equal(useCenterTabs.getState().activeId, other.id);
    assert.deepEqual(useCenterTabs.getState().tabs.map(tab => tab.id), documentIds);
  } finally {
    globalThis.retryRestoreResult = undefined;
    globalThis.retryRestoreCalls = [];
    setLocale("en");
    await act(async () => root.unmount()); host.remove();
    useWebTabPip.getState().end();
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    resetBrowserResources();
  }
});


test("Terminal rows share the resource list and hide without terminating the native environment", async () => {
  resetBrowserResources();
  setLocale("en");
  globalThis.resourceBackend = { rows: [], loaded: true, currentBranchId: null };
  useTerminalResources.setState({ available: true, error: "", rows: {
    exact: { terminal_id: "exact", generation: "generation", preset: "shell", status: "running",
      start_cwd: "/project", session_ids: ["a"], shared: false, in_use: false },
    other: { terminal_id: "other", generation: "other", preset: "shell", status: "running",
      start_cwd: "/other", session_ids: ["b"], shared: false, in_use: false },
  } });
  useCenterTabs.setState({ tabs: [{ id: "s:a", kind: "session", sessionId: "a", title: "A" }], activeId: "s:a", groups: [] });
  const calls = [];
  window.openprogramTerminals = { resource: async (...args) => { calls.push(args); return { ok: true }; } };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.equal(host.querySelectorAll('[data-resource-kind="terminal"]').length, 1);
    const row = host.querySelector('[data-resource-kind="terminal"] button');
    assert.equal(row.title, "/project");
    await act(async () => executeInterface("resources.show", ["terminal:exact"]));
    assert.ok(host.querySelector('section[aria-label="Terminal resource"]'));
    assert.equal(host.querySelector("dialog"), null);
    const hide = host.querySelector('button[aria-label="Hide terminal view"]');
    await act(async () => hide.click());
    assert.equal(host.querySelector('section[aria-label="Terminal resource"]'), null);
    assert.equal(calls.some(([action]) => ["open", "close", "input"].includes(action)), false);
    await act(async () => executeInterface("resources.show", ["terminal:exact"]));
    assert.ok(host.querySelector('section[aria-label="Terminal resource"]'));
    await act(async () => useTerminalResources.setState(state => ({ rows: {
      ...state.rows, exact: { ...state.rows.exact, generation: "replacement" },
    } })));
    assert.equal(Boolean(host.querySelector('section[aria-label="Terminal resource"]')), false,
      "a replacement shell must require explicit selection, not automatic reattachment");
    await act(async () => executeInterface("resources.show", ["terminal:exact"]));
    assert.ok(host.querySelector('section[aria-label="Terminal resource"]'));
    await act(async () => useTerminalResources.setState(state => ({ rows: {
      ...state.rows, exact: { ...state.rows.exact, session_ids: ["other-session"] },
    } })));
    assert.equal(Boolean(host.querySelector('section[aria-label="Terminal resource"]')), false,
      "a selected terminal leaving the session must detach its view");
    await act(async () => useCenterTabs.setState({ tabs: [{ id: "s:b", kind: "session", sessionId: "b", title: "B" }], activeId: "s:b" }));
    assert.equal(host.querySelector('[data-resource-kind="terminal"] button').title, "/other");
  } finally {
    await act(async () => root.unmount()); host.remove();
    useTerminalResources.setState({ rows: {}, available: false, error: "" });
    delete window.openprogramTerminals;
  }
});


test("Application resources open the same instance inline without starting an operation", async () => {
  resetBrowserResources();
  setLocale("en");
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, options) => {
    requests.push([String(url), options?.method || "GET"]);
    return new Response(JSON.stringify({ application: { id: "notes", title: "Notes", digest: "v1" },
      instance: { id: "exact-instance" }, ui_url: "/application-assets/exact-instance/v1/read-only/index.html", runs: [] }),
      { headers: { "content-type": "application/json" } });
  };
  globalThis.resourceBackend = { rows: [{ id: "application:exact-instance", sourceId: "application:exact-instance", source: "application", kind: "application",
    sessionId: "a", conversationSessionId: "a", title: "Notes", target: "notes", status: "attached",
    applicationId: "notes", applicationInstanceId: "exact-instance", applicationDigest: "v1" }], loaded: true, currentBranchId: null };
  useCenterTabs.setState({ tabs: [{ id: "s:a", kind: "session", sessionId: "a", title: "A" }], activeId: "s:a", groups: [] });
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    await act(async () => host.querySelector('[data-resource-kind="application"] button').click());
    assert.ok(host.querySelector('section[aria-label="Application resource"]'));
    assert.match(host.querySelector("iframe").getAttribute("src"), /exact-instance/);
    assert.equal(host.querySelector("iframe").getAttribute("sandbox"), "allow-scripts");
    assert.ok(requests.every(([url, method]) => url.endsWith("/api/application-instances/exact-instance") && method === "GET"));
    await act(async () => [...host.querySelectorAll("button")].find(button => button.textContent === "Hide view").click());
    assert.equal(host.querySelector("iframe"), null);
  } finally {
    await act(async () => root.unmount()); host.remove();
    globalThis.fetch = originalFetch;
  }
});

test("type groups retain sidebar actions and collapse state without using page or branch titles", async () => {
  resetBrowserResources();
  const session = { id: "s:type-group", kind: "session", sessionId: "type-group", title: "Open Baidu" };
  const page = pageTab("w:type-group", session.sessionId, "https://example.test");
  useCenterTabs.setState({ tabs: [session, page], activeId: session.id, groups: [], splitWebTabId: null });
  globalThis.resourceBackend = { rows: [
    { id: "type-web", sessionId: session.sessionId, scopeSessionId: session.sessionId, kind: "web", title: "Baidu title", target: page.url,
      status: "open", source: "browser", sourceId: page.id, tabId: page.id, branchName: "Open Baidu", branchId: "br-a" },
    { id: "type-lab", sessionId: session.sessionId, kind: "machine", title: "Lab VM", target: "http://192.168.64.2:5000",
      status: "in_use", source: "usage", sourceId: "lab", branchName: "Open Baidu", branchId: "br-a" },
  ], currentBranchId: "br-a", loaded: true };
  let { host, root } = mountPanel();
  try {
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.deepEqual([...host.querySelectorAll('[data-resource-group]')].map(el => el.dataset.resourceGroup), ['web', 'machine']);
    // Groups with nothing in them are not listed, header included.
    assert.doesNotMatch(host.textContent, /Terminal|Application/);
    assert.equal(host.querySelector('[data-resource-group="web"] [aria-expanded]').textContent, 'Webpage');
    assert.doesNotMatch(host.textContent, /Open Baidu/);
    assert.ok(previewInConversationButton(host, 'Baidu title'));
    assert.ok(openInTabButton(host, 'Baidu title'));
    assert.ok(host.querySelector('[aria-label="Close webpage: Baidu title"]'));
    await act(async () => previewInConversationButton(host, 'Baidu title').click());
    assert.equal(useWebTabPip.getState().tabId, page.id);
    // A machine row is a row like the others: its name, and a click shows its card.
    assert.equal(host.querySelector('[data-resource-kind="machine"] button').getAttribute('title'), 'http://192.168.64.2:5000');
    assert.match(host.querySelector('[data-resource-kind="machine"]').textContent, /Lab VM/);
    await act(async () => host.querySelector('[data-resource-kind="machine"] button').click());
    assert.equal(useWebTabPip.getState().tabId, null);
    assert.equal(getPreviewPreference(session.sessionId, 'br-a').hidden, true);
    await act(async () => host.querySelector('[data-resource-group="web"] [aria-expanded]').dispatchEvent(keydown('Enter')));
    assert.equal(host.querySelector('[data-resource-group="web"] [aria-expanded]').getAttribute('aria-expanded'), 'false');
    await act(async () => root.unmount()); host.remove();
    ({ host, root } = mountPanel());
    await act(async () => root.render(createElement(SessionResourcesPanel)));
    assert.equal(host.querySelector('[data-resource-group="web"] [aria-expanded]').getAttribute('aria-expanded'), 'false');
    assert.equal(host.querySelector('[data-resource-group="machine"] [aria-expanded]').getAttribute('aria-expanded'), 'true');
  } finally {
    await act(async () => root.unmount()); host.remove();
    localStorage.removeItem('openprogram.resource-groups:type-group');
    useWebTabPip.getState().end(); resetBrowserResources();
  }
});
