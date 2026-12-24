/** A conversation in a small window above other programs, the way back, and what closed windows leave behind. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const log = (globalThis.__log = []);
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/format-utils/toast": "export const showToast = (message, options) => globalThis.__log.push(['toast', message, options?.tone]);",
    "@/lib/desktop/desktop-bridge": "export const desktopBridge = () => window.openprogramDesktop ?? null; export const buildTransferPayload = (subject) => ({ subject });",
    "@/lib/tabs/navigation/open-session": "export const openNewChat = () => { globalThis.__log.push(['new chat']); return 'draft'; };",
    "@/components/ui/tooltip": "export const HoverTip = ({ children }) => children;",
  },
});
installDom({ pathname: "/chat" });
const { createElement } = await import("react");
const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const { openInSmallWindow, moveToMainWindow, runSmallWindowAction } = await import("../../components/center-tabs/tab-actions/small-window.ts");
const { isSmallWindow } = await import("../../lib/desktop/small-window.ts");
const { showNamedConversation } = await import("../../lib/desktop/small-window-holders.ts");
const { ToMainButton } = await import("../../components/center-tabs/strip/to-main-button.tsx");
const { forgetLostWindows } = await import("../../lib/desktop/window-storage.ts");
const text = (en) => en;
const session = (id) => ({ id: `s:${id}`, kind: "session", title: id, sessionId: id });

function bridgeOf(over = {}) {
  const { tabTransfer = {}, ...rest } = over;
  return {
    isDesktop: true, windowId: "main",
    openSmallWindow: async (...args) => { log.push(["open", ...args]); return true; },
    closeWindow: () => log.push(["close window"]),
    tabTransfer: {
      prepare: () => { log.push(["prepare"]); return "token"; },
      cancel: async (token) => { log.push(["cancel", token]); return true; },
      detach: async (token, small) => { log.push(["detach", token, small]); return "window-small-1"; },
      deliverToMain: async (token) => { log.push(["to main", token]); return true; },
      ...tabTransfer,
    },
    ...rest,
  };
}
function reset(...ids) {
  log.length = 0;
  localStorage.clear();
  useCenterTabs.setState({ tabs: ids.map(session), activeId: ids[0] ? `s:${ids[0]}` : null, groups: [], splitWebTabId: null, closedTabs: [] });
}

test("a tab moves; the window's only tab leaves a new chat behind", async () => {
  reset("a", "b");
  await openInSmallWindow("a", bridgeOf(), text);
  assert.deepEqual(log, [["prepare"], ["detach", "token", true]]);
  reset("a");
  await openInSmallWindow("a", bridgeOf(), text);
  assert.deepEqual(log, [["prepare"], ["new chat"], ["detach", "token", true]]);
});

test("a conversation without a tab opens there, and one a small window shows comes to the front", async () => {
  reset("a");
  await openInSmallWindow("z", bridgeOf(), text);
  assert.deepEqual(log, [["open", "z", []]]);
  reset("a", "b");
  localStorage.setItem("centerTabs:window-small-9", JSON.stringify({ tabs: [session("a")] }));
  localStorage.setItem("centerTabs:window-5", JSON.stringify({ tabs: [session("a")] }));
  await openInSmallWindow("a", bridgeOf(), text);
  assert.deepEqual(log, [["open", "a", ["window-small-9"], true]]);
  log.length = 0;
  await openInSmallWindow("a", bridgeOf({ openSmallWindow: async () => false }), text);
  assert.deepEqual(log, [["prepare"], ["detach", "token", true]], "that window is closed");
});

test("the shortcut takes the open conversation", async () => {
  reset("a", "b");
  await runSmallWindowAction(bridgeOf(), null, text);
  assert.deepEqual(log, [["prepare"], ["detach", "token", true]]);
  reset();
  await runSmallWindowAction(bridgeOf(), null, text);
  assert.deepEqual(log, [["toast", "Open a conversation first.", undefined]]);
  reset("a");
  await runSmallWindowAction(bridgeOf({ windowId: "window-small-1" }), null, text);
  assert.deepEqual(log, [["prepare"], ["to main", "token"]]);
  rejected("invalid");
  assert.equal(log.at(-1)[2], "error", "a move that ends for another reason is said");
});

test("the shortcut pressed twice moves once", async () => {
  reset("a", "b");
  let moved;
  const bridge = bridgeOf({ tabTransfer: { detach: () => new Promise((resolve) => { moved = resolve; }) } });
  const first = runSmallWindowAction(bridge, null, text);
  await runSmallWindowAction(bridge, null, text);
  assert.deepEqual(log, [["prepare"]]);
  moved("window-small-1");
  await first;
  await runSmallWindowAction(bridgeOf(), null, text);
  assert.equal(log.at(-1)[0], "detach", "and again once it is done");
});

test("a conversation a notification names is shown in the small window that has it", async () => {
  const here = (id) => log.push(["here", id]);
  reset("a");
  localStorage.setItem("centerTabs:window-small-9", JSON.stringify({ tabs: [session("z"), session("a")] }));
  window.openprogramDesktop = bridgeOf();
  await showNamedConversation("z", here);
  assert.deepEqual(log, [["open", "z", ["window-small-9"], true]]);
  log.length = 0;
  await showNamedConversation("a", here);
  await showNamedConversation("other", here);
  assert.deepEqual(log, [["here", "a"], ["here", "other"]], "this window has it, or none has");
  log.length = 0;
  window.openprogramDesktop = bridgeOf({ openSmallWindow: async () => false });
  await showNamedConversation("z", here);
  assert.deepEqual(log, [["here", "z"]], "the small window was closed");
  delete window.openprogramDesktop;
  await showNamedConversation("z", here);
  assert.equal(log.length, 2, "a browser");
});

test("a failure is said and the tab stays", async () => {
  reset("a", "b");
  await openInSmallWindow("b", bridgeOf({ tabTransfer: { detach: async () => null } }), text);
  assert.equal(log.at(-1)[0], "toast");
  assert.equal(useCenterTabs.getState().activeId, "s:b");
  reset();
  await openInSmallWindow("z", bridgeOf({ openSmallWindow: async () => { throw new Error("gone"); } }), text);
  assert.equal(log.at(-1)[2], "error");
});

function rejected(reason) { window.dispatchEvent(new CustomEvent("op-tab-transfer-rejected", { detail: { token: "token", reason } })); }

test("the way back hands the conversation to the main window", async () => {
  const bridge = bridgeOf({ windowId: "window-small-1" });
  assert.equal(isSmallWindow(bridge), true);
  assert.equal(isSmallWindow(bridgeOf()), false);
  reset("a");
  await moveToMainWindow(bridge, text);
  assert.deepEqual(log, [["prepare"], ["to main", "token"]]);
  rejected("duplicate");
  assert.deepEqual(log.at(-1), ["close window"], "the main window already shows it");
  rejected("duplicate");
  assert.equal(log.length, 3, "answered once");

  reset("a");
  useSessionStore.setState({ composerDrafts: { a: "not sent yet" } });
  await moveToMainWindow(bridge, text);
  rejected("duplicate");
  assert.match(log.at(-1)[1], /unsent text stays in this window/);
  useSessionStore.setState({ composerDrafts: {} });

  reset("a", "b");
  await moveToMainWindow(bridge, text);
  rejected("duplicate");
  assert.deepEqual(useCenterTabs.getState().tabs.map((tab) => tab.id), ["s:b"], "a window with more keeps the rest");

  reset("a");
  await moveToMainWindow(bridgeOf({ windowId: "window-small-1", tabTransfer: { deliverToMain: async () => false } }), text);
  assert.deepEqual(log.slice(1).map(([what]) => what), ["cancel", "toast"]);
});

test("the button for the way back is in a small window only", async () => {
  window.openprogramDesktop = bridgeOf();
  const main = await render(createElement(ToMainButton));
  assert.equal(main.container.querySelector("[data-to-main]"), null);
  await main.unmount();
  window.openprogramDesktop = bridgeOf({ windowId: "window-small-1" });
  const small = await render(createElement(ToMainButton));
  assert.equal(small.container.querySelector("[data-to-main]").getAttribute("aria-label"), "Move to the main window");
  await small.unmount();
});

test("what is kept for a window that cannot come back is removed", async () => {
  reset();
  for (const id of ["window-open", "window-closed", "window-lost", "window-moving"]) localStorage.setItem(`centerTabs:${id}`, "{}");
  localStorage.setItem("centerTabs:main", "{}");
  localStorage.setItem("openprogram.sessionDraftState:window-lost", "{}");
  localStorage.setItem("openprogram.tabTransferJournal:window-moving", JSON.stringify({ version: 1, entries: { token: { token: "token" } } }));
  await forgetLostWindows(bridgeOf({ windowId: "window-open", knownWindows: async () => [] }));
  await forgetLostWindows(bridgeOf({ knownWindows: async () => null }));
  await forgetLostWindows(bridgeOf());
  assert.ok(localStorage.getItem("centerTabs:window-lost"));
  await forgetLostWindows(bridgeOf({ knownWindows: async () => ["main", "window-open", "window-closed"] }));
  assert.equal(localStorage.getItem("centerTabs:window-lost"), null);
  assert.equal(localStorage.getItem("openprogram.sessionDraftState:window-lost"), null);
  for (const id of ["main", "window-open", "window-closed"]) assert.ok(localStorage.getItem(`centerTabs:${id}`), id);
});
