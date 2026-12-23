import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";
import { UI_STUBS, settle } from "../_support/provider-fixtures.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n }, replace: {
  "/components/ui/switch.tsx": UI_STUBS["/components/ui/switch.tsx"],
  "/components/ui/tooltip.tsx": UI_STUBS["/components/ui/tooltip.tsx"],
  "/components/ui/dropdown-menu.tsx": UI_STUBS["/components/ui/dropdown-menu.tsx"],
  "/components/ui/menu/menu-parts.tsx": UI_STUBS["/components/ui/menu/menu-parts.tsx"],
  "/components/settings/providers/icons/provider-icon.tsx": UI_STUBS["/components/settings/providers/icons/provider-icon.tsx"],
  "/components/ui/select.tsx": "import { createElement as h } from 'react'; export const SELECT_TRIGGER = ''; export const SimpleSelect = ({ value, onValueChange, options, ...p }) => h('select', { 'aria-label': p['aria-label'], disabled: p.disabled, value, onChange: e => onValueChange(e.target.value) }, options.flatMap(o => o.options || [o]).map(o => h('option', { key: o.value, value: o.value }, o.label)));",
  "/lib/net/fetch-client.ts": "export class HttpError extends Error {} export const jsonFetch = (...args) => globalThis.request(...args);",
  "/lib/net/api.ts": "export const api = { listPickerModels: async () => ({ models: [{ provider: 'test', id: 'model', name: 'Test model' }] }) };",
} });
installDom();
const { createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { HarnessModels } = await import("../../components/settings/third-party-harnesses/harness-models.tsx");
const base = { icon: "", harness: true, fields: [{ key: "effort", label: "Effort", quiet: true, kept: true, follows: "", options: [{ value: "high", label: "High", note: "Uses more effort" }] }], cliGone: false, restart: false, model: "test/model", terminal: false, tiers: {}, config: { path: "", applied: false, drift: [], error: null } };

test("client rows keep primary controls visible and expand only one row", async () => {
  const rows = [{ ...base, id: "codex", label: "Codex App", harness: false, follow_cli_enabled: false, follow_cli_source: "codex_cli" }, { ...base, id: "codex_cli", label: "Codex CLI", harness: false, fields: [] }, { ...base, id: "antigravity", label: "Antigravity", harness: false, fields: [], follow_cli_enabled: true, follow_cli_source: "agy" }, { ...base, id: "claude_code", label: "Claude Code", harness: false }, { ...base, id: "claude_desktop", label: "Claude Desktop", harness: false, fields: [], follow_cli_enabled: false, follow_cli_source: "claude_code" }, { ...base, id: "import", label: "Import app", harness: false, link: true, fields: [] },
    { ...base, id: "science", label: "Science", harness: false, model: "", fields: [{ key: "provider", label: "Provider", quiet: false, follows: "", options: [{ value: "openprogram", label: "OpenProgram", note: "A running session is cut off" }] }] },
    { ...base, id: "agy", label: "Antigravity CLI", harness: false, model: "", fields: [], through: "On OpenProgram through Antigravity App" },
    { ...base, id: "avibe", label: "Avibe", harness: false, switch: true, model: "", fields: [{ key: "provider", label: "Provider", quiet: false, follows: "", options: [{ value: "openprogram", label: "OpenProgram", note: "Adds a model source" }] }] }];
  const calls = [];
  globalThis.request = async (url, init) => {
    if (!init) return { harnesses: rows };
    const body = JSON.parse(init.body); calls.push([url, body]);
    const index = rows.findIndex(r => r.id === body.harness);
    rows[index] = { ...rows[index], ...body };
    return rows[index];
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  assert.equal(view.container.querySelectorAll(".modelAgent").length, 9);
  const names = [...view.container.querySelectorAll(".modelIdentity .agentName")].map(node => node.textContent);
  assert.deepEqual(names.slice(names.indexOf("Antigravity"), names.indexOf("Antigravity") + 2), ["Antigravity", "Antigravity CLI"]);
  assert.equal(view.container.querySelectorAll(".modelDetails").length, 0);
  const connectionDetails = [...view.container.querySelectorAll(".providerNote")];
  assert.equal(connectionDetails.length, 2);
  assert.ok(connectionDetails.every((detail) => detail.parentElement.classList.contains("modelPrimary")));
  for (const detail of connectionDetails) {
    const toggle = detail.querySelector("button");
    assert.ok(toggle);
    assert.equal(toggle.getAttribute("aria-expanded"), "false");
    await view.act(async () => { toggle.click(); await settle(view); });
    assert.equal(toggle.getAttribute("aria-expanded"), "true");
  }
  assert.match(connectionDetails[0].textContent, /A running session is cut off/);
  assert.match(connectionDetails[1].textContent, /Adds a model source/);
  const buttons = [...view.container.querySelectorAll("button")];
  // Advanced, like following a CLI, sits in the row's options menu.
  const advanced = [...view.container.querySelectorAll('[role="menuitem"]')].filter(b => b.textContent.includes("Advanced"));
  assert.equal(advanced.length, 2);
  assert.ok(buttons.some(b => b.textContent.includes("Add in Import app")));
  await view.act(async () => { advanced[0].click(); await settle(view); });
  assert.match(advanced[0].textContent, /Hide Advanced/);
  assert.equal(view.container.querySelectorAll(".modelDetails").length, 1);
  assert.match(view.container.querySelector('.modelDetails [role="menuitem"]:last-child').textContent, /HighUses more effort/);
  const model = view.container.querySelector('[aria-label="Codex App models"]');
  const cliModel = view.container.querySelector('[aria-label="Codex CLI models"]');
  assert.ok(cliModel);
  assert.equal(cliModel.querySelector('option[value=""]').textContent, "Client Default");
  assert.equal(view.container.querySelector('[aria-label="Also in Codex"]'), null);
  assert.equal(view.container.querySelector('[aria-label="Antigravity models"]').disabled, true);
  assert.equal(view.container.querySelector('[aria-label="Antigravity CLI models"] option[value=""]').textContent, "Use Antigravity App gateway");
  assert.equal(cliModel.disabled, false);
  assert.ok(view.container.querySelector('[aria-label="Antigravity follows Antigravity CLI"]'));
  await view.act(async () => { model.querySelector('option[value=""]').selected = true; model.dispatchEvent(new Event("change", { bubbles: true })); await settle(view); });
  assert.deepEqual(calls.at(-1), ["/api/harnesses/models", { harness: "codex", model: "" }]);
  await view.act(async () => { model.querySelector('option[value="test/model"]').selected = true; model.dispatchEvent(new Event("change", { bubbles: true })); await settle(view); });
  await view.act(async () => { advanced[1].click(); await settle(view); });
  assert.doesNotMatch(advanced[0].textContent, /Hide/);
  assert.equal(view.container.querySelectorAll(".modelDetails").length, 1);
  assert.ok(view.container.textContent.includes("Claude Subscription"));
  await view.act(async () => { cliModel.querySelector('option[value=""]').selected = true; cliModel.dispatchEvent(new Event("change", { bubbles: true })); await settle(view); });
  assert.deepEqual(calls.at(-1), ["/api/harnesses/models", { harness: "codex_cli", model: "" }]);
  assert.equal(view.container.querySelector('[aria-label="Claude Code also in the Terminal"]'), null);
  const claudeModel = view.container.querySelector('[aria-label="Claude Code models"]');
  assert.ok(claudeModel);
  assert.ok(view.container.querySelector('[aria-label="Claude Desktop models"]'));
  assert.ok(view.container.querySelector('[aria-label="Claude Desktop follows Claude Code"]'));
  await view.act(async () => { claudeModel.querySelector('option[value=""]').selected = true; claudeModel.dispatchEvent(new Event("change", { bubbles: true })); await settle(view); });
  assert.deepEqual(calls.at(-1), ["/api/harnesses/models", { harness: "claude_code", model: "" }]);
  const follow = view.container.querySelector('[aria-label="Codex App follows Codex CLI"]');
  await view.act(async () => { follow.click(); await settle(view); });
  assert.deepEqual(calls.at(-1), ["/api/harnesses/models", { harness: "codex", follow_cli_enabled: true }]);
  await view.unmount();
});


test("following a CLI disables only the desktop model selector", async () => {
  let row = { ...base, id: "codex", label: "Codex App", harness: false, model: "", follow_cli_enabled: true, follow_cli_source: "codex_cli" };
  const calls = [];
  globalThis.request = async (_url, init) => {
    if (!init) return { harnesses: [row] };
    const body = JSON.parse(init.body); calls.push(body);
    row = { ...row, ...body };
    return row;
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  assert.equal(view.container.querySelector('[aria-label="Codex App models"]').disabled, true);
  const advanced = [...view.container.querySelectorAll('[role="menuitem"]')].find(b => b.textContent.includes("Advanced"));
  await view.act(async () => { advanced.click(); await settle(view); });
  assert.match(view.container.querySelector(".modelDetails").textContent, /Effort/);
  const high = [...view.container.querySelectorAll('.modelDetails [role="menuitem"]')].find(item => item.textContent.includes("High"));
  await view.act(async () => { high.click(); await settle(view); });
  assert.deepEqual(calls.at(-1), { harness: "codex", tiers: { effort: "high" } });
  const follow = view.container.querySelector('[aria-label="Codex App follows Codex CLI"]');
  await view.act(async () => { follow.click(); await settle(view); });
  assert.deepEqual(calls.at(-1), { harness: "codex", follow_cli_enabled: false });
  await view.unmount();
});


test("an installed Antigravity app shows an absent CLI without controls", async () => {
  const app = { ...base, id: "antigravity", label: "Antigravity", harness: false, fields: [], installed: true, follow_cli_enabled: false, follow_cli_source: "agy" };
  globalThis.request = async () => ({ harnesses: [app] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  assert.deepEqual([...view.container.querySelectorAll(".modelIdentity .agentName")].map(n => n.textContent), ["Antigravity", "Antigravity CLI (agy)"]);
  const placeholder = [...view.container.querySelectorAll(".modelAgent")].find(node => node.textContent.includes("Antigravity CLI (agy)"));
  assert.match(placeholder.textContent, /Not installed/);
  assert.equal(placeholder.querySelectorAll("button, select, input").length, 0);
  assert.ok(view.container.querySelector('[aria-label="Antigravity models"]'));
  assert.equal(view.container.querySelector('[aria-label="Antigravity follows Antigravity CLI"]'), null);
  await view.unmount();
});


test("an enabled follow setting reports its missing CLI and can be turned off", async () => {
  const app = { ...base, id: "antigravity", label: "Antigravity", harness: false, fields: [], follow_cli_enabled: true, follow_cli_source: "agy", follow_cli_error: "agy is not installed" };
  const calls = [];
  globalThis.request = async (_url, init) => {
    if (!init) return { harnesses: [app] };
    const body = JSON.parse(init.body); calls.push(body); return { ...app, ...body };
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  assert.match(view.container.textContent, /Antigravity CLI not found/);
  assert.doesNotMatch(view.container.textContent, /agy is not installed/);
  const follow = view.container.querySelector('[aria-label="Antigravity follows Antigravity CLI"]');
  assert.ok(follow);
  await view.act(async () => { follow.click(); await settle(view); });
  assert.deepEqual(calls.at(-1), { harness: "antigravity", follow_cli_enabled: false });
  await view.unmount();
});


test("an uninstalled Antigravity app does not imply CLI absence", async () => {
  const app = { ...base, id: "antigravity", label: "Antigravity", harness: false, fields: [], installed: false };
  globalThis.request = async () => ({ harnesses: [app] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  assert.equal(view.container.textContent.includes("Antigravity CLI (agy)"), false);
  await view.unmount();
});


test("a leftover agy directory is not presented as an installed CLI", async () => {
  const app = { ...base, id: "antigravity", label: "Antigravity", harness: false, fields: [], installed: true };
  const agy = { ...base, id: "agy", label: "Antigravity CLI", harness: false, fields: [], installed: true, cliGone: true, model: "" };
  globalThis.request = async () => ({ harnesses: [agy, app] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  const placeholder = [...view.container.querySelectorAll(".modelAgent")].find(node => node.textContent.includes("Antigravity CLI (agy)"));
  assert.match(placeholder.textContent, /Not installed/);
  assert.equal(placeholder.querySelectorAll("button, select, input").length, 0);
  assert.equal(view.container.querySelector('[aria-label="Antigravity CLI models"]'), null);
  await view.unmount();
});


test("a follow synchronization failure is visible on the desktop row", async () => {
  const app = { ...base, id: "codex", label: "Codex App", harness: false, fields: [], follow_cli_enabled: true, follow_cli_source: "codex_cli", follow_cli_error: "Cannot update client configuration" };
  const cli = { ...base, id: "codex_cli", label: "Codex CLI", harness: false, fields: [] };
  globalThis.request = async () => ({ harnesses: [app, cli] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  const appRow = [...view.container.querySelectorAll(".modelAgent")].find(node => node.textContent.includes("Codex App"));
  assert.match(appRow.querySelector('[role="status"]').textContent, /Follow failed.*Cannot update client configuration/);
  await view.unmount();
});


test("how to start Codex on its settings stays on the row while it is true", async () => {
  const cli = { ...base, id: "codex_cli", label: "Codex CLI", harness: false, fields: [], notice: "Restart open sessions.", startNotice: "typing codex uses Codex's own settings" };
  let row = cli;
  globalThis.request = async () => ({ harnesses: [row] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  // shown with no change made here; advice for right after a change is not
  assert.match(view.container.textContent, /typing codex uses Codex's own settings/);
  assert.doesNotMatch(view.container.textContent, /Restart open sessions/);
  row = { ...cli, startNotice: "" };
  await view.act(async () => { await client.invalidateQueries(); await settle(view); });
  assert.doesNotMatch(view.container.textContent, /typing codex uses/);
  await view.unmount();
});


test("a permission to use the macOS keychain says what for before it is given", async () => {
  const permission = (key) => ({ key, label: "Permission", quiet: true, kept: true, follows: "", keychain: true, options: [{ value: "on", label: "On" }] });
  const zed = { ...base, id: "zed", label: "Zed", harness: false, model: "", fields: [permission("keychain")] };
  const agy = { ...base, id: "agy", label: "Antigravity CLI", harness: false, model: "", fields: [permission("switch_only"), { ...permission("effort"), keychain: undefined }] };
  globalThis.request = async () => ({ harnesses: [zed, agy] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  for (const [name, said] of [["Zed", /saves its own gateway key there/], ["Antigravity CLI", /reads it as you turn this on and as you pick an account/]]) {
    const row = [...view.container.querySelectorAll(".modelAgent")].find(node => node.querySelector(".agentName")?.textContent === name);
    await view.act(async () => { [...row.querySelectorAll('[role="menuitem"]')].find(b => b.textContent.includes("Advanced")).click(); await settle(view); });
    const text = row.querySelector(".modelDetails").textContent;
    assert.match(text, said);
    assert.equal(text.match(/macOS keychain/g).length, 1);
  }
  await view.unmount();
});


test("a row says before the pick that connecting replaces the app's sign-in, and gives it back", async () => {
  const connected = { path: "", applied: true, drift: [], error: null };
  let row = { ...base, id: "claude_desktop", label: "Claude Desktop", harness: false, fields: [], model: "", signIn: "Anthropic" };
  const calls = [];
  globalThis.request = async (_url, init) => {
    if (!init) return { harnesses: [row, { ...base, id: "zed", label: "Zed", harness: false, fields: [], model: "", signIn: "" }] };
    calls.push(JSON.parse(init.body));
    row = { ...row, model: "", config: { ...connected, applied: false } };
    return row;
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessModels))); await settle(view);
  const before = /While connected, Claude Desktop runs on OpenProgram instead of your Anthropic sign-in; choose Client Default here/;
  const restores = () => [...view.container.querySelectorAll('button, [role="menuitem"]')].filter(b => b.textContent.includes("Restore Anthropic Sign-In"));
  assert.match(view.container.textContent, before);
  assert.doesNotMatch(view.container.textContent, /While connected, Zed/);
  assert.equal(restores().length, 0);
  // connected: the action is in the row's menu
  row = { ...row, model: "test/model", config: connected };
  await view.act(async () => { await client.invalidateQueries(); await settle(view); });
  assert.doesNotMatch(view.container.textContent, before);
  assert.equal(restores().length, 1);
  // connected with no record here: the row says so, with the action beside it
  row = { ...row, model: "" };
  await view.act(async () => { await client.invalidateQueries(); await settle(view); });
  assert.match(view.container.textContent, /settings still point to OpenProgram/);
  assert.match(view.container.querySelector(".modelStatus").textContent, /Through OpenProgram/);
  const button = restores().find(b => b.closest('[role="menuitem"]') === null);
  assert.ok(button);
  await view.act(async () => { button.click(); await settle(view); });
  assert.deepEqual(calls, [{ harness: "claude_desktop", restore_sign_in: true }]);
  assert.match(view.container.textContent, before);
  await view.unmount();
});
