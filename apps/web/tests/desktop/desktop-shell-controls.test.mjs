/** The window's pin in the tab strip and the start at sign-in in the settings. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/ui/tooltip": "export const HoverTip = ({ children }) => children;",
    "@/components/ui/field": "export const FieldError = ({ children }) => children;",
    "@/components/ui/switch": `import { createElement } from "react";
      export const Switch = ({ id, checked, onCheckedChange }) =>
        createElement("button", { id, "aria-checked": checked, onClick: () => onCheckedChange(!checked) });`,
    "../settings-ui": "export const SettingsSection = ({ children }) => children; export const SettingsRow = ({ children }) => children;",
  },
});
installDom({ pathname: "/chat" });
const { createElement } = await import("react");
const { WindowPin } = await import("../../components/center-tabs/strip/window-pin.tsx");
const { DesktopStartupSection } = await import("../../components/settings/sections/desktop-startup-section.tsx");

const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

async function mount(component, bridge) {
  window.openprogramDesktop = bridge;
  const view = await render(createElement(component));
  await view.act(settle);
  return view;
}

test("the pin shows and changes whether the window stays on top", async () => {
  let pinned = true;
  const view = await mount(WindowPin, { pinWindow: async (next) => (typeof next === "boolean" ? pinned = next : pinned) });
  const button = () => view.container.querySelector("[data-window-pin]");
  assert.equal(props(button())["aria-pressed"], true, "a loaded page shows the window's own state");
  await view.act(async () => { props(button()).onClick(); await settle(); });
  assert.equal(pinned, false);
  assert.equal(props(button())["aria-pressed"], false);
  await view.unmount();
  const elsewhere = await mount(WindowPin, {});
  assert.equal(elsewhere.container.querySelector("[data-window-pin]"), null);
  await elsewhere.unmount();
  // Wayland: no pin of its own, and a small window says where the desktop has one.
  const wayland = await mount(WindowPin, { windowId: "main", pinWindow: async () => null });
  assert.equal(wayland.container.querySelector("[data-window-pin]"), null);
  await wayland.unmount();
  let asked = 0;
  const small = await mount(WindowPin, { windowId: "window-small-1", pinWindow: async (next) => { if (next !== undefined) asked += 1; return null; } });
  assert.equal(props(small.container.querySelector("[data-window-pin]"))["aria-disabled"], true);
  await small.act(async () => { props(small.container.querySelector("[data-window-pin]")).onClick(); await settle(); });
  assert.equal(asked, 0);
  await small.unmount();
});

test("the sign-in switch follows Windows and is absent where it cannot work", async () => {
  let enabled = false;
  const view = await mount(DesktopStartupSection, { startAtLogin: async (next) => (typeof next === "boolean" ? enabled = next : enabled) });
  const control = () => view.container.querySelector("#desktop-start-at-login");
  assert.equal(props(control())["aria-checked"], false);
  await view.act(async () => { props(control()).onClick(); await settle(); });
  assert.equal(enabled, true);
  assert.equal(props(control())["aria-checked"], true);
  await view.unmount();
  let inMenu = true;
  const installed = await mount(DesktopStartupSection, { startAtLogin: async () => false,
    explorerMenu: async (next) => { if (next === true) throw new Error("policy"); return typeof next === "boolean" ? inMenu = next : inMenu; } });
  const entry = () => installed.container.querySelector("#desktop-explorer-menu");
  assert.equal(props(entry())["aria-checked"], true);
  await installed.act(async () => { props(entry()).onClick(); await settle(); });
  assert.equal(inMenu, false);
  await installed.act(async () => { props(entry()).onClick(); await settle(); });
  assert.equal(props(entry())["aria-checked"], false, "a refused change is not shown as made");
  assert.match(installed.container.textContent, /did not let/);
  await installed.unmount();
  const checkout = await mount(DesktopStartupSection, { startAtLogin: async () => null });
  assert.equal(checkout.container.querySelector("#desktop-start-at-login"), null);
  await checkout.unmount();
});
