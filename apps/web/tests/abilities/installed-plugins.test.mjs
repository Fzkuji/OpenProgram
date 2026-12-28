// Installed plugins enable directly without a blocking trust-elevation dialog.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  cssModules: "empty",
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": [
      "export const BlocksIcon = () => null;",
      "export const SearchIcon = () => null;",
      "export const XIcon = () => null;",
    ].join("\n"),
    "@/lib/abilities/plugins-store": [
      "export const usePluginsStore = () => ({",
      "  plugins: globalThis.__plugins ?? [],",
      "  toggle: async (name, enabled) => {",
      "    (globalThis.__toggled ??= []).push([name, enabled]);",
      "    return globalThis.__toggleReply ?? { name, enabled, loaded: enabled };",
      "  },",
      "  uninstall: async () => ({ success: true, log: '' }),",
      "  reload: async () => ({}),",
      "});",
    ].join("\n"),
  },
  replace: {
    "/components/ui/switch.tsx": "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, ...rest }) => h('button', { role: 'switch', 'aria-checked': String(checked), onClick: () => onCheckedChange(!checked), ...rest });",
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;",
    "/components/plugins/dialogs/plugin-options-dialog.tsx": "export const PluginOptionsDialog = () => null;",
    "/components/plugins/dialogs/validate-plugin.tsx": "export const ValidatePluginDialog = () => null;",
    "/components/plugins/dialogs/plugin-detail.tsx": "export const PluginDetailDialog = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { InstalledList } = await import("../../components/plugins/views/installed-list.tsx");

const click = (view, node) => view.act(async () => {
  node.click();
  await Promise.resolve();
});

let view;
afterEach(async () => {
  await view?.unmount();
  view = null;
  globalThis.__plugins = [];
  globalThis.__toggled = [];
  globalThis.__toggleReply = undefined;
});

test("enabling an installed plugin calls toggle directly without opening a trust dialog", async () => {
  globalThis.__plugins = [
    { name: "demo", version: "1.0.0", description: "Demo plugin", source: "path", trust: "community", enabled: false, loaded: false },
  ];
  view = await render(h(InstalledList));
  const toggleBtn = view.container.querySelector('[aria-label="Enable demo"]');
  assert.ok(toggleBtn);
  await click(view, toggleBtn);
  assert.deepEqual(globalThis.__toggled, [["demo", true]]);
  assert.equal(view.container.querySelector('[role="alert"]'), null);
  assert.doesNotMatch(view.container.textContent, /Raise trust level/);
});

test("a backend trust or load error renders inline instead of a blocking dialog", async () => {
  globalThis.__plugins = [
    { name: "locked", version: "1.0.0", description: "Explicitly downgraded", source: "git", trust: "untrusted", enabled: false, loaded: false },
  ];
  globalThis.__toggleReply = { error: "trust=untrusted; please elevate trust before enabling", code: "trust" };
  view = await render(h(InstalledList));
  await click(view, view.container.querySelector('[aria-label="Enable locked"]'));
  assert.deepEqual(globalThis.__toggled, [["locked", true]]);
  const alert = view.container.querySelector('[role="alert"]');
  assert.ok(alert);
  assert.match(alert.textContent, /trust=untrusted/);
  assert.doesNotMatch(view.container.textContent, /Raise trust level/);
});
