// Settings → Hooks: each hook of the setting is listed by its event, switched, edited, added and deleted,
// and a change is made to the list as it is when it is saved.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/switch.tsx": "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, ...rest }) => h('button', { type: 'button', role: 'switch', 'aria-checked': String(checked), onClick: () => onCheckedChange?.(!checked), ...rest });",
    "/components/ui/dialog.tsx": "import { createElement as h } from 'react'; const box = ({ children }) => h('div', null, children); export const Dialog = ({ children }) => h('div', { role: 'dialog' }, children); export { box as DialogContent, box as DialogHeader, box as DialogFooter, box as DialogTitle, box as DialogDescription };",
    "/components/ui/select.tsx": "import { createElement as h } from 'react'; export const SimpleSelect = ({ label, value, onValueChange, options }) => h('div', { role: 'listbox', 'aria-label': label, 'data-value': value }, options.map((o) => h('button', { key: o.value, type: 'button', role: 'option', onClick: () => onValueChange(o.value) }, o.label)));",
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (request) => { globalThis.asked = request; return true; };",
  },
});
installDom();

const { createElement: h } = await import("react");
const { changedHooks } = await import("../../lib/settings/hooks.ts");
const { HooksSettings } = await import("../../components/settings/sections/hooks-settings.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });

test("a change finds its hook in the list as it is now, and leaves the others", () => {
  const a = { command: "a" }, b = { command: "b", matcher: "Bash" };
  const now = { "tool.before": [{ command: "new" }, a, b] };
  assert.deepEqual(changedHooks(now, { event: "tool.before", entry: b }, { event: "tool.before", entry: { ...b, enabled: false } }),
    { "tool.before": [{ command: "new" }, a, { ...b, enabled: false }] });
  assert.deepEqual(changedHooks({ "turn.stop": [a] }, { event: "turn.stop", entry: a }, { event: "tool.before", entry: a }), { "tool.before": [a] });
  assert.deepEqual(changedHooks({ "turn.stop": [a] }, { event: "turn.stop", entry: a }, null), {});
  assert.equal(changedHooks(now, { event: "tool.before", entry: { command: "gone" } }, null), null);
  assert.deepEqual(changedHooks({}, null, { event: "turn.stop", entry: a }), { "turn.stop": [a] });
});

function server(hooks) {
  const state = { hooks, refuse: "" };
  globalThis.fetch = async (_url, init) => {
    if (init?.method === "POST") {
      const { key, value } = JSON.parse(init.body);
      assert.equal(key, "hooks");
      if (!state.refuse) state.hooks = value;
      return new Response(JSON.stringify(state.refuse ? { error: state.refuse } : { applied: "live", value }), { status: 200 });
    }
    return new Response(JSON.stringify({ settings: [{ key: "hooks", group: "Hooks", value: state.hooks }] }), { status: 200 });
  };
  return state;
}

const button = (view, name) => [...view.container.querySelectorAll("button")]
  .find((b) => b.getAttribute("aria-label") === name || b.textContent === name);
const press = (view, name) => view.act(async () => { button(view, name).click(); await settle(); await settle(); await settle(); });
const type = (view, selector, value) => view.act(async () => {
  const field = view.container.querySelector(selector);
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), "value").set.call(field, value);
  field.dispatchEvent(new window.Event("input", { bubbles: true }));
  await settle();
});

test("a hook is switched off, deleted after a question, and told apart from a list that changed", async () => {
  const state = server({ "tool.before": [{ command: "guard", matcher: "Bash", if: "Bash(git *)" }], "turn.stop": [{ command: "tests" }] });
  const view = await render(h(HooksSettings));
  await view.act(settle);
  assert.match(view.container.textContent, /Before a tool runs.*PreToolUse.*guard.*Bash · Bash\(git \*\).*When a reply ends/);
  await press(view, "Run guard");
  assert.equal(state.hooks["tool.before"][0].enabled, false);
  await press(view, "Run guard");
  assert.equal("enabled" in state.hooks["tool.before"][0], false);
  state.hooks = { ...state.hooks, "turn.stop": [{ command: "added elsewhere" }, { command: "tests" }] };
  await press(view, "Delete tests");
  assert.equal(globalThis.asked.destructive, true);
  assert.deepEqual(state.hooks["turn.stop"], [{ command: "added elsewhere" }]);
  await view.unmount();
});

test("a new hook is saved with what its kind and event use, and a refusal stays in the dialog", async () => {
  const state = server({});
  const view = await render(h(HooksSettings));
  await view.act(settle);
  assert.match(view.container.textContent, /No hook is set/);
  await press(view, "Add hook");
  assert.equal(button(view, "Save").disabled, true);
  await type(view, "#hook-text", " npm run lint ");
  await type(view, "#hook-matcher", "Edit|Write");
  await type(view, "#hook-seconds", "x");
  assert.equal(button(view, "Save").disabled, true);
  await type(view, "#hook-seconds", "30");
  await press(view, "After a tool ran (PostToolUse)");
  state.refuse = "matcher is wrong";
  await view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await settle(); await settle(); await settle();
  });
  assert.match(view.container.querySelector('[role="dialog"]').textContent, /matcher is wrong/);
  state.refuse = "";
  await view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await settle(); await settle(); await settle();
  });
  assert.equal(view.container.querySelector('[role="dialog"]'), null);
  assert.deepEqual(state.hooks, { "tool.finished": [{ command: "npm run lint", matcher: "Edit|Write", timeout: 30 }] });
  await view.unmount();
});

test("refusing when a hook gives no answer is offered for a rule too, and not where a refusal has the agent go on", async () => {
  const state = server({
    "tool.before": [{ type: "prompt", prompt: "no deletions" }], "turn.stop": [{ command: "tests", fail_closed: true }],
  });
  const view = await render(h(HooksSettings));
  await view.act(settle);
  const refuses = () => [...view.container.querySelectorAll("label")].find((l) => /Refuse when it cannot run/.test(l.textContent));
  const save = () => view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await settle(); await settle(); await settle();
  });
  await press(view, "Edit no deletions");
  await view.act(async () => { refuses().querySelector("button").click(); await settle(); });
  await save();
  assert.deepEqual(state.hooks["tool.before"], [{ type: "prompt", prompt: "no deletions", fail_closed: true }]);
  await press(view, "Edit tests");
  assert.equal(refuses(), undefined);
  await save();
  assert.deepEqual(state.hooks["turn.stop"], [{ command: "tests" }]);
  await view.unmount();
});

test("a rule is not saved for an event that reads no answer, and refusing goes with such an event", async () => {
  const state = server({
    "tool.before": [{ type: "prompt", prompt: "no deletions" }, { command: "guard", fail_closed: true }],
  });
  const view = await render(h(HooksSettings));
  await view.act(settle);
  const dialog = () => view.container.querySelector('[role="dialog"]');
  const save = () => view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await settle(); await settle(); await settle();
  });
  await press(view, "Edit no deletions");
  await press(view, "When a reply fails (StopFailure)");
  assert.match(dialog().querySelector('[role="alert"]').textContent, /a rule would not be checked/);
  assert.equal(button(view, "Save").disabled, true);
  await save();
  assert.equal(state.hooks["tool.before"][0].prompt, "no deletions", "nothing was saved");
  await press(view, "Before a message is answered (UserPromptSubmit)");
  assert.equal(dialog().querySelector('[role="alert"]'), null);
  await save();
  assert.deepEqual(state.hooks["turn.before"], [{ type: "prompt", prompt: "no deletions" }]);
  await press(view, "Edit guard");
  await press(view, "When a reply fails (StopFailure)");
  await save();
  assert.deepEqual(state.hooks["turn.failed"], [{ command: "guard" }]);
  await view.unmount();
});

test("a check by a sub-agent keeps its own fields, and a changed file is named by its matcher", async () => {
  const check = { type: "agent", prompt: "no secrets", max_turns: 3, model: "openai/small", async: true };
  const state = server({ "tool.before": [check], "session.context": [{ command: "rules", fail_closed: true }] });
  const view = await render(h(HooksSettings));
  await view.act(settle);
  const save = () => view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await settle(); await settle(); await settle();
  });
  await press(view, "Edit no secrets");
  await type(view, "#hook-seconds", "90");
  await save();
  assert.deepEqual(state.hooks["tool.before"], [{ ...check, timeout: 90 }]);
  await press(view, "Edit no secrets");
  await press(view, "A command on this computer");
  await press(view, "After a file was changed (FileChanged)");
  assert.match(view.container.querySelector('label[for="hook-matcher"]').textContent, /File names/);
  assert.equal(view.container.querySelector("#hook-if"), null);
  await type(view, "#hook-matcher", "package.json");
  await save();
  assert.deepEqual(state.hooks["file.changed"], [{ command: "no secrets", async: true, timeout: 90, matcher: "package.json" }]);
  await press(view, "Edit rules");
  assert.doesNotMatch(view.container.querySelector('[role="dialog"]').textContent, /Refuse when it cannot run/);
  await save();
  assert.deepEqual(state.hooks["session.context"], [{ command: "rules" }]);
  await view.unmount();
});
