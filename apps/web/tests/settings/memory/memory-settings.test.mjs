// Settings → Memory: project memory path copy, embedding model preset selector
// + English-only default badge, and saving new Memory vNext settings keys.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const SWITCH = "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, disabled, size, className, title, ...rest }) => h('button', { type: 'button', role: 'switch', 'aria-checked': String(Boolean(checked)), disabled, onClick: () => onCheckedChange?.(!checked), ...rest });";
const SELECT = [
  "import { createElement as h } from 'react';",
  "export const SimpleSelect = ({ value, onValueChange, options = [], disabled, className, ...rest }) =>",
  "  h('div', { 'data-select': rest['aria-label'] ?? '', 'data-value': value ?? '' },",
  "    options.map((o) => h('button', { key: o.value, type: 'button', 'data-option': o.value, disabled: disabled || o.disabled, onClick: () => onValueChange?.(o.value) }, o.label)));",
].join("\n");

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement as h } from 'react'; export default ({ href, children, ...rest }) => h('a', { href, ...rest }, children);",
  },
  replace: {
    "/components/ui/switch.tsx": SWITCH,
    "/components/ui/select.tsx": SELECT,
    "/components/ui/tooltip.tsx": "import { createElement as h } from 'react'; export const HoverTip = ({ children }) => h('span', null, children);",
    "/components/settings/sections/schema-settings.tsx": "export const SchemaSettings = () => null;",
  },
});
installDom();
window.fetch = (...args) => globalThis.fetch(...args);

const { createElement: h } = await import("react");
const { MemorySettings } = await import("../../../components/settings/memory-settings.tsx");
const { invalidateAllSettings } = await import("../../../lib/prefs/settings-cache.ts");
const { getQueryClient } = await import("../../../lib/query-client.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 25));

function defaultSettings(overrides = {}) {
  const base = {
    "memory.backend": "local",
    "memory.writer.model": "",
    "memory.writer.extract_model": "",
    "memory.writer.enabled": true,
    "memory.writer.trigger": "auto",
    "memory.writer.trigger_tokens": 16000,
    "memory.writer.trigger_turns": 12,
    "memory.writer.idle_minutes": 20,
    "memory.writer.imported_sessions": false,
    "memory.writer.verify": false,
    "memory.organize.daily_tokens": 300000,
    "memory.retrieval.method": "auto",
    "memory.retrieval.embedding_model": "",
    "memory.retrieval.top_k": 5,
    "memory.retrieval.hybrid.weighting": "auto",
    "memory.retrieval.hybrid.file_boost": true,
    "memory.layers.project": true,
    "memory.layers.project_writes": true,
    "memory.core.inject": true,
    "memory.core.max_tokens": 2000,
    "memory.recent.limit": 50,
    ...overrides,
  };
  return Object.entries(base).map(([key, value]) => ({
    key,
    value,
    apply: key === "memory.backend" ? "next_start" : "live",
  }));
}

function mockFetch({ settingsOverrides = {}, statusOverrides = {} } = {}) {
  const saves = [];
  globalThis.fetch = async (url, init) => {
    if (url.startsWith("/api/settings") && (!init?.method || init.method === "GET")) {
      return new Response(JSON.stringify({ settings: defaultSettings(settingsOverrides) }), { status: 200 });
    }
    if (url === "/api/settings" && init?.method === "POST") {
      const body = JSON.parse(init.body);
      saves.push(body);
      return new Response(JSON.stringify({ ok: true, value: body.value }), { status: 200 });
    }
    if (url.startsWith("/api/memory/status")) {
      return new Response(JSON.stringify({
        workspace_path: "~/.openprogram/projects/default/memory",
        embedding_available: true,
        embedding_packages: true,
        ...statusOverrides,
      }), { status: 200 });
    }
    if (url.startsWith("/api/models/enabled")) {
      return new Response(JSON.stringify({
        models: [
          { id: "gpt-4o-mini", name: "GPT-4o mini", provider: "openai" },
          { id: "claude-haiku", name: "Claude Haiku", provider: "anthropic" },
        ],
        providers: [],
      }), { status: 200 });
    }
    throw new Error(`unexpected fetch ${url}`);
  };
  return saves;
}

afterEach(() => {
  document.body.innerHTML = "";
  invalidateAllSettings();
  getQueryClient().clear();
});

describe("Memory settings", () => {
  test("shows accurate project memory path and English-only warning badge for default all-minilm", async () => {
    mockFetch();
    const view = await render(h(MemorySettings));
    await view.act(settle);
    await view.act(settle);

    const text = view.container.textContent;
    assert.match(text, /~\/\.openprogram\/projects\/<project>\/memory/);
    assert.doesNotMatch(text, /<project>\/\.openprogram\/memory/);
    assert.match(text, /English-only default/);
    await view.unmount();
  });

  test("hides English-only warning when a multilingual embedding preset is active", async () => {
    mockFetch({ settingsOverrides: { "memory.retrieval.embedding_model": "multilingual-e5-small" } });
    const view = await render(h(MemorySettings));
    await view.act(settle);
    await view.act(settle);

    assert.doesNotMatch(view.container.textContent, /English-only default/);
    await view.unmount();
  });

  test("saves extract_model, embedding_model, trigger, idle_minutes, imported_sessions, organize cap, and core max_tokens", async () => {
    const saves = mockFetch();
    const view = await render(h(MemorySettings));
    await view.act(settle);
    await view.act(settle);

    async function changeSelect(ariaLabel, value) {
      const box = view.container.querySelector(`[data-select="${ariaLabel}"]`);
      assert.ok(box, `missing select ${ariaLabel}`);
      const option = box.querySelector(`button[data-option="${value}"]`);
      assert.ok(option, `missing option ${value} in ${ariaLabel}`);
      await view.act(async () => {
        option.click();
        await settle();
      });
    }

    await changeSelect("Extraction model", "openai/gpt-4o-mini");
    await changeSelect("Turns before live write", "24");
    await changeSelect("Write trigger", "compaction");
    // The turn count belongs to the Automatic trigger alone.
    const turns = view.container.querySelector('[data-select="Turns before live write"]');
    assert.ok([...turns.querySelectorAll("button")].every((option) => option.disabled));
    await changeSelect("Idle delay before writing", "60");
    await changeSelect("Daily organizing cap", "1000000");
    await changeSelect("Embedding model preset", "bge-small-zh");
    await changeSelect("Core Memory token budget", "4000");

    const importedSwitch = view.container.querySelector('[aria-label="Write imported conversations"]');
    assert.ok(importedSwitch);
    await view.act(async () => { importedSwitch.click(); await settle(); });

    assert.deepEqual(saves, [
      { key: "memory.writer.extract_model", value: "openai/gpt-4o-mini" },
      { key: "memory.writer.trigger_turns", value: 24 },
      { key: "memory.writer.trigger", value: "compaction" },
      { key: "memory.writer.idle_minutes", value: 60 },
      { key: "memory.organize.daily_tokens", value: 1000000 },
      { key: "memory.retrieval.embedding_model", value: "bge-small-zh" },
      { key: "memory.core.max_tokens", value: 4000 },
      { key: "memory.writer.imported_sessions", value: true },
    ]);
    await view.unmount();
  });
});
