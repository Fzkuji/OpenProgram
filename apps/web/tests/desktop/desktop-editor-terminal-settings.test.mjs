/** Settings → General in the desktop app: the code editor, the terminals' shells and their kept text. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const PASS = "({ children }) => children ?? null";
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/ui/field": `export const Field = ${PASS}; export const FieldLabel = ${PASS}; export const FieldDescription = ${PASS};
      import { createElement } from "react";
      export const FieldError = ({ children }) => createElement("p", { role: "alert" }, children);`,
    "@/components/ui/switch": `import { createElement } from "react";
      export const Switch = ({ id, checked, onCheckedChange }) =>
        createElement("button", { id, "aria-checked": checked, onClick: () => onCheckedChange(!checked) });`,
    "@/components/ui/select": `import { createElement } from "react";
      export const SimpleSelect = ({ label, value, options, onValueChange }) =>
        createElement("div", { "data-select": label, "data-value": value, "data-options": options.map((option) => option.value).join(","), onClick: onValueChange });`,
    "@/components/ui/button": `import { createElement } from "react";
      export const Button = ({ children, onClick, type }) => createElement("button", { type, onClick }, children);`,
    "@/components/ui/input": `import { createElement } from "react";
      export const Input = ({ value, onChange, placeholder }) => createElement("input", { value, onChange, placeholder });`,
    "@/components/ui/dialog": ["Dialog", "DialogContent", "DialogDescription", "DialogFooter", "DialogHeader", "DialogTitle"]
      .map((name) => `export const ${name} = ${PASS};`).join(" "),
    "../settings-ui": `import { createElement } from "react";
      export const SettingsSection = ${PASS};
      export const SettingsRow = ({ label, description, children }) => createElement("section", { "data-row": label }, description, children);`,
  },
});
installDom({ pathname: "/settings/general" });
window.location.hostname = "localhost";
const { createElement } = await import("react");
const { CodeEditorSetting } = await import("../../components/settings/sections/code-editor-setting.tsx");
const { DesktopTerminalSection } = await import("../../components/settings/sections/desktop-terminal-section.tsx");

const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
async function mount(component, bridge) {
  window.openprogramDesktop = bridge;
  const view = await render(createElement(component));
  await view.act(settle);
  return view;
}
const button = (view, text) => [...view.container.querySelectorAll("button")].find((node) => node.textContent === text);

test("without an editor the user adds one, sees what is wrong with it, and can remove it", async () => {
  let list = { editors: [], current: null, custom: null };
  const saved = [];
  const editors = {
    list: async () => list, choose: async () => list, open: async () => true, pickProgram: async () => "C:\\ed\\helix.exe",
    setCustom: async (value) => {
      saved.push(value);
      if (value && !value.command.includes("helix")) return { ok: false, error: "program_not_found", ...list };
      list = value ? { editors: [{ id: "custom", name: value.name, folders: true }], current: "custom", custom: value }
        : { editors: [], current: null, custom: null };
      return { ok: true, ...list };
    },
  };
  const view = await mount(CodeEditorSetting, { editors });
  assert.match(view.container.textContent, /No editor was found/);
  await view.act(() => props(button(view, "Add an editor…")).onClick());
  const inputs = () => [...view.container.querySelectorAll("input")];
  const submit = () => view.act(async () => { props(view.container.querySelector("form")).onSubmit({ preventDefault() {} }); await settle(); });
  await view.act(() => props(inputs()[1]).onChange({ target: { value: "gone.exe" } }));
  await submit();
  assert.match(view.container.querySelector("[role=alert]").textContent, /was not found/);
  await view.act(async () => { props(button(view, "Choose program…")).onClick(); await settle(); });
  assert.deepEqual(inputs().map((node) => props(node).value), ["helix", '"C:\\ed\\helix.exe" {file}']);
  await submit();
  assert.equal(view.container.querySelector("form"), null, "saved: the dialog is closed");
  assert.equal(view.container.querySelector("[data-select]").getAttribute("data-value"), "custom");
  await view.act(() => props(button(view, "Edit helix…")).onClick());
  await view.act(async () => { props(button(view, "Remove")).onClick(); await settle(); });
  assert.equal(saved.at(-1), null);
  assert.match(view.container.textContent, /No editor was found/);
  await view.unmount();
});

test("an own editor whose program is gone is named, and the example fits the system", async () => {
  const list = { editors: [{ id: "vscode", name: "VS Code", folders: true }], current: "vscode", custom: { name: "helix", command: "helix.exe" } };
  const view = await mount(CodeEditorSetting, { platform: "darwin", editors: { list: async () => list, setCustom: async () => null } });
  assert.match(view.container.textContent, /program of helix was not found.*another editor/);
  await view.act(() => props(button(view, "Edit helix…")).onClick());
  assert.match(props(view.container.querySelectorAll("input")[1]).placeholder, /\.app/);
  await view.unmount();
});

test("an older App without the command offers only what it found", async () => {
  const view = await mount(CodeEditorSetting, {});
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("the terminals' settings are read, saved, and taken back when they were not saved", async () => {
  const calls = [];
  let ok = true;
  const terminal = {
    shells: async () => ({ ok: true, shells: [{ id: "powershell", label: "Windows PowerShell" }, { id: "cmd", label: "Command Prompt" }],
      default_shell: "powershell", claude_shell: null }),
    setDefaultShell: async (id) => { calls.push(["default", id]); return { ok }; },
    setClaudeShell: async (id) => { calls.push(["claude", id]); return { ok }; },
    keepText: async (keep) => { if (typeof keep === "boolean") calls.push(["keep", keep]); return { ok, keep: keep ?? true }; },
  };
  const view = await mount(DesktopTerminalSection, { terminal });
  const select = (label) => view.container.querySelector(`[data-select="${label}"]`);
  const keep = () => view.container.querySelector("#desktop-terminal-keep-text");
  const pick = (label, id) => view.act(async () => { props(select(label)).onClick(id); await settle(); });
  assert.equal(select("Shell for Claude Code").getAttribute("data-options"), "automatic,powershell,cmd");
  assert.equal(select("Shell for Claude Code").getAttribute("data-value"), "automatic");
  await pick("Default shell", "cmd");
  await pick("Shell for Claude Code", "powershell");
  await pick("Shell for Claude Code", "automatic");
  await view.act(async () => { props(keep()).onClick(); await settle(); });
  assert.deepEqual(calls, [["default", "cmd"], ["claude", "powershell"], ["claude", null], ["keep", false]]);
  assert.equal(props(keep())["aria-checked"], false);
  ok = false;
  await pick("Default shell", "powershell");
  assert.equal(select("Default shell").getAttribute("data-value"), "cmd");
  assert.match(view.container.querySelector("[role=alert]").textContent, /not saved/);
  terminal.keepText = async (next) => ({ ok: false, keep: next });
  const before = props(keep())["aria-checked"];
  await view.act(async () => { props(keep()).onClick(); await settle(); });
  assert.equal(props(keep())["aria-checked"], !before, "the choice holds although a file could not be deleted");
  assert.match(view.container.querySelector("[role=alert]").textContent, /could not be deleted/);
  await view.unmount();
  const browser = await mount(DesktopTerminalSection, undefined);
  assert.equal(browser.container.textContent, "", "no terminals in a browser");
  await browser.unmount();
});
