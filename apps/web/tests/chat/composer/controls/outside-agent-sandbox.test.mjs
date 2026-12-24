/** The Sandbox switch in a conversation an outside agent runs: the agent refuses to run while it is on. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "../../top-bar": "export const AgentBadge = () => null; export const AgentConfigBadge = () => null; export const HarnessBadge = () => null; export const PermissionBadge = () => null;",
    "../../badges/context-badge": "export const ContextBadge = () => null;",
    "../state/use-session-agent-settings": "export const useSessionAgentSettings = () => ({ chat: globalThis.chatAgent });",
  },
});
installDom();
globalThis.HTMLFormElement ??= window.HTMLFormElement ?? class HTMLFormElement extends window.HTMLElement {};

const { act, createElement, createRef } = await import("react");
const { ControlsCluster } = await import("../../../../components/chat/composer/controls/controls-cluster.tsx");

async function chips(harness, sandboxEnabled) {
  globalThis.chatAgent = harness ? { harness } : {};
  let turned = 0;
  const view = await render(createElement(ControlsCluster, {
    bound: null, plusMenuOpen: false, setPlusMenuOpen() {}, onPickImages() {},
    pendingImagesCount: 0, pendingDocsCount: 0, webSearchEnabled: true, toggleWebSearch() {},
    fastEnabled: false, fastSupported: true, fastHint: "", toggleFast() {},
    unattended: false, toggleUnattended() {},
    sandboxEnabled, sandboxAvailable: true, sandboxReason: null, toggleSandbox() { turned += 1; },
    chatAgent: {}, chatModel: "model", noEnabledModels: false,
    thinking: "low", thinkingOptions: [{ value: "low" }], setThinking() {},
    thinkingMenuOpen: false, setThinkingMenuOpen() {}, thinkingTriggerRef: createRef(),
  }));
  const chip = view.container.querySelector('[aria-label="Sandbox"]');
  if (chip) await act(async () => chip.click());
  const search = !!view.container.querySelector('[aria-label="Web Search"]');
  await view.unmount();
  return { search, shown: !!chip, turned };
}

test("an outside agent keeps the switch that stops it reachable, and nothing else", async () => {
  const blocked = await chips("claude-code", true);
  assert.equal(blocked.shown, true);
  assert.equal(blocked.turned, 1, "the chip turns it off");
  assert.equal(blocked.search, false);
  assert.equal((await chips("claude-code", false)).shown, false);
  assert.equal((await chips(null, true)).shown, true);
});
