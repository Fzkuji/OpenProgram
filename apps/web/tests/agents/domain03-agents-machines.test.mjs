// Domain 03 Agents & Machines regressions: TASK-04..08, TASK-10..14, TASK-16, TASK-20..22.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const state = (globalThis.__domain03Test = {
  machines: [
    { id: "local", name: "This computer", kind: "local", system: "macos" },
    { id: "ssh-1", name: "Build box", kind: "ssh", system: "linux", status: { state: "connected" } },
    { id: "ssh-2", name: "Offline box", kind: "ssh", status: { state: "disconnected" } },
  ],
  catalog: {
    programs: [{ name: "web", description: "Browse pages", category: "application" }],
    tools: [
      { name: "read", description: "Read files\\nuse `edit` instead", source: "builtin", disabled: false },
      { name: "write", description: "Write files", source: "builtin", disabled: false },
    ],
    profiles: { default: ["read"] },
  },
});

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/machines/store": [
      "export const LOCAL_ID = 'local';",
      "const snapshot = () => ({ items: globalThis.__domain03Test.machines, wsl: globalThis.__domain03Test.wsl });",
      "export const useMachines = (sel) => sel(snapshot());",
      "useMachines.getState = snapshot;",
      "export const ensureMachines = async () => {};",
      "export const environmentMachines = (items) => items;",
      "export const findMachine = (items, id) => items.find((m) => m.id === id) ?? null;",
      "export const machineIconName = () => 'server';",
      "export const machineKeepsFiles = () => false;",
      "export const machineOnline = (m) => m.id === 'local' || m.status?.state === 'connected';",
    ].join("\n"),
    "@/lib/net/fetch-client": [
      "export const jsonFetch = async (url) => {",
      "  if (url === '/api/programs') return globalThis.__domain03Test.catalog.programs;",
      "  if (url === '/api/tools') return globalThis.__domain03Test.catalog.tools;",
      "  if (url === '/api/tool-profiles') return { profiles: globalThis.__domain03Test.catalog.profiles };",
      "  return [];",
      "};",
    ].join("\n"),
    "@/components/chat/top-bar/chips/model-mark": [
      "import { createElement as h } from 'react';",
      "export const ModelMark = ({ provider, size }) => h('span', { 'data-model-mark': provider, 'data-size': String(size) });",
    ].join("\n"),
    "@/lib/net/ws/ws-request": [
      "export const wsRequest = async (action, payload) => {",
      "  (globalThis.__domain03Requests ??= []).push([action, payload]);",
      "  return action === 'save_machine' ? { ok: true, id: 'ubuntu-24-04' } : null;",
      "};",
      "export const wsFire = () => true; export const wsListen = () => () => {};",
    ].join("\n"),
    "@/components/ui/folder-picker": "export const useFolderPicker = () => ({ pickFolder: async () => null, folderPickerDialog: null, manualOpen: false });",
  },
  replace: {
    "/components/ui/dialog.tsx": [
      "import { createElement as h } from 'react';",
      "export const Dialog = ({ open, children }) => (open ? children : null);",
      "export const DialogContent = ({ className, children }) => h('div', { 'data-slot': 'dialog-content', className }, children);",
      "export const DialogHeader = ({ children }) => h('div', null, children);",
      "export const DialogTitle = ({ children }) => h('h2', null, children);",
      "export const DialogDescription = ({ children }) => h('p', null, children);",
      "export const DialogFooter = ({ children }) => h('div', { 'data-slot': 'dialog-footer' }, children);",
    ].join("\n"),
    "/components/ui/select.tsx": [
      "import { createElement as h } from 'react';",
      "export const SimpleSelect = ({ id, label, value, options, onValueChange, className }) => h('select', { id, 'aria-label': label, value, className, onChange: (e) => onValueChange(e.target.value) }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
    ].join("\n"),
    "/components/ui/checkbox.tsx": [
      "import { createElement as h } from 'react';",
      "export const Checkbox = ({ checked, onCheckedChange }) => h('input', { type: 'checkbox', checked: checked === true, readOnly: true, onClick: () => onCheckedChange(!checked) });",
    ].join("\n"),
    "/components/ui/radio-group.tsx": [
      "import { createElement as h } from 'react';",
      "export const RadioGroup = ({ children, className }) => h('div', { className }, children);",
      "export const RadioGroupItem = ({ value }) => h('input', { type: 'radio', value, readOnly: true });",
    ].join("\n"),
  },
});
installDom();

const { createElement: h, useState } = await import("react");
const { MachineChoiceRows, compactMachineWhere } = await import("../../components/machines/open-folder-on.tsx");
const { MachineIcon } = await import("../../components/machines/machine-icon.tsx");
const { SystemLogo } = await import("../../components/machines/system-logo.tsx");
const { ModelPicker } = await import("../../components/agents/model-picker.tsx");
const { CapabilityPanel } = await import("../../components/agents/agent-capabilities.tsx");
const { forgetKept } = await import("../../lib/abilities/kept-read.ts");

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
const english = (en) => en;
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

afterEach(() => {
  document.body.innerHTML = "";
  forgetKept();
});

test("TASK-14: MachineChoiceRows uses semantic buttons, shows icon on local row, and offline fallback uses SVG mask", async () => {
  const picked = [];
  const view = await render(h(MachineChoiceRows, { onPick: (m) => picked.push(m.id), onAddMachine: () => {} }));
  const buttons = [...view.container.querySelectorAll("button[data-machine-choice]")];
  assert.deepEqual(buttons.map((b) => b.getAttribute("data-machine-choice")), ["local", "ssh-1", "ssh-2"]);
  assert.equal(buttons[2].disabled, true, "offline machine button is disabled");
  // Local machine row now carries MachineIcon (same column alignment as remote machines)
  assert.ok(buttons[0].querySelector("svg"), "local machine row renders MachineIcon");
  await view.act(() => buttons[0].click());
  assert.deepEqual(picked, ["local"]);
  await view.unmount();

  // Offline machine without system uses SVG <mask> instead of hardcoded --color-sidebar stroke
  const offlineView = await render(h(MachineIcon, { machine: state.machines[2], size: 16 }));
  assert.ok(offlineView.container.querySelector("mask"), "fallback offline icon uses SVG <mask>");
  assert.doesNotMatch(offlineView.container.innerHTML, /--color-sidebar/);
  await offlineView.unmount();
});

test("SystemLogo optically centers the macOS Apple silhouette across static, offline, and running states", async () => {
  const staticView = await render(h(SystemLogo, { system: "macos", size: 16 }));
  const staticGroup = staticView.container.querySelector('svg > g[transform="translate(0 -1)"]');
  assert.ok(staticGroup, "static macOS logo applies upward optical alignment transform");
  assert.equal(staticGroup.querySelectorAll("path").length, 2, "renders both Apple body and leaf");
  await staticView.unmount();

  const offlineView = await render(h(SystemLogo, { system: "macos", size: 16, offline: true }));
  const offlineGroup = offlineView.container.querySelector('g[transform="translate(0 -1)"]');
  assert.ok(offlineGroup, "offline macOS logo applies the same optical alignment transform");
  const mask = offlineView.container.querySelector("mask");
  assert.ok(Number(mask.getAttribute("y")) <= -2, "offline mask covers the shifted leaf top without clipping");
  const slash = offlineView.container.querySelector("svg > line");
  assert.deepEqual(
    [slash.getAttribute("x1"), slash.getAttribute("y1"), slash.getAttribute("x2"), slash.getAttribute("y2")],
    ["3.5", "4.5", "20.5", "21.5"],
    "offline slash centers on the optically shifted Apple silhouette",
  );
  await offlineView.unmount();

  const runningView = await render(h(SystemLogo, { system: "macos", size: 20, running: true }));
  const frames = [...runningView.container.querySelectorAll("svg > g")];
  assert.ok(frames.length > 1, "running macOS logo renders animation frames");
  for (const frame of frames) {
    assert.ok(
      frame.querySelector('g[transform="translate(0 -1)"]'),
      "every running frame applies the optical alignment transform",
    );
  }
  assert.ok(
    runningView.container.querySelector('path[transform*="12.05 5.45)"]'),
    "animated leaf keeps its local stem sway pivot inside the optical transform group",
  );
  await runningView.unmount();
});

test("MachineChoiceRows keeps showWhere=false single-line and stacks compact hosts under names when showWhere=true", async () => {
  assert.equal(compactMachineWhere("https://openprogram-legion.taila8b168.ts.net"), "openprogram-legion.taila8b168.ts.net");
  assert.equal(compactMachineWhere("http://192.168.1.10:18100/"), "192.168.1.10:18100");
  assert.equal(compactMachineWhere("me@box"), "me@box");
  assert.equal(compactMachineWhere("Ubuntu-24.04"), "Ubuntu-24.04");
  assert.equal(compactMachineWhere("   "), "");

  const prev = state.machines;
  state.machines = [
    ...prev,
    {
      id: "legion",
      name: "legion",
      kind: "openprogram",
      system: "windows",
      status: { state: "connected" },
      connection: { kind: "openprogram", where: "https://openprogram-legion.taila8b168.ts.net" },
    },
  ];
  try {
    // Default showWhere=false (used by ProjectsPage) omits address subtitles.
    const compactView = await render(h(MachineChoiceRows, { onPick: () => {}, onAddMachine: () => {} }));
    const compactRow = compactView.container.querySelector('button[data-machine-choice="legion"]');
    assert.equal(compactRow.querySelector("[data-machine-name]")?.textContent, "legion");
    assert.equal(compactRow.querySelector("[data-machine-where]"), null);
    assert.doesNotMatch(compactRow.className, /\bitems-start\b/);
    await compactView.unmount();

    // showWhere=true stacks the compacted host below the full device name.
    const detailView = await render(h(MachineChoiceRows, { onPick: () => {}, onAddMachine: () => {}, showWhere: true }));
    const detailRow = detailView.container.querySelector('button[data-machine-choice="legion"]');
    const nameEl = detailRow.querySelector("[data-machine-name]");
    const whereEl = detailRow.querySelector("[data-machine-where]");
    assert.match(detailRow.className, /\bitems-start\b/);
    assert.match(nameEl.parentElement.className, /\bflex-col\b/);
    assert.equal(nameEl.textContent, "legion");
    assert.equal(whereEl.textContent, "openprogram-legion.taila8b168.ts.net");
    assert.equal(whereEl.getAttribute("data-tip"), "https://openprogram-legion.taila8b168.ts.net");
    await detailView.unmount();
  } finally {
    state.machines = prev;
  }
});

test("MachineChoiceRows lists a WSL distribution that is no machine yet; choosing it adds it, then picks it", async () => {
  const picked = [];
  state.wsl = ["Ubuntu-24.04"];
  globalThis.__domain03Requests = [];
  try {
    const view = await render(h(MachineChoiceRows, { onPick: (m) => picked.push(m.id), onAddMachine: () => {} }));
    const row = view.container.querySelector("button[data-wsl-choice='Ubuntu-24.04']");
    assert.match(row.textContent, /Ubuntu-24\.04 \(WSL\)/);
    state.machines = [...state.machines, { id: "ubuntu-24-04", name: "Ubuntu-24.04", kind: "wsl", status: { state: "connecting" } }];
    await view.act(async () => { row.click(); await settle(); await settle(); });
    assert.deepEqual(globalThis.__domain03Requests, [
      ["save_machine", { machine: { name: "Ubuntu-24.04", connection: { kind: "wsl", distro: "Ubuntu-24.04" } } }]]);
    assert.deepEqual(picked, ["ubuntu-24-04"]);
    await view.unmount();
  } finally {
    delete state.wsl;
    state.machines = state.machines.filter((m) => m.id !== "ubuntu-24-04");
  }
});

test("TASK-10 & TASK-22: ModelPicker uses provider ModelMark icons and widened Thinking effort trigger", async () => {
  const catalog = {
    loading: false,
    inherited: { provider: "anthropic", id: "claude-sonnet" },
    models: [
      { provider: "anthropic", id: "claude-sonnet", name: "Claude Sonnet", thinking_levels: ["off", "low", "medium", "high", "xhigh"], default_thinking_level: "xhigh" },
      { provider: "deepseek", id: "deepseek-r1", name: "DeepSeek R1", thinking_levels: ["medium", "high"] },
    ],
  };
  const view = await render(h(ModelPicker, {
    draft: { model: { provider: "anthropic", id: "claude-sonnet" }, thinking_effort: "" },
    update: () => {},
    catalog,
    text: english,
    layout: "rows",
  }));
  const effortSelect = view.container.querySelector("#agent-effort");
  assert.match(effortSelect.className, /w-auto/, "layout=rows effort trigger is not locked to max-w-48");
  assert.match(effortSelect.className, /min-w-48/);
  const effortLabels = [...effortSelect.querySelectorAll("option")].map((opt) => opt.textContent);
  assert.equal(effortLabels[0], "Inherit model default (XHigh)");
  assert.ok(effortLabels.includes("Off"), "off renders formatted label Off");
  assert.ok(effortLabels.includes("XHigh"), "xhigh renders formatted label XHigh");
  assert.ok(!effortLabels.includes("xhigh"), "raw lowercase xhigh is not rendered");
  assert.ok(!effortLabels.includes("off"), "raw lowercase off is not rendered");
  assert.ok(view.container.querySelector('[data-model-mark="anthropic"]'), "trigger renders provider brand mark");

  const pickerBtn = view.container.querySelector("#agent-model-picker");
  await view.act(() => pickerBtn.click());
  const dialog = view.container.querySelector('[data-slot="dialog-content"]');
  assert.ok(dialog.querySelector('[data-model-mark="deepseek"]'), "model dialog options render provider brand marks");
  await view.unmount();
});

test("TASK-22: CapabilityPanel renders sticky group header with selected count and Select all / Clear toggle", async () => {
  let latestDraft = {
    id: "a1",
    tools: { mode: "none", allowed: [], disabled: [] },
    skills: { allowed: [], disabled: [], categories: [] },
    mcp: { allowed: [], disabled: [], required: [] },
  };
  function Host() {
    const [draft, setDraft] = useState(latestDraft);
    latestDraft = draft;
    return h(CapabilityPanel, {
      kind: "programs",
      draft,
      update: (patch) => setDraft((cur) => ({ ...cur, ...patch })),
      text: english,
    });
  }
  const view = await render(h(Host));
  await view.act(settle);
  const browseBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("Browse Programs"));
  await view.act(() => browseBtn.click());
  await view.act(settle);

  const dialog = view.container.querySelector('[data-slot="dialog-content"]');
  const groupHeader = dialog.querySelector(".catalogGroupHeader");
  assert.ok(groupHeader, "renders sticky catalogGroupHeader");
  assert.match(groupHeader.textContent, /0 \/ 2/);
  // Raw escaped \n and backticks are stripped from tool schema description
  assert.doesNotMatch(dialog.textContent, /\\n|`edit`/);

  const selectAllBtn = [...groupHeader.querySelectorAll("button")].find((b) => b.textContent.trim() === "Select all");
  await view.act(() => selectAllBtn.click());
  assert.equal(latestDraft.tools.mode, "selected");
  assert.deepEqual(latestDraft.tools.allowed.sort(), ["read", "write"]);
  assert.match(groupHeader.textContent, /2 \/ 2/);

  const clearBtn = [...groupHeader.querySelectorAll("button")].find((b) => b.textContent.trim() === "Clear");
  await view.act(() => clearBtn.click());
  assert.equal(latestDraft.tools.mode, "none");
  await view.unmount();
});

test("TASK-04..08, TASK-11..12, TASK-16, TASK-20, TASK-21: agents CSS and TSX contracts hold", () => {
  const css = read("components/agents/agents-page.module.css");
  assert.match(css, /\.gridHandle,\.editorHandle\{display:none\}/, "TASK-06 hides editorHandle at <=900px");
  assert.match(css, /\.quickPanel\{[^}]*position:absolute;[^}]*max-height:60%/, "TASK-04 caps mobile quickPanel at 60% overlay");
  assert.match(css, /\.creationFields \.modelSelection\{grid-template-columns:minmax\(0,1fr\);gap:12px\}/, "TASK-07 stacks New Agent model picker");
  assert.match(css, /\.memoryFields:disabled \.memoryFields\{opacity:1\}/, "TASK-08 prevents double fieldset opacity");
  assert.match(css, /\.workspaceList\{border:1px solid var\(--border\);border-radius:var\(--radius-lg\);overflow:hidden\}/, "TASK-11 unified outer radius");
  assert.match(css, /\.workspaceFile>span\{[^}]*border-radius:var\(--radius-sm\)/, "TASK-11 concentric inner icon radius");
  assert.match(css, /\.memoryFields>\.writeSpaceField\{max-width:360px\}/, "TASK-12 scopes 360px to writeSpaceField only");
  assert.match(css, /\.scopeCard\{[^}]*border-radius:var\(--radius-xl\)/, "TASK-20 concentric scopeCard radius");
  assert.match(css, /\.catalogGroupHeader\{position:sticky;top:0;z-index:1;/, "TASK-22 sticky group header");
  assert.match(css, /\.catalogRow small\{[^}]*-webkit-line-clamp:2/, "TASK-22 2-line description clamp");

  const page = read("components/agents/agents-page.tsx");
  assert.match(page, /size=\{compactAvatar \? 28 : 40\}/, "TASK-05 responsive header avatar");
  assert.match(page, /borderRadius:\s*10/, "TASK-20 rowFrame morph radius matches 10px RailItem");
  assert.match(page, /size="icon" className=\{styles\.moreMenu\}/, "TASK-20 aligns moreMenu height to 30px");
  assert.match(page, /MANAGE_HEADER_SEARCH/, "TASK-21 unified header search width");
  assert.match(page, /DelayedLoading/, "TASK-21 cold-load skeleton");
  const createBlock = page.slice(page.indexOf('dialog === "create" || dialog === "duplicate"'));
  assert.ok(createBlock.indexOf('text("Agent name"') < createBlock.indexOf("<ModelPicker"), "TASK-07 Agent name before ModelPicker");

  const overview = read("components/agents/agent-overview.tsx");
  assert.match(overview, /onClick=\{\(\) => openFull\("overview"\)\}>\{text\("All settings"/, "TASK-04 All settings button");
  assert.match(overview, /<div className="min-h-0 min-w-0 flex-1 overflow-y-auto p-4">\s*<fieldset\b[^>]*disabled=\{busy\}/, "TASK-04 scrolls div wrapper instead of Chromium-non-clipping fieldset");
  assert.match(css, /\.quickFoot\{[^}]*flex-shrink:0;[^}]*background:var\(--bg-input\)/, "TASK-04 quickFoot has opaque surface and never shrinks");
  assert.match(overview, /max-\[1200px\]:hidden/, "TASK-16/PROD-04 hides redundant AgentChips at <=1200px");

  const panels = read("components/agents/agent-panels.tsx");
  assert.match(panels, /max-\[560px\]:data-with-content:items-stretch/, "PROD-04 matches SettingsRow data-with-content specificity below 560px");
  assert.match(panels, /id="agent-name" className="w-64 max-\[560px\]:w-full"/, "PROD-04 avoids bare w-full so SettingsRow [&>[data-slot=input].w-full]:w-48 does not lock input to 192px");
  assert.match(panels, /id="agent-id" className="w-64 font-mono max-\[560px\]:w-full"/, "PROD-04 Agent ID input widens cleanly to w-64 on desktop and full width <=560px");

  const rfp = read("components/machines/remote-folder-picker.tsx");
  assert.match(rfp, /import \{ Input \} from "@\/components\/ui\/input"/, "TASK-13 uses shared Input");
  assert.doesNotMatch(rfp, /<input\b/, "TASK-13 no hand-rolled <input>");
  assert.doesNotMatch(rfp, /<div[^>]*onClick=/, "TASK-14 no clickable <div onClick> rows");
});
