import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, memoryStorage } from "../_support/dom.mjs";

const newSessionCalls = [];
globalThis.__openNewChatCalls = newSessionCalls;

installLoader({
  stubs: {
    "@/components/sidebar/sessions/helpers": "export const displayTitle = (c) => c?.title || ''; export const wsSend = () => {};",
    "@/lib/runtime-bridge/session/conversations": "export const newSession = (id) => globalThis.__openNewChatCalls.push(id);",
    "@/lib/runtime-bridge/state": "export const runtimeState = { conversations: {}, currentSessionId: null }; export const getSocket = () => null;",
    "@/lib/tabs/navigation/preload-session": "export const preloadSession = () => {};",
  },
});

const window = installDom();
globalThis.localStorage = window.localStorage = memoryStorage();
globalThis.sessionStorage = window.sessionStorage = memoryStorage();
window.location = { pathname: "/applications", search: "", hash: "" };
window.history = {
  state: null,
  pushState(_s, _t, path) {
    window.location.pathname = path;
  },
  replaceState(_s, _t, path) {
    window.location.pathname = path;
  },
};

const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");
const { isReusableDraft, openNewChat } = await import("../../lib/tabs/navigation/open-session.ts");

function resetTabs() {
  newSessionCalls.length = 0;
  useCenterTabs.setState({
    tabs: [],
    activeId: null,
    split: null,
    activePane: "primary",
    fullscreen: false,
    closedHistory: [],
  });
}

beforeEach(resetTabs);

test("isReusableDraft rejects draft tabs currently showing a sidebar navigationRoute", () => {
  const draftId = useCenterTabs.getState().openDraftSessionTab();
  const initialTab = useCenterTabs.getState().tabs[0];
  assert.equal(isReusableDraft(initialTab), true, "plain empty draft is reusable");

  useCenterTabs.getState().recordRouteNavigation("/applications");
  const routeTab = useCenterTabs.getState().tabs[0];
  assert.equal(routeTab.navigationRoute, "/applications");
  assert.equal(isReusableDraft(routeTab), false, "draft tab displaying /applications must not be reused as empty New chat");

  const opened = openNewChat();
  assert.notEqual(opened, draftId, "openNewChat opens a fresh draft instead of reusing the /applications tab");
  const s = useCenterTabs.getState();
  const active = s.tabs.find((t) => t.id === s.activeId);
  assert.equal(active?.sessionId, opened);
  assert.equal(active?.navigationRoute, undefined);
  assert.equal(s.tabs.length, 2, "the /applications tab stays intact alongside the new draft");
  assert.deepEqual(newSessionCalls, [opened]);
});

test("openNewChat skips ntp tabs carrying a navigationRoute instead of hijacking them", () => {
  useCenterTabs.getState().openNewTabPage();
  const ntpTabId = useCenterTabs.getState().activeId;
  useCenterTabs.getState().recordRouteNavigation("/programs");
  const opened = openNewChat();

  const s = useCenterTabs.getState();
  const active = s.tabs.find((t) => t.id === s.activeId);
  assert.equal(active?.kind, "session");
  assert.equal(active?.sessionId, opened);
  assert.equal(active?.navigationRoute, undefined);
  const original = s.tabs.find((t) => t.id === ntpTabId);
  assert.equal(original?.navigationRoute, "/programs", "original /programs ntp tab remains untouched");
});
