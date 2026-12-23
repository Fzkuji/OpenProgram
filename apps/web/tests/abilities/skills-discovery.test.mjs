// PROD-11: Skills Discovery removes nested interactive buttons inside clickable
// cards, wires Update N to real installation while keeping refresh diff separate,
// disables empty custom URL submission, and confirms custom source removal.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const state = {
  installedCalls: [],
  removedSources: [],
  addedSources: [],
  confirmCalls: [],
  diffCalls: [],
};
globalThis.__skillsDiscoveryTestState = state;

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/abilities/skills-store": [
      "export const useSkills = () => ({",
      "  skills: [{ name: 'acme/alpha', source: 'user', enabled: true }, { name: 'acme/beta', source: 'user', enabled: true }],",
      "  discoverySources: ['https://github.com/org/acme'],",
      "  discoverySuggested: [],",
      "  fetchDiscoverySources: async () => {},",
      "  fetchDiscoverySuggested: async () => {},",
      "  addDiscoverySource: async (url) => { globalThis.__skillsDiscoveryTestState.addedSources.push(url); },",
      "  removeDiscoverySource: async (url) => { globalThis.__skillsDiscoveryTestState.removedSources.push(url); },",
      "  browseDiscovery: async () => [{ name: 'alpha', description: 'Alpha skill' }, { name: 'beta', description: 'Beta skill' }],",
      "  installFromDiscovery: async (url, name, slug) => {",
      "    globalThis.__skillsDiscoveryTestState.installedCalls.push([url, name, slug]);",
      "    return slug ? `${slug}/${name}` : name;",
      "  },",
      "  deleteSkill: async () => {},",
      "});",
    ].join("\n"),
    "@/lib/abilities/kept-read": [
      "export const isAbort = () => false;",
      "export const readUntilAnswered = async (_key, reader) => reader();",
    ].join("\n"),
  },
  replace: {
    "/components/ui/confirm-dialog.tsx": [
      "export const confirmAction = async (opts) => {",
      "  globalThis.__skillsDiscoveryTestState.confirmCalls.push(opts);",
      "  return true;",
      "};",
    ].join("\n"),
    "/components/ui/tooltip.tsx": [
      "export const HoverTip = ({ children }) => children;",
    ].join("\n"),
    "/components/ui/disclosure-motion.tsx": [
      "import { createElement as h } from 'react';",
      "export const MotionDrawer = ({ open, children }) => (open ? h('div', { 'data-slot': 'motion-drawer' }, children) : null);",
    ].join("\n"),
    "/components/ui/select.tsx": [
      "import { createElement as h } from 'react';",
      "export const SimpleSelect = ({ label, value, options, onValueChange, className }) => h('select', { 'aria-label': label, value, className, onChange: (e) => onValueChange(e.target.value) }, (options || []).map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
    ].join("\n"),
  },
});
installDom();

const { createElement: h } = await import("react");
const { DiscoverySources } = await import("../../components/skills/discovery/index.tsx");

const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

afterEach(() => {
  document.body.innerHTML = "";
  state.installedCalls.length = 0;
  state.removedSources.length = 0;
  state.addedSources.length = 0;
  state.confirmCalls.length = 0;
  state.diffCalls.length = 0;
});

test("PROD-11: DiscoverySources has zero nested interactive buttons, wires Update N separately from diff refresh, and confirms custom removal", async () => {
  globalThis.fetch = async (url) => {
    state.diffCalls.push(String(url));
    return new Response(JSON.stringify({ outdated: ["acme/alpha", "acme/beta"] }), { status: 200 });
  };

  const view = await render(h(DiscoverySources, {}));
  await view.act(settle);

  // 1. No nested <button> inside another <button> or [role="button"].
  for (const btn of view.container.querySelectorAll("button")) {
    assert.equal(btn.parentElement?.closest('button, [role="button"]'), null, "button must not be nested inside another interactive control");
  }
  assert.equal(view.container.querySelector('[role="button"]'), null, "source row uses native <button aria-expanded>, not div[role=button]");

  // 2. Click expand button -> loads catalog and outdated diff (2 outdated).
  const expandBtn = view.container.querySelector('button[aria-expanded]');
  assert.ok(expandBtn, "expand header is a native button with aria-expanded");
  await view.act(async () => {
    expandBtn.click();
    await settle();
  });
  assert.equal(expandBtn.getAttribute("aria-expanded"), "true");

  // 3. Separate "Update 2" button installs outdated skills; separate refresh icon checks diff.
  const updateBtn = [...view.container.querySelectorAll("button")].find((el) => el.textContent.includes("Update 2"));
  assert.ok(updateBtn, "Update 2 button appears when outdated skills exist");
  await view.act(async () => {
    updateBtn.click();
    await settle();
  });
  assert.deepEqual(state.installedCalls, [
    ["https://github.com/org/acme", "alpha", "acme"],
    ["https://github.com/org/acme", "beta", "acme"],
  ]);

  const diffBefore = state.diffCalls.length;
  const refreshBtn = view.container.querySelector('button[aria-label*="Check github.com"]');
  assert.ok(refreshBtn, "dedicated icon refresh button exists with accessible label");
  await view.act(async () => {
    refreshBtn.click();
    await settle();
  });
  assert.equal(state.diffCalls.length, diffBefore + 1, "refresh button queries /api/skills/discovery/diff");

  // 4. Add custom source button is disabled while URL input is empty.
  const addBtn = [...view.container.querySelectorAll("button")].find((el) => el.textContent.trim() === "Add");
  assert.ok(addBtn, "Add button renders");
  assert.equal(addBtn.disabled, true, "Add button is disabled when URL is empty");

  // 5. Removing a custom source requires destructive confirmAction().
  const removeBtn = [...view.container.querySelectorAll("button")].find((el) => el.textContent.trim() === "Remove source");
  assert.ok(removeBtn, "Remove source button renders for custom catalog");
  await view.act(async () => {
    removeBtn.click();
    await settle();
  });
  assert.equal(state.confirmCalls.length, 1);
  assert.equal(state.confirmCalls[0].destructive, true);
  assert.deepEqual(state.removedSources, ["https://github.com/org/acme"]);
  await view.unmount();
});
