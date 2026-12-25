// Settings → Voice → Live Control: its shortcut, what it does on the screen and
// who hears the voice, shown where it can run.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement as h } from 'react'; export default ({ href, children, ...rest }) => h('a', { href, ...rest }, children);",
    "@/lib/live-control/use-live-control-bar": "export const useLiveControlAvailable = () => globalThis.__available;",
  },
  replace: {
    "/components/ui/select.tsx": "import { createElement as h } from 'react'; export const SimpleSelect = ({ value, onValueChange, options, ...rest }) => h('select', { value, onChange: () => {}, ref: (node) => { if (node) node.pick = onValueChange; }, ...rest }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
  },
});
installDom();
const { createElement: h } = await import("react");
const { LiveControlSection } = await import("../../components/settings/sections/live-control-section.tsx");

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
let mode = "background";
const saved = [];
let refuse = false;
globalThis.fetch = async (_url, init = {}) => {
  if (init.method === "POST") {
    const body = JSON.parse(init.body);
    saved.push(body);
    if (refuse) return new Response(JSON.stringify({ error: "read only" }), { status: 400 });
    mode = body.value;
    return new Response(JSON.stringify({ value: mode }));
  }
  return new Response(JSON.stringify({ settings: [
    { key: "live_control.mode", value: mode, choices: ["background", "dry-run"], choice_labels: { "dry-run": { en: "Only show where to click", zh: "" } } },
  ] }));
};

test("nothing is shown where Live Control cannot run", async () => {
  globalThis.__available = false;
  const view = await render(h(LiveControlSection));
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("the mode is chosen here, the shortcut and the permissions are one click away", async () => {
  globalThis.__available = true;
  window.openprogramDesktop = { liveControl: {} };
  const view = await render(h(LiveControlSection));
  await view.act(settle);
  await view.act(settle);
  const links = [...view.container.querySelectorAll("a")].map((node) => [node.textContent, node.getAttribute("href")]);
  assert.deepEqual(links, [["Set shortcut", "/settings/keyboard"], ["Permissions", "/settings/permissions"]]);
  const select = view.container.querySelector("select");
  assert.match(select.textContent, /Only show where to click/);
  await view.act(async () => { await select.pick("dry-run"); await settle(); });
  assert.deepEqual(saved, [{ key: "live_control.mode", value: "dry-run" }]);
  refuse = true;
  await view.act(async () => { await select.pick("background"); await settle(); });
  assert.match(view.container.textContent, /Save failed: read only/);
  await view.unmount();
});
