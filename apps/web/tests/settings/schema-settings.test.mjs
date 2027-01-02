// One row per setting of the server's schema. A secret is masked, shows only
// that one is stored, and is replaced or removed without its value coming back.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: { "/components/settings/providers/auto-models.tsx": "export const AutoModels = () => null;" },
});
installDom();

const { createElement: h } = await import("react");
const { SchemaSettings } = await import("../../components/settings/sections/schema-settings.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const KEY = "computer_use.chrome_extension_token";
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const button = (view, label) => view.container.querySelector(`button[aria-label="${label}"]`);

function serve(set) {
  const saved = [];
  globalThis.fetch = async (_url, init) => {
    if (init?.method === "POST") {
      const sent = JSON.parse(init.body);
      saved.push(sent);
      return new Response(JSON.stringify({ applied: "live", set: Boolean(sent.value) }), { status: 200 });
    }
    return new Response(JSON.stringify({ settings: [
      { key: KEY, group: "Computer use", label: "Extension token", widget: "text", apply: "live", set },
      { key: "computer_use.whole_screen", group: "Computer use", label: "Whole screen", widget: "status", value: true },
    ] }), { status: 200 });
  };
  return saved;
}

/** The handler React put on the closest element that has one; linkedom does not bubble focus events. */
function leave(input, relatedTarget = null) {
  for (let node = input; node; node = node.parentElement) {
    const props = node[Object.keys(node).find((key) => key.startsWith("__reactProps$"))];
    if (props?.onBlur) return props.onBlur({ currentTarget: node, relatedTarget });
  }
  throw new Error("nothing listens to blur");
}

async function typeInto(view, value) {
  const input = view.container.querySelector("input");
  const props = input[Object.keys(input).find((key) => key.startsWith("__reactProps$"))];
  await view.act(() => props.onChange({ target: { value } }));
  return input;
}

afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });

test("one key of a group shows that setting only", async () => {
  serve(false);
  const view = await render(h(SchemaSettings, { group: "Computer use", only: "computer_use.whole_screen" }));
  await view.act(settle);
  assert.match(view.container.textContent, /Whole screen/);
  assert.doesNotMatch(view.container.textContent, /Extension token/);
  await view.unmount();
});

test("a secret is masked, saved when the field is left and then shown as stored", async () => {
  const saved = serve(false);
  const view = await render(h(SchemaSettings, { group: "Computer use", only: KEY }));
  await view.act(settle);
  const input = await typeInto(view, " tok-123 ");
  assert.equal(input.getAttribute("type"), "password");
  assert.equal(input.getAttribute("placeholder"), "Not set");
  assert.equal(button(view, "Remove Extension token"), null);

  await view.act(() => leave(input, view.container.querySelector("button"))); // the button that shows the text
  assert.deepEqual(saved, []);

  await view.act(async () => { leave(input); await settle(); });
  assert.deepEqual(saved, [{ key: KEY, value: "tok-123" }]);
  assert.equal(view.container.querySelector("input").getAttribute("placeholder"), "Stored; type to replace");
  assert.doesNotMatch(view.container.innerHTML, /tok-123/);
  await view.unmount();
});

test("a stored secret stays when nothing is typed and goes with Remove", async () => {
  const saved = serve(true);
  const view = await render(h(SchemaSettings, { group: "Computer use", only: KEY }));
  await view.act(settle);
  await view.act(async () => { leave(view.container.querySelector("input")); await settle(); });
  assert.deepEqual(saved, []);
  await view.act(async () => { button(view, "Remove Extension token").click(); await settle(); });
  assert.deepEqual(saved, [{ key: KEY, value: "" }]);
  assert.equal(view.container.querySelector("input").getAttribute("placeholder"), "Not set");
  await view.unmount();
});
