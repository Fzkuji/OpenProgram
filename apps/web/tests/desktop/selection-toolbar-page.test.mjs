/** The toolbar beside text selected in any program: its buttons, the answer it shows, and its settings. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement } from 'react'; export default ({ children, ...props }) => createElement('a', props, children);",
    "@/lib/net/fetch-client": "export class HttpError extends Error { constructor(message, status, code) { super(message); this.code = code; } } export const jsonFetch = (url, init) => globalThis.__fetch(url, init);",
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "@/components/ui/spinner": "export const Spinner = () => null;",
    "@/components/ui/select": `import { createElement } from "react";
      export const SimpleSelect = ({ value, options, onValueChange }) => createElement("select", { value, onChange: (event) => onValueChange(event.target.value) },
        options.map((option) => createElement("option", { key: option.value, value: option.value }, option.label)));`,
    "@/components/ui/switch": `import { createElement } from "react";
      export const Switch = ({ id, checked, disabled, onCheckedChange }) => createElement("button", { id, "aria-checked": checked, disabled, onClick: () => onCheckedChange(!checked) });`,
    "@/lib/keybindings/use-keybindings": "export const useShortcutLabel = () => null;",
    "../settings-ui": `import { createElement } from "react";
      export const SettingsSection = ({ children }) => createElement("section", null, children);
      export const SettingsRow = ({ label, description, children }) => createElement("div", null, label, description, children);`,
  },
});
installDom({ pathname: "/menu-overlay/selection" });
globalThis.ResizeObserver ??= class { observe() {} disconnect() {} };
const { createElement } = await import("react");
const { HttpError } = await import("@/lib/net/fetch-client");
const { default: SelectionPage } = await import("../../app/menu-overlay/selection/page.tsx");
const { SelectionToolbarSection } = await import("../../components/settings/sections/selection-toolbar-section.tsx");
const { translationLanguages } = await import("../../lib/desktop/selection-languages.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];

async function open(run = {}, replaced = null) {
  const calls = [];
  let show;
  window.openprogramDesktop = { selectionToolbar: {
    ready: async () => { calls.push(["ready"]); return null; },
    onRun: (cb) => { show = cb; return () => {}; },
    resize: (id) => calls.push(["resize", id]), hover: (over) => calls.push(["hover", over]),
    act: (id, action) => calls.push(["act", id, action]), copy: (text) => calls.push(["copy", text]),
    replace: async (id, text) => { calls.push(["replace", id, text]); return replaced; },
  } };
  const view = await render(createElement(SelectionPage));
  await view.act(async () => { show({ id: 3, app: "Word", selection: "bonjour", keyboard: false, translateTo: "", ...run }); await settle(); });
  const button = (name) => [...view.container.querySelectorAll("button")].find((node) => (node.getAttribute("aria-label") ?? node.textContent) === name);
  return {
    calls, view, button, says: () => view.container.textContent,
    acts: () => calls.filter(([what]) => what === "act").map(([, , action]) => action),
    press: (name) => view.act(async () => { props(button(name)).onClick(); await settle(); }),
    end: () => view.act(async () => { show(null); await settle(); }),
    async close() { await view.unmount(); delete window.openprogramDesktop; },
  };
}

test("the buttons lead on, and nothing is asked before one is pressed", async () => {
  globalThis.__fetch = async () => { throw new Error("asked"); };
  const box = await open();
  assert.deepEqual(box.calls.slice(0, 2), [["ready"], ["resize", 3]], "the size shows the window");
  await box.press("Rewrite");
  await box.press("Ask");
  assert.equal(box.button("Do not show in Word"), undefined);
  await box.press("More");
  await box.press("Do not show in Word");
  await box.press("Turn the toolbar off");
  await box.press("Settings");
  await box.press("Close");
  assert.deepEqual(box.acts(), ["rewrite", "ask", "exclude", "disable", "settings", "close"]);
  await box.close();
});

test("a translation is shown, copied and written over the selection", async () => {
  const asked = [];
  globalThis.__fetch = async (url, init) => { asked.push([url, JSON.parse(init.body)]); return { text: "hello" }; };
  const box = await open({ translateTo: "French" });
  await box.press("Translate");
  assert.deepEqual(asked, [["/api/selection/answer", { text: "bonjour", kind: "translate", language: "French", other: "English" }]]);
  assert.deepEqual(box.acts(), ["answer", "answered"]);
  assert.match(box.says(), /Translation.*bonjour.*hello/);
  await box.press("Copy");
  await box.press("Replace the selection");
  assert.deepEqual(box.calls.slice(-2), [["copy", "hello"], ["replace", 3, "hello"]]);
  await box.press("Try again");
  assert.equal(asked.length, 2);
  await box.close();

  const paragraph = await open({ selection: "  bonjour\n" });
  await paragraph.press("Translate");
  await paragraph.press("Replace the selection");
  assert.deepEqual(paragraph.calls.at(-1), ["replace", 3, "  hello\n"], "the paragraph keeps its indent and its end");
  await paragraph.close();

  const other = await open({}, "not-pasted");
  await other.press("Translate");
  await other.press("Replace the selection");
  assert.match(other.says(), /did not take the text.*Copied/);
  await other.press("Ask");
  assert.equal(other.acts().at(-1), "ask");
  await other.close();
});

test("an explanation is in the interface's language and does not replace the text", async () => {
  let body;
  globalThis.__fetch = async (_url, init) => { body = JSON.parse(init.body); return { text: "a greeting" }; };
  const box = await open({ translateTo: "French" });
  await box.press("Explain");
  assert.deepEqual(body, { text: "bonjour", kind: "explain", language: "English" });
  assert.equal(box.button("Replace the selection"), undefined);
  await box.close();
});

test("a failure says why and can be tried again; closing ends the request", async () => {
  globalThis.__fetch = async () => { throw new HttpError("No model has been used yet.", 422, "no_model"); };
  const box = await open();
  await box.press("Explain");
  assert.match(box.says(), /No model has been used yet/);
  let signal;
  globalThis.__fetch = (_url, init) => { signal = init.signal; return new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(new Error("aborted")))); };
  await box.press("Try again");
  assert.match(box.says(), /Explaining/);
  await box.end();
  assert.equal(signal.aborted, true);
  assert.deepEqual(box.acts(), ["answer", "answered", "answer"]);
  await box.close();

  globalThis.__fetch = async () => { throw new Error("asked"); };
  const long = await open({ selection: "x".repeat(20_001) });
  await long.press("Translate");
  assert.match(long.says(), /longer than 20,000/);
  await long.close();
});

test("a translation has a second language for text that already is in the first", () => {
  assert.deepEqual(translationLanguages("", "zh", ["zh-CN"]), { language: "Simplified Chinese", other: "English" });
  assert.deepEqual(translationLanguages("", "en", ["en-US", "de-AT"]), { language: "English", other: "German" });
  assert.deepEqual(translationLanguages("", "en", ["en-US"]), { language: "English", other: "Simplified Chinese" });
  assert.deepEqual(translationLanguages("Japanese", "en", []), { language: "Japanese", other: "English" });
  assert.equal(translationLanguages("English", "zh", ["zh-TW"]).other, "Traditional Chinese");
});

async function settingsPage(support, failing = false) {
  let kept = { enabled: false, excluded: ["KeePass"], translateTo: "" }, changed;
  const patches = [];
  globalThis.__fetch = async () => support;
  window.openprogramDesktop = { selectionToolbar: {
    settings: async (patch) => { if (patch) { if (failing) throw new Error("disk full"); patches.push(patch); kept = { ...kept, ...patch }; } return kept; },
    onChanged: (cb) => { changed = cb; return () => {}; },
  } };
  const view = await render(createElement(SelectionToolbarSection));
  await view.act(settle);
  return { view, patches, elsewhere: (next) => view.act(async () => { changed({ ...kept, ...next }); }),
    toggle: () => view.container.querySelector("#selection-toolbar-enabled"),
    on: () => view.act(async () => { props(view.container.querySelector("#selection-toolbar-enabled")).onClick(); await settle(); }) };
}

test("the settings switch it on, choose the language and keep the list of programs", async () => {
  const page = await settingsPage({ available: true, reason: "" });
  await page.on();
  assert.equal(props(page.toggle())["aria-checked"], true);
  await page.elsewhere({ enabled: false });
  assert.equal(props(page.toggle())["aria-checked"], false, "switched off from the tray");
  await page.view.act(async () => { props(page.view.container.querySelector("select")).onChange({ target: { value: "German" } }); await settle(); });
  await page.view.act(async () => { props(page.view.container.querySelector("input")).onChange({ target: { value: " Vim " } }); });
  await page.view.act(async () => { props(page.view.container.querySelector("form")).onSubmit({ preventDefault() {} }); await settle(); });
  const remove = [...page.view.container.querySelectorAll("button")].find((node) => node.getAttribute("aria-label") === "Remove KeePass");
  await page.view.act(async () => { props(remove).onClick(); await settle(); });
  assert.deepEqual(page.patches, [{ enabled: true }, { translateTo: "German" }, { excluded: ["KeePass", "Vim"] }, { excluded: ["Vim"] }]);
  await page.view.unmount();
});

test("the settings say where it cannot work and when a change is not kept", async () => {
  const wayland = await settingsPage({ available: false, reason: "wayland" });
  assert.equal(props(wayland.toggle()).disabled, true);
  assert.match(wayland.view.container.textContent, /under Wayland/);
  await wayland.view.unmount();
  const mac = await settingsPage({ available: false, reason: "no-access" });
  assert.ok(mac.view.container.querySelector('a[href="/settings/permissions"]'));
  await mac.view.unmount();
  const failing = await settingsPage({ available: true, reason: "" }, true);
  await failing.on();
  assert.match(failing.view.container.textContent, /could not be saved: disk full/);
  assert.equal(props(failing.toggle())["aria-checked"], false);
  await failing.view.unmount();
  window.openprogramDesktop = {};
  const older = await render(createElement(SelectionToolbarSection));
  assert.equal(older.container.textContent, "");
  await older.unmount();
});
