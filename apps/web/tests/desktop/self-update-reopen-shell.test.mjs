import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { createRequire, registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { parseHTML } from "linkedom";

// Real React hooks, stores, WS dispatch and Desktop recovery; the router,
// network, CDN and Electron process transport are fixture boundaries only.
const webRoot = new URL("../../", import.meta.url);
registerHooks({
  resolve(specifier, context, nextResolve) {
    const stubs = {
      "next/navigation": "export const usePathname = () => globalThis.reopenRouteHook(); export const useRouter = () => globalThis.reopenRouter;",
      "@/lib/external-libs": "export const externalLibsReady = async () => {};",
      "@/lib/nav/use-app-router": "export const useAppRouter = () => globalThis.reopenRouter;",
    };
    if (specifier in stubs) return { url: `data:text/javascript,${encodeURIComponent(stubs[specifier])}`, shortCircuit: true };
    if (specifier.endsWith(".module.css")) return { url: "data:text/javascript,export default {}", shortCircuit: true };
    const base = specifier.startsWith("@/") ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier) ? new URL(specifier, context.parentURL).href : null;
    if (base) for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
      if (existsSync(fileURLToPath(base + suffix))) return { url: base + suffix, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) return { format: "module", shortCircuit: true,
      source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
        compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
      }).outputText };
    return nextLoad(url, context);
  },
});
const { window } = parseHTML("<!doctype html><html><body></body></html>");
Object.assign(globalThis, { window, document: window.document, Event: window.Event,
  CustomEvent: window.CustomEvent, IS_REACT_ACT_ENVIRONMENT: true });
function storage() {
  const values = new Map();
  return { getItem: (key) => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key), clear: () => values.clear() };
}
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
window.location = { pathname: "/chat", hash: "", search: "", protocol: "http:", host: "127.0.0.1:18100" };
globalThis.location = window.location;
window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
globalThis.cancelAnimationFrame = clearTimeout;
globalThis.fetch = window.fetch = async () => Response.json({});
const routeListeners = new Set();
let navigations = [], routerNavigations = [], recovery, ctx, ackRequests, ackTasks;
function navigate(path) {
  navigations.push(path);
  window.location.pathname = path;
  recovery?.observeNavigation(ctx, `http://127.0.0.1:18100${path}`);
  for (const notify of routeListeners) notify();
}
window.history = { state: null, pushState: (_state, _title, path) => navigate(path),
  replaceState: (_state, _title, path) => { window.location.pathname = path; window.location.hash = ""; for (const notify of routeListeners) notify(); } };
globalThis.history = window.history;
function routerNavigate(path) { routerNavigations.push(path); navigate(path); }
globalThis.reopenRouter = { push: routerNavigate };
const { act, createElement, useLayoutEffect, useSyncExternalStore } = await import("react");
globalThis.reopenRouteHook = () => useSyncExternalStore(
  (notify) => { routeListeners.add(notify); return () => routeListeners.delete(notify); },
  () => window.location.pathname,
);
const { createRoot } = await import("react-dom/client");
const { setNavigate } = await import("../../lib/nav/navigate.ts");
const { completeTabRouteNavigation } = await import("../../lib/tabs/navigation/route.ts");
const { useTabLifecycle } = await import("../../components/center-tabs/tab-actions/use-tab-lifecycle.ts");
const { afterNextPaint } = await import("../../lib/nav/after-paint.ts");
/** A tab click switches once the frame that lights the tab is painted. */
const painted = () => new Promise((resolve) => afterNextPaint(resolve));
const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");
const { flushCenterTabsPersist, readCenterTabsPayload, persistedState } = await import("../../lib/tabs/center-tabs-persistence.ts");
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const { runtimeState } = await import("../../lib/runtime-bridge/state.ts");
const { useWS } = await import("../../lib/net/ws/use-ws.ts");
const require = createRequire(import.meta.url);
const { createSelfUpdateReopen } = require("../../../desktop/main/self-update/self-update-reopen.js");
const origin = "http://127.0.0.1:18100";
let sockets = [];
class FixtureSocket {
  static OPEN = 1;
  readyState = 1;
  sent = [];
  constructor(url) { assert.equal(url, `${origin.replace("http", "ws")}/ws`); sockets.push(this); }
  send(raw) {
    if (raw === "ping") return;
    const value = JSON.parse(raw);
    this.sent.push(value);
    if (value.action === "list_branches") queueMicrotask(() => this.message("branches_list", {
      session_id: value.session_id, branches: [],
    }));
  }
  message(type, data) { this.onmessage?.({ data: JSON.stringify({ type, data }) }); }
  close() { this.readyState = 3; }
}
globalThis.WebSocket = FixtureSocket;
const noop = () => {};
let lifecycle;
function Receiver() {
  const pathname = globalThis.reopenRouteHook();
  useLayoutEffect(() => { completeTabRouteNavigation(pathname); }, [pathname]);
  const activeId = useCenterTabs((s) => s.activeId);
  lifecycle = useTabLifecycle({ activeId, cancelDrag: noop, setFocusedTabId: noop, showActive: noop,
    freezeWidthsForMouseClose: noop, releaseFrozenWidths: noop });
  useWS();
  return createElement("div", {}, ...lifecycle.tabs.map((tab) => createElement("button", {
    key: tab.id, "data-tab": tab.id, onClick: () => lifecycle.onTabClick(tab),
  }, tab.title || tab.id)));
}

async function setup(tabs, activeId, windowId = "main") {
  // The page before is left: what it had still to write lands under its own
  // window, as on pagehide, and not in the middle of this test.
  flushCenterTabsPersist();
  localStorage.clear(); sessionStorage.clear(); sockets = []; navigations = []; routerNavigations = []; ackRequests = []; ackTasks = [];
  window.location.pathname = "/chat";
  const intent = { schema: 1, update_id: "su_test", session_id: "origin", attempt: 1,
    reopen_id: "a".repeat(64), launch_kind: "activation", status: "pending", expires_at: Date.now() / 1000 + 60 };
  ctx = { id: windowId, win: { isDestroyed: () => false, webContents: {
    getURL: () => origin + window.location.pathname, send: noop,
  } } };
  recovery = createSelfUpdateReopen({ argv: ["--openprogram-self-update=su_test"], origin,
    fetchImpl: async (_url, init) => {
      if (init.method === "POST") {
        ackRequests.push(JSON.parse(init.body));
        // Observe the actual reducer state at the outgoing ACK boundary.
        assert.equal(useSessionStore.getState().rowsByView.origin?.["restored-message"]?.content, "restored transcript");
        assert.deepEqual(useSessionStore.getState().messageOrder.origin, ["restored-message"]);
      }
      return Response.json({ ...intent, status: init.method === "POST" ? "acknowledged" : "pending" });
    } });
  const startUrl = await recovery.resolveStartUrl(ctx, `${origin}/chat#token=${"x".repeat(43)}`);
  window.location.pathname = new URL(startUrl).pathname;
  window.openprogramDesktop = { isDesktop: true, windowId, selfUpdateReopen: {
    sessionLoaded: (sid) => { const result = recovery.sessionLoaded(ctx, sid); ackTasks.push(result); return result; },
  } };
  localStorage.setItem(`centerTabs:${windowId}`, JSON.stringify({ version: 2, tabs, activeId, groups: [], splitWebTabId: null, splitRatio: .5 }));
  useCenterTabs.setState(persistedState(readCenterTabsPayload()));
  useSessionStore.setState({ currentSessionId: null, activeChatKey: null, conversations: {}, rowsByView: {}, overlaysByView: {}, messageOrder: {} });
  runtimeState.conversations = {};
  runtimeState.currentSessionId = null;
}
function transcript(socket, id = "origin") {
  socket.message("session_loaded", { id, request_id: socket.sent.findLast(request => request.action === "load_session" && request.session_id === id)?.request_id, title: "Original conversation", turns: [{ id: "restored-message", rows: [
    { id: "restored-message", role: "user", rowKind: "user", content: "restored transcript", timestamp: 100 },
  ] }], window: { head_id: "restored-message", revision: 1, before: null, after: null, start: 0, end: 1, total: 1 },
  graph: [], settings: {}, head_id: "restored-message" });
}
async function mounted(check) {
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  setNavigate(routerNavigate);
  try {
    await act(async () => root.render(createElement(Receiver)));
    assert.equal(sockets.length, 1);
    await check(host, root, sockets[0]);
  } finally {
    await act(async () => root.unmount()); host.remove();
    setNavigate(null);
    await Promise.all(ackTasks);
  }
}
const other = { id: "s:other", kind: "session", sessionId: "other", title: "Other" };
const original = { id: "s:origin", kind: "session", sessionId: "origin", title: "Original" };
for (const [name, tabs, activeId] of [
  ["other session", [other], other.id],
  ["existing origin", [other, original], other.id],
  ["draft", [{ id: "s:local_draft", kind: "session", sessionId: "local_draft", draft: true, title: "Draft" }], "s:local_draft"],
]) test(`reopen restores origin once over persisted ${name} and ACKs only a loaded transcript`, async () => {
  await setup(tabs, activeId);
  await mounted(async (host, root, socket) => {
    const expectedActiveId = tabs.find(tab => tab.sessionId === "origin")?.id ?? activeId;
    assert.equal(window.location.pathname, "/s/origin");
    assert.deepEqual(ackRequests, []);
    // AppShell's route synchronization arrives after child effects on mount.
    await act(async () => useSessionStore.getState().setCurrentConv("origin"));
    await act(async () => socket.onopen());
    assert.ok(socket.sent.some((v) => v.action === "load_session" && v.session_id === "origin"));
    assert.equal(useCenterTabs.getState().activeId, expectedActiveId);
    assert.equal(useCenterTabs.getState().tabs.find(tab => tab.id === expectedActiveId).sessionId, "origin");
    if (expectedActiveId !== activeId) {
      assert.equal(useCenterTabs.getState().tabs.find(tab => tab.id === activeId).sessionId, "other");
    }
    assert.equal(host.querySelectorAll(`[data-tab="${expectedActiveId}"]`).length, 1);
    assert.deepEqual(ackRequests, []);
    await act(async () => { transcript(socket); await Promise.all(ackTasks); });
    assert.equal(ackRequests.length, 1);
    assert.equal(recovery.state().status, "acknowledged");
    await act(async () => { transcript(socket); await Promise.all(ackTasks); });
    assert.equal(ackRequests.length, 1);
    assert.equal(host.querySelectorAll(`[data-tab="${expectedActiveId}"]`).length, 1);
    assert.ok(!navigations.includes("/s/other") && !navigations.includes("/chat"));
  });
});

test("manual tab selection before loading cancels relocation and late ACK", async () => {
  await setup([other, original], original.id);
  await mounted(async (host, root, socket) => {
    await act(async () => useSessionStore.getState().setCurrentConv("origin"));
    await act(async () => { host.querySelector('[data-tab="s:other"]').click(); await painted(); });
    assert.equal(window.location.pathname, "/s/other");
    assert.equal(recovery.state().status, "manual_navigation");
    await act(async () => { transcript(socket); await Promise.all(ackTasks); });
    assert.deepEqual(ackRequests, []);
    const url = await recovery.resolveStartUrl(ctx, `${origin}/chat#token=${"x".repeat(43)}`);
    assert.equal(new URL(url).pathname, "/chat");
    assert.equal(window.location.pathname, "/s/other");
    assert.equal(host.querySelectorAll('[data-tab="s:origin"]').length, 1);
  });
});

test("remount before ACK reuses the persisted origin tab", async () => {
  await setup([other], other.id);
  await mounted(async () => {
    await act(async () => useSessionStore.getState().setCurrentConv("origin"));
    assert.equal(useCenterTabs.getState().activeId, "s:other");
    assert.deepEqual(ackRequests, []);
  });
  assert.equal(sockets[0].readyState, 3);
  useCenterTabs.setState(persistedState(readCenterTabsPayload()));
  sockets = [];
  await mounted(async (host, root, socket) => {
    assert.equal(host.querySelectorAll('[data-tab="s:origin"]').length, 0);
    assert.equal(useCenterTabs.getState().tabs[0].sessionId, "origin");
    assert.equal(host.querySelectorAll('[data-tab="s:other"]').length, 1);
    await act(async () => { transcript(socket); await Promise.all(ackTasks); });
    assert.equal(ackRequests.length, 1);
  });
});

test("detached window keeps its own persisted tabs and never ACKs main recovery", async () => {
  await setup([other], other.id, "detached");
  const mainTabs = JSON.stringify({ version: 2, tabs: [original], activeId: original.id });
  localStorage.setItem("centerTabs:main", mainTabs);
  await mounted(async (host, root, socket) => {
    assert.equal(host.querySelectorAll('[data-tab="s:origin"]').length, 0);
    assert.equal(useCenterTabs.getState().activeId, other.id);
    await act(async () => { transcript(socket); await Promise.all(ackTasks); });
    assert.deepEqual(ackRequests, []);
    flushCenterTabsPersist();
    assert.equal(localStorage.getItem("centerTabs:main"), mainTabs);
    assert.notEqual(window.location.pathname, "/s/origin");
  });
});


test("session navigation preserves draft input through intermediate state and deletion", async () => {
  await setup([other], other.id, "detached");
  await mounted(async () => {
    const tabId = useCenterTabs.getState().activeId;
    await act(async () => useSessionStore.getState().setCurrentConv("other"));
    useSessionStore.getState().setComposerInputFor("other", "keep this input");
    await act(async () => useCenterTabs.getState().openSessionTab("next", "Next"));
    assert.equal(window.location.pathname, "/s/next");
    // AppShell/session loading can still report the old session before the
    // new route's load finishes. It must not become another navigation.
    await act(async () => useSessionStore.getState().setCurrentConv("other"));
    assert.equal(useCenterTabs.getState().tabs.find(t => t.id === tabId).sessionId, "next");
    assert.equal(useCenterTabs.getState().tabs.find(t => t.id === tabId).sessionHistory.entries.length, 2);
    await act(async () => useCenterTabs.getState().navigateSessionHistory(-1));
    assert.equal(window.location.pathname, "/s/other");
    assert.equal(useSessionStore.getState().composerDrafts.other, "keep this input");
    await act(async () => useCenterTabs.getState().navigateSessionHistory(1));
    assert.equal(window.location.pathname, "/s/next");
    await act(async () => useSessionStore.setState({ conversations: { other: {title: "Other"}, next: {title: "Next"} } }));
    await act(async () => useSessionStore.setState({ conversations: { next: {title: "Next"} } }));
    await act(async () => useCenterTabs.getState().navigateSessionHistory(-1));
    assert.equal(window.location.pathname, "/s/next");
    assert.deepEqual(useCenterTabs.getState().tabs.find(t => t.id === tabId).sessionHistory.entries.map(e => e.sessionId), ["next"]);
  });
});

test("back restores the same unsent draft and its typed input", async () => {
  await setup([other], other.id, "detached");
  await mounted(async () => {
    let draft;
    await act(async () => { draft = useCenterTabs.getState().openDraftSessionTab(); });
    const id = useCenterTabs.getState().activeId;
    useSessionStore.getState().setComposerInputFor(draft, "unsent text");
    await act(async () => useCenterTabs.getState().openSessionTab("target", "Target"));
    assert.equal(window.location.pathname, "/s/target");
    await act(async () => useCenterTabs.getState().navigateSessionHistory(-1));
    assert.equal(window.location.pathname, "/chat");
    assert.equal(useSessionStore.getState().activeChatKey, draft);
    assert.equal(useSessionStore.getState().composerDrafts[draft], "unsent text");
    assert.equal(useCenterTabs.getState().activeId, id);
    await act(async () => useCenterTabs.getState().navigateSessionHistory(1));
    assert.equal(window.location.pathname, "/s/target");
  });
});

for (const hidden of [false, true]) for (const route of ["/settings", "/s/other", "/chat"]) test(`final tab close leaves no visible tabs from ${route}, hidden=${hidden}`, async () => {
  await setup([other], other.id, "detached");
  await mounted(async () => {
    await act(async () => useSessionStore.getState().setCurrentConv("other"));
    await act(async () => navigate(route));
    if (hidden) await act(async () => {
      const store = useCenterTabs.getState();
      const pageId = store.ensureWebTab("https://retained.test");
      store.markAgentWebTab(pageId, "other");
    });
    const tab = useCenterTabs.getState().tabs.find(t => t.kind === "session");
    await act(async () => lifecycle.onTabClose({ stopPropagation() {} }, tab));
    await act(async () => lifecycle.finishClose(tab));
    assert.equal(window.location.pathname, "/chat");
    const state = useCenterTabs.getState();
    assert.equal(state.tabs.length, hidden ? 1 : 0);
    assert.equal(state.activeId, null);
    if (hidden) assert.equal(state.tabs[0].agentSessionId, "other");
    assert.equal(useSessionStore.getState().currentSessionId, null);
  });
  sockets = [];
  await mounted(async () => {
    assert.equal(useCenterTabs.getState().activeId, null);
    assert.equal(useCenterTabs.getState().tabs.length, hidden ? 1 : 0);
  });
});

test("Back to New tab clears the session route and Forward restores the draft", async () => {
  await setup([], null, "detached");
  await mounted(async () => {
    await act(async () => useCenterTabs.getState().openNewTabPage());
    const home = useCenterTabs.getState().activeId;
    let draft;
    await act(async () => { draft = useCenterTabs.getState().claimDraftSessionTab(); });
    await act(async () => useCenterTabs.getState().openSessionTab("next", "Next"));
    await act(async () => useSessionStore.getState().setCurrentConv("next"));
    await act(async () => useCenterTabs.getState().navigateSessionHistory(-1));
    await act(async () => useCenterTabs.getState().navigateSessionHistory(-1));
    assert.equal(useCenterTabs.getState().activeId, home);
    assert.equal(useCenterTabs.getState().tabs.length, 1);
    assert.equal(window.location.pathname, "/chat");
    await act(async () => useCenterTabs.getState().navigateSessionHistory(1));
    assert.equal(useCenterTabs.getState().tabs[0].sessionId, draft);
    assert.equal(useSessionStore.getState().activeChatKey, draft);
  });
});

test("Back on /chat clears an acknowledged session and survives remount", async () => {
  await setup([], null, "detached");
  let home;
  await mounted(async () => {
    await act(async () => useCenterTabs.getState().openNewTabPage());
    home = useCenterTabs.getState().activeId;
    await act(async () => useCenterTabs.getState().openSessionTab("acknowledged", "Acknowledged"));
    await act(async () => {
      useSessionStore.getState().setCurrentConv("acknowledged");
      navigate("/chat");
    });
    await act(async () => useCenterTabs.getState().navigateSessionHistory(-1));
    assert.equal(useSessionStore.getState().currentSessionId, null);
    assert.equal(useCenterTabs.getState().activeId, home);
  });
  sockets = [];
  await mounted(async () => {
    assert.equal(useCenterTabs.getState().activeId, home);
    assert.equal(useCenterTabs.getState().tabs[0].kind, "ntp");
    await act(async () => useCenterTabs.getState().navigateSessionHistory(1));
    assert.equal(useCenterTabs.getState().tabs[0].sessionId, "acknowledged");
  });
});

test("returning from Files restores its launcher after visiting a management page", async () => {
  const home = { id: "ntp:route-origin", kind: "ntp", title: "" };
  await setup([home], home.id, "detached");
  useCenterTabs.setState({ navigationRoute: undefined });
  await mounted(async () => {
    await act(async () => {
      useCenterTabs.getState().recordRouteNavigation("/skills");
      navigate("/skills");
    });
    await act(async () => useCenterTabs.getState().openBuiltinTab("files"));
    assert.equal(window.location.pathname, "/chat");
    await act(async () => useCenterTabs.getState().navigateHistory(-1));
    assert.equal(window.location.pathname, "/skills");
    assert.equal(useCenterTabs.getState().navigationRoute, "/skills");
    assert.equal(useCenterTabs.getState().activeId, home.id);
    await act(async () => useCenterTabs.getState().navigateHistory(1));
    assert.equal(window.location.pathname, "/chat");
    assert.equal(useCenterTabs.getState().tabs.find(tab => tab.id === useCenterTabs.getState().activeId).page, "files");
  });
});

const managementPaths = ["/agents", "/agents/main", "/settings/general", "/skills/second", "/programs", "/applications", "/chats", "/tasks"];
for (const path of managementPaths) test(`current tab stays on its current page ${path}`, async () => {
  await setup([other], other.id, "detached");
  await mounted(async () => {
    await act(async () => { useCenterTabs.getState().recordRouteNavigation(path); navigate(path); });
    const before = structuredClone(useCenterTabs.getState().tabs);
    await act(async () => { lifecycle.onTabClick(useCenterTabs.getState().tabs.find(tab => tab.id === other.id)); await painted(); });
    assert.equal(window.location.pathname, path);
    assert.equal(useCenterTabs.getState().navigationRoute, path);
    assert.deepEqual(useCenterTabs.getState().tabs, before);
    await act(async () => useCenterTabs.getState().navigateHistory(-1));
    assert.equal(window.location.pathname, "/s/other");
    await act(async () => useCenterTabs.getState().navigateHistory(1));
    assert.equal(window.location.pathname, path);
  });
});

for (const entry of ["click", "activate"]) test(`retained Agents page restores through ${entry}`, async () => {
  const agents = { ...other, navigationRoute: "/agents" };
  await setup([agents, original], original.id, "detached");
  await mounted(async () => {
    if (entry === "activate") await act(async () => useCenterTabs.getState().setActive(agents.id));
    else await act(async () => { lifecycle.onTabClick(useCenterTabs.getState().tabs.find(tab => tab.id === agents.id)); await painted(); });
    assert.equal(window.location.pathname, "/agents");
    assert.equal(useCenterTabs.getState().navigationRoute, "/agents");
  });
});

test("late provider route commit cannot override switching back to the chat tab", async () => {
 const provider = { ...original, navigationRoute: "/settings/providers/ollama" };
 await setup([other, provider], other.id, "detached");
 await mounted(async () => {
   await act(async () => navigate("/s/other"));
   const requests = [];
   setNavigate(path => requests.push(path));
   const before = structuredClone(useCenterTabs.getState().tabs.find(t => t.id === other.id));
   await act(async () => { lifecycle.onTabClick(useCenterTabs.getState().tabs.find(t => t.id === provider.id)); await painted(); });
   assert.deepEqual(requests, ["/settings/providers"]);
   await act(async () => { lifecycle.onTabClick(useCenterTabs.getState().tabs.find(t => t.id === other.id)); await painted(); });
   await act(async () => routerNavigate(requests[0]));
   assert.equal(window.location.pathname, "/s/other");
   assert.equal(useCenterTabs.getState().activeId, other.id);
   assert.deepEqual(useCenterTabs.getState().tabs.find(t => t.id === other.id), before);
   setNavigate(routerNavigate);
 });
});

test("Back before provider host commits preserves conversation history", async () => {
 await setup([other], other.id, "detached");
 await mounted(async () => {
   await act(async () => navigate("/s/other"));
   const requests = [];
   setNavigate(path => requests.push(path));
   await act(async () => {
     useCenterTabs.getState().recordRouteNavigation("/settings/providers/ollama");
     const { navigateTabRoute } = await import("../../lib/tabs/navigation/route.ts");
     navigateTabRoute("/settings/providers/ollama");
   });
   assert.deepEqual(requests, ["/settings/providers"]);
   await act(async () => useCenterTabs.getState().navigateHistory(-1));
   const before = structuredClone(useCenterTabs.getState().tabs);
   await act(async () => routerNavigate(requests[0]));
   assert.equal(window.location.pathname, "/s/other");
   assert.deepEqual(useCenterTabs.getState().tabs, before);
   setNavigate(routerNavigate);
 });
});
