/**
 * The Live Control row in the composer's options menu: offered when the
 * built-in `live_control` application is enabled on a supported host,
 * toggles in-chat Live Control directly inside the existing Composer
 * (no separate floating window), and reflects active state live.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/voice/recorder": "export class VoiceRecorder { constructor() { throw new Error('No microphone should be opened'); } }",
    "../../top-bar": "export const AgentBadge = () => null; export const AgentConfigBadge = () => null; export const HarnessBadge = () => null; export const PermissionBadge = () => null;",
    "../../badges/context-badge": "export const ContextBadge = () => null;",
    "./menu-pieces": `
      import { createElement } from "react";
      export const ToolChip = () => null;
      export const PlusMenuRow = ({ active, label, trailing, onSelect }) =>
        createElement("button", { "data-row": label, "data-active": String(active), onClick: onSelect }, label, trailing);`,
    "./knowledge-menu": "export const KnowledgeMenu = () => null;",
    "@/components/ui/dropdown-menu": `
      import { createElement } from "react";
      const Pass = ({ children }) => createElement("div", null, children);
      export const DropdownMenu = Pass, DropdownMenuContent = Pass, DropdownMenuItem = Pass, DropdownMenuTrigger = Pass;
      export const DropdownMenuSeparator = () => null;`,
  },
});
installDom({
  storage: {
    application_list: "[]",
    application_builtin_list: JSON.stringify([{ id: "live_control", enabled: true, loaded: true, entries: [] }]),
  },
});

const { createElement, createRef } = await import("react");

const bridge = { platform: "darwin" };
window.openprogramDesktop = bridge;
globalThis.fetch = async () => new Promise(() => {});

const { useLiveControlStore } = await import("../../lib/live-control/live-control-store.ts");
const { ControlsCluster } = await import("../../components/chat/composer/controls/controls-cluster.tsx");

const cluster = (plusMenuOpen) => createElement(ControlsCluster, {
  bound: null, plusMenuOpen, setPlusMenuOpen() {}, onPickImages() {},
  pendingImagesCount: 0, pendingDocsCount: 0,
  webSearchEnabled: false, toggleWebSearch() {},
  fastEnabled: false, fastSupported: false, fastHint: "", toggleFast() {},
  unattended: false, toggleUnattended() {},
  sandboxEnabled: false, sandboxAvailable: false, sandboxReason: null, toggleSandbox() {},
  chatAgent: {}, chatModel: undefined, noEnabledModels: false,
  thinking: "", thinkingOptions: [], setThinking() {},
  thinkingMenuOpen: false, setThinkingMenuOpen() {}, thinkingTriggerRef: createRef(),
});
const row = (view) => view.container.querySelector('[data-row="Live Control"]');

test("the row toggles in-chat Live Control, carries no shortcut, and tracks store state", async () => {
  const toggles = [];
  const origToggle = useLiveControlStore.getState().toggle;
  useLiveControlStore.setState({
    active: false,
    toggle: async (sid) => {
      toggles.push(sid ?? null);
      useLiveControlStore.setState((s) => ({ active: !s.active }));
    },
  });
  try {
    const view = await render(cluster(true));
    assert.equal(row(view).getAttribute("data-active"), "false");
    assert.equal(row(view).textContent, "Live Control");
    await view.act(() => row(view).click());
    assert.equal(toggles.length, 1);
    assert.equal(row(view).getAttribute("data-active"), "true");
    await view.act(() => { useLiveControlStore.setState({ active: false }); });
    assert.equal(row(view).getAttribute("data-active"), "false");
    await view.unmount();
  } finally {
    useLiveControlStore.setState({ active: false, toggle: origToggle });
  }
});

test("Live Control is told of the conversation it opens in, once the server has that conversation", async () => {
  const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");
  const { useSessionStore } = await import("../../lib/session-store/index.ts");
  const { subscribeQuickEntry } = await import("../../lib/desktop/bridge/bridge-quick-entry.ts");
  const prior = { live: useLiveControlStore.getState(), tabs: useCenterTabs.getState().tabs };
  const opened = [];
  useLiveControlStore.setState({ active: false, toggle: async (sid) => { opened.push(sid); } });
  let shortcut;
  subscribeQuickEntry({ liveControl: { onToggleInline: (run) => { shortcut = run; } } });
  const view = await render(cluster(true));
  try {
    for (const [sessionId, draft] of [["local_saved", false], ["local_new", true]]) {
      useCenterTabs.setState({ tabs: [{ id: `session:${sessionId}`, kind: "session", title: "", sessionId, draft }] });
      await view.act(() => useSessionStore.setState({ currentSessionId: sessionId }));
      await view.act(() => row(view).click());
      await view.act(() => shortcut());
    }
    assert.deepEqual(opened, ["local_saved", "local_saved", undefined, undefined]);
  } finally {
    await view.unmount();
    useSessionStore.setState({ currentSessionId: null });
    useCenterTabs.setState({ tabs: prior.tabs });
    useLiveControlStore.setState(prior.live, true);
  }
});

test("the row is absent on unsupported platforms when server support is not reported", async () => {
  window.openprogramDesktop = { platform: "win32" };
  const view = await render(cluster(true));
  assert.equal(row(view), null);
  await view.unmount();
  window.openprogramDesktop = bridge;
});
