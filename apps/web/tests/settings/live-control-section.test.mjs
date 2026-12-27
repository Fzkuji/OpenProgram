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
    "/lib/net/api.ts": `export const api = { listPickerModels: async () => ({ models: [
      { provider: "a", id: "screen", name: "Screen", capabilities: ["vision"], enabled: true },
      { provider: "b", id: "text", name: "Text", capabilities: [], enabled: true },
      { provider: "c", id: "off", name: "Off", capabilities: ["vision"], enabled: false },
    ] }) };`,
    "/components/ui/select.tsx": "import { createElement as h } from 'react'; export const SimpleSelect = ({ value, onValueChange, options, ...rest }) => h('select', { value, onChange: () => {}, ref: (node) => { if (node) node.pick = onValueChange; }, ...rest }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
  },
});
installDom();
const { createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { LiveControlSection } = await import("../../components/settings/sections/live-control-section.tsx");

function section() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(h(QueryClientProvider, { client }, h(LiveControlSection)));
}
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
let mode = "background";
let vision = "old/kept";
const saved = [];
let refuse = false;
globalThis.fetch = async (_url, init = {}) => {
  if (init.method === "POST") {
    const body = JSON.parse(init.body);
    saved.push(body);
    if (refuse) return new Response(JSON.stringify({ error: "read only" }), { status: 400 });
    if (body.key === "live_control.vision_model") vision = body.value;
    else mode = body.value;
    return new Response(JSON.stringify({ value: body.value }));
  }
  return new Response(JSON.stringify({ settings: [
    { key: "live_control.mode", value: mode, choices: ["background", "dry-run"], choice_labels: { "dry-run": { en: "Only show where to click", zh: "" } } },
    { key: "live_control.vision_model", value: vision },
  ] }));
};

test("nothing is shown where Live Control cannot run", async () => {
  globalThis.__available = false;
  const view = await section();
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("the mode is chosen here, the shortcut and the permissions are one click away", async () => {
  globalThis.__available = true;
  window.openprogramDesktop = { liveControl: {} };
  const view = await section();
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

test("target location keeps the saved model and offers only enabled image models", async () => {
  globalThis.__available = true;
  refuse = false;
  const previousMode = mode;
  const view = await section();
  try {
    await view.act(settle);
    await view.act(settle);
    const select = view.container.querySelector('select[aria-label="Target location"]');
    assert.ok(select);
    assert.equal(select.value, "old/kept");
    assert.deepEqual([...select.options].map((o) => o.value), ["auto", "local", "a/screen", "old/kept"]);
    await view.act(async () => { await select.pick("a/screen"); await settle(); });
    assert.deepEqual(saved.at(-1), { key: "live_control.vision_model", value: "a/screen" });
    assert.equal(select.value, "a/screen");
    assert.equal(mode, previousMode);
  } finally {
    await view.unmount();
  }
});
