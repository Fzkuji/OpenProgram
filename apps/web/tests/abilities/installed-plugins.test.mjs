// Installed plugins turn on with one click; one that waits for trust asks once, with the reason.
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
      "    return (globalThis.__toggleReplies ?? []).shift() ?? { name, enabled, loaded: enabled };",
      "  },",
      "  setTrust: async (name, level) => { globalThis.__toggled.push([name, level]); },",
      "  uninstall: async () => ({ success: true, log: '' }),",
      "  reload: async () => ({}),",
      "});",
    ].join("\n"),
  },
  replace: {
    "/components/ui/switch.tsx": "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, ...rest }) => h('button', { role: 'switch', 'aria-checked': String(checked), onClick: () => onCheckedChange(!checked), ...rest });",
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (asked) => { (globalThis.__confirmed ??= []).push(asked.description); return globalThis.__answer; };",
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
  globalThis.__toggleReplies = [];
  globalThis.__confirmed = [];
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
});

test("a plugin that waits for trust shows why, and one answer trusts it and turns it on", async () => {
  const why = "locked stays off until you trust it. The check of its files found: ...";
  globalThis.__plugins = [
    { name: "locked", version: "1.0.0", description: "", source: "git", trust: "untrusted", enabled: false, loaded: false },
  ];
  globalThis.__toggled = [];
  view = await render(h(InstalledList));
  const turnOn = view.container.querySelector('[aria-label="Enable locked"]');
  globalThis.__toggleReplies = [{ error: why, code: "trust" }, { error: why, code: "trust" }];
  globalThis.__answer = false;
  await click(view, turnOn);
  await view.act(() => new Promise((resolve) => setTimeout(resolve, 0)));
  assert.deepEqual(globalThis.__toggled, [["locked", true]]);
  globalThis.__answer = true;
  await click(view, turnOn);
  await view.act(() => new Promise((resolve) => setTimeout(resolve, 0)));
  assert.deepEqual(globalThis.__toggled.slice(1), [["locked", true], ["locked", "community"], ["locked", true]]);
  assert.deepEqual(globalThis.__confirmed, [why, why]);
  assert.equal(view.container.querySelector('[role="alert"]'), null);
});

test("a load error renders inline", async () => {
  globalThis.__plugins = [
    { name: "broken", version: "1.0.0", description: "", source: "git", trust: "community", enabled: false, loaded: false },
  ];
  globalThis.__toggleReplies = [{ error: "missing dependencies: other" }];
  view = await render(h(InstalledList));
  await click(view, view.container.querySelector('[aria-label="Enable broken"]'));
  assert.match(view.container.querySelector('[role="alert"]').textContent, /missing dependencies/);
});
