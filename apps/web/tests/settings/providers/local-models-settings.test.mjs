// Local model Settings UI: capability badges (Vision, Thinking, Context) on
// local/custom model rows, Add/Edit model capability & token limit controls,
// custom provider API protocol selector (OpenAI Compatible vs Anthropic
// Compatible), and Local server auto-start + launch command controls.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";
import {
  CATALOGUE,
  DETECTED,
  NOW,
  STATES,
  UI_STUBS,
  button,
  credentialList,
  fakeFetch,
  settle,
  typeInto,
} from "../../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@tanstack/react-query": "export * from '@tanstack/query-core'; export const useQueryClient = () => ({ invalidateQueries() {} });",
  },
  replace: {
    ...UI_STUBS,
    "/lib/net/api.ts": "export const api = { switchModel: async (...args) => { (globalThis.switched ??= []).push(args); return {}; } };",
    "/lib/runtime-bridge/providers.ts": "export const loadAgentSettings = () => {};",
    "/components/settings/providers/auth/provider-login.tsx": "export const ProviderLogin = () => null; export const MethodChoices = () => null;",
    "/components/settings/providers/auth/base-url.tsx": "import { createElement as h } from 'react'; export const BaseUrl = () => h('div', { 'data-base-url': '' });",
    "/components/settings/providers/auth/setup-hint.tsx": "export const SetupHint = () => null; export const CliInfo = () => null;",
    "/components/settings/providers/auth/connectivity.tsx": "export const Connectivity = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { Detail } = await import("../../../components/settings/providers/detail.tsx");
const { AddProviderDialog } = await import("../../../components/settings/providers/add/add-provider-dialog.tsx");
const { AddCustomProvider } = await import("../../../components/settings/providers/add-custom-provider.tsx");
const {
  buildModelInputModalities,
  defaultLocalServerCommandPlaceholder,
  formatServerCommand,
  modelHasVision,
  parsePositiveInt,
  protocolLabel,
} = await import("../../../lib/settings/provider-config.ts");
const { invalidateAllSettings } = await import("../../../lib/prefs/settings-cache.ts");

console.warn = () => {};

const realNow = Date.now;
Date.now = () => NOW * 1000;
process.on("exit", () => { Date.now = realNow; });

const OLLAMA = {
  id: "ollama",
  label: "Ollama",
  enabled: true,
  kind: "api",
  local: true,
  api: "openai-completions",
  supports_fetch: true,
  default_base_url: "http://127.0.0.1:11434/v1",
  base_url: "http://127.0.0.1:11434/v1",
};

const OLLAMA_MODELS = [
  {
    id: "qwen3.5:9b",
    name: "Qwen 3.5 9B",
    enabled: true,
    context_window: 32768,
    max_tokens: 8192,
    input: ["text", "image"],
    vision: true,
    reasoning: true,
    tools: true,
    api: "openai-completions",
  },
  {
    id: "gemma4:12b",
    name: "Gemma 4 12B",
    enabled: true,
    context_window: 131072,
    max_tokens: 8192,
    input: ["text", "image", "audio"],
    vision: false,
    reasoning: false,
    tools: null,
    api: "openai-completions",
  },
  {
    id: "llama3.2:3b",
    name: "Llama 3.2 3B",
    enabled: false,
    context_window: 8192,
    max_tokens: 2048,
    input: ["text"],
    vision: false,
    reasoning: false,
    tools: false,
    api: "openai-completions",
  },
];

const EMPTY_USAGE = {
  provider: "ollama",
  days: 30,
  since: NOW - 30 * 86400,
  until: NOW,
  group: "day,model",
  totals: {
    calls: 0,
    cost_usd: 0,
    list_price_usd: 0,
    included: false,
    unpriced_calls: 0,
    input_tokens: 0,
    output_tokens: 0,
    cache_read_tokens: 0,
    cache_write_tokens: 0,
    total_tokens: 0,
    cache_share: null,
  },
  series: [],
  models: [],
  quota_samples: [],
};

const OLLAMA_CONFIG = {
  base_url: "http://127.0.0.1:11434/v1",
  use_responses_api: false,
  api: "openai-completions",
  server_autostart: false,
  server_command: "",
  server_default_command: "ollama serve",
  server_loopback: true,
  server_running: true,
};

function serveOllama(extra = {}) {
  let config = { ...OLLAMA_CONFIG };
  return fakeFetch({
    "GET /api/providers/ollama/models": { models: OLLAMA_MODELS },
    "GET /api/providers/ollama/usage": EMPTY_USAGE,
    "GET /api/providers/ollama/credentials": credentialList("ollama", []),
    "GET /api/providers/ollama/config": () => ({ ...config }),
    "POST /api/providers/ollama/config": (body) => {
      config = { ...config, ...body };
      return { ...config };
    },
    "POST /api/providers/ollama/models": (body) => ({
      ok: true,
      provider: "ollama",
      model: body.id,
      spec: body,
    }),
    ...extra,
  });
}

async function openDetail(provider = OLLAMA, status = STATES.local) {
  const changes = [];
  const view = await render(h(Detail, {
    provider,
    status,
    onToggle: (on) => changes.push(["toggle", on]),
    onChanged: () => changes.push(["changed"]),
  }));
  await settle(view, 4);
  return { view, changes };
}

afterEach(() => {
  document.body.innerHTML = "";
  invalidateAllSettings();
  globalThis.confirmRequests = [];
  globalThis.switched = [];
});

describe("provider-config helpers", () => {
  test("modelHasVision recognizes canonical input, legacy vision, and input_modalities", () => {
    assert.equal(modelHasVision({ input: ["text", "image"], vision: false }), true);
    assert.equal(modelHasVision({ input: ["text"], vision: false }), false);
    assert.equal(modelHasVision({ input_modalities: ["text", "image"] }), true);
    assert.equal(modelHasVision({ vision: true }), true);
    assert.equal(modelHasVision({}), false);
  });

  test("buildModelInputModalities toggles image while keeping other modalities", () => {
    assert.deepEqual(buildModelInputModalities(undefined, false), ["text"]);
    assert.deepEqual(buildModelInputModalities(undefined, true), ["text", "image"]);
    assert.deepEqual(buildModelInputModalities(["text", "audio"], true), ["text", "audio", "image"]);
    assert.deepEqual(buildModelInputModalities(["text", "image", "audio"], false), ["text", "audio"]);
  });

  test("server command formatting, placeholders, positive ints, and protocol labels", () => {
    assert.equal(formatServerCommand(["ollama", "serve"]), "ollama serve");
    assert.equal(formatServerCommand("lms server start"), "lms server start");
    assert.equal(formatServerCommand(undefined), "");
    assert.equal(defaultLocalServerCommandPlaceholder("ollama"), "ollama serve");
    assert.equal(defaultLocalServerCommandPlaceholder("lmstudio"), "lms server start");
    assert.equal(defaultLocalServerCommandPlaceholder("custom-id"), "");
    assert.equal(parsePositiveInt("32768"), 32768);
    assert.equal(parsePositiveInt("0"), null);
    assert.equal(parsePositiveInt("-10"), null);
    assert.equal(parsePositiveInt("32.5"), null);
    const en = (e) => e;
    assert.equal(protocolLabel("openai-completions", en), "OpenAI Compatible");
    assert.equal(protocolLabel("anthropic-messages", en), "Anthropic Compatible");
    assert.equal(protocolLabel(undefined, en), null);
  });
});

describe("custom provider protocol selector", () => {
  test("defaults to OpenAI Compatible and switches to Anthropic Compatible for local endpoints", async () => {
    const calls = fakeFetch({
      "POST /api/providers/custom": (body) => ({
        ok: true,
        id: "local-anthropic",
        label: body.label,
        base_url: body.base_url,
        local: body.local,
        api: body.api,
      }),
    });
    const created = [];
    const view = await render(h(AddCustomProvider, {
      defaultOpen: true,
      onCreated: (id) => created.push(id),
    }));
    await settle(view);

    const group = view.container.querySelector('[role="group"][aria-label="API protocol"]');
    assert.ok(group, "renders the shared ToggleGroup protocol selector");
    assert.equal(view.container.querySelector("select"), null, "uses shared UI kit, never raw <select>");
    assert.equal(button(group, "OpenAI Compatible").getAttribute("aria-pressed"), "true");
    assert.equal(button(group, "Anthropic Compatible").getAttribute("aria-pressed"), "false");

    const inputs = [...view.container.querySelectorAll("input")];
    await typeInto(view, inputs[0], "Local Anthropic");
    await view.act(() => view.container.querySelector('[role="checkbox"]').click());
    assert.match(inputs[1].getAttribute("placeholder"), /http:\/\/127\.0\.0\.1:11434\/v1/);

    await view.act(() => button(group, "Anthropic Compatible").click());
    assert.equal(button(group, "Anthropic Compatible").getAttribute("aria-pressed"), "true");
    assert.match(inputs[1].getAttribute("placeholder"), /http:\/\/127\.0\.0\.1:11434\)/);

    await typeInto(view, inputs[1], "http://127.0.0.1:11434");
    const form = view.container.querySelector("form");
    await view.act(() => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await settle(view);

    assert.deepEqual(calls, [[
      "POST",
      "/api/providers/custom",
      {
        label: "Local Anthropic",
        base_url: "http://127.0.0.1:11434",
        local: true,
        api: "anthropic-messages",
      },
    ]]);
    assert.deepEqual(created, ["local-anthropic"]);
    await view.unmount();
  });

  test("AddProviderDialog Custom step exposes the protocol selector and submits cleanly", async () => {
    const calls = fakeFetch({
      "POST /api/providers/custom": (body) => ({
        ok: true,
        id: "mlx-local",
        label: body.label,
        base_url: body.base_url,
        local: body.local,
        api: body.api,
      }),
    });
    const opened = [];
    const view = await render(h(AddProviderDialog, {
      open: true,
      start: { step: "custom" },
      detected: DETECTED,
      catalogue: CATALOGUE,
      onOpenChange() {},
      onConnected() {},
      onOpenProvider: (id) => opened.push(id),
    }));
    await settle(view);

    const group = view.container.querySelector('[role="group"][aria-label="API protocol"]');
    assert.ok(group);
    const inputs = [...view.container.querySelectorAll("input")];
    await typeInto(view, inputs[0], "MLX Local");
    await typeInto(view, inputs[1], "http://127.0.0.1:8080/v1");
    await view.act(() => view.container.querySelector('[role="checkbox"]').click());
    const form = view.container.querySelector("#add-custom-provider-form");
    await view.act(() => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await settle(view);

    assert.deepEqual(calls, [[
      "POST",
      "/api/providers/custom",
      {
        label: "MLX Local",
        base_url: "http://127.0.0.1:8080/v1",
        local: true,
        api: "openai-completions",
      },
    ]]);
    assert.deepEqual(opened, ["mlx-local"]);
    await view.unmount();
  });
});

describe("local model capability badges, add form, and quick edit", () => {
  test("displays Vision, Thinking, Tools, and Context badges for local models and protocol badge in Endpoint", async () => {
    serveOllama();
    const { view } = await openDetail({ ...OLLAMA, api: "anthropic-messages" });

    const protocol = view.container.querySelector('[data-protocol="anthropic-messages"]');
    assert.ok(protocol);
    assert.equal(protocol.textContent, "Anthropic Compatible");

    const qwen = view.container.querySelector('tr[data-model="qwen3.5:9b"]');
    assert.equal(qwen.querySelector('[data-capability="context"]').textContent, "33K");
    assert.equal(qwen.querySelector('[data-capability="vision"]').textContent, "Vision");
    assert.equal(qwen.querySelector('[data-capability="reasoning"]').textContent, "Thinking");
    assert.equal(qwen.querySelector('[data-capability="tools"]').textContent, "Tools");

    // gemma4:12b has "image" in input even with vision: false, and no reasoning.
    const gemma = view.container.querySelector('tr[data-model="gemma4:12b"]');
    assert.equal(gemma.querySelector('[data-capability="context"]').textContent, "131K");
    assert.equal(gemma.querySelector('[data-capability="vision"]').textContent, "Vision");
    assert.equal(gemma.querySelector('[data-capability="reasoning"]'), null);
    assert.equal(gemma.querySelector('[data-capability="tools"]'), null);

    // llama3.2:3b has neither vision nor reasoning nor tools.
    const llama = view.container.querySelector('tr[data-model="llama3.2:3b"]');
    assert.equal(llama.querySelector('[data-capability="vision"]'), null);
    assert.equal(llama.querySelector('[data-capability="reasoning"]'), null);
    await view.unmount();
  });

  test("Add model form defaults local limits to 32768 / 8192 and saves Vision & Thinking toggles", async () => {
    const calls = serveOllama();
    const { view } = await openDetail();
    const addSection = view.container.querySelector("[data-add-model-section]");
    assert.ok(addSection);

    const idInput = addSection.querySelector('input[aria-label="Model id"]');
    const ctxInput = addSection.querySelector('input[aria-label="Context window"]');
    const outInput = addSection.querySelector('input[aria-label="Max output tokens"]');
    assert.equal(ctxInput.value, "32768");
    assert.equal(outInput.value, "8192");

    await typeInto(view, idInput, "qwen3.5:35b");
    await typeInto(view, ctxInput, "65536");
    await typeInto(view, outInput, "16384");
    await view.act(() => addSection.querySelector('[aria-label="Vision (image input)"]').click());
    await view.act(() => addSection.querySelector('[aria-label="Thinking / Reasoning"]').click());
    const form = addSection.querySelector("form");
    await view.act(() => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await settle(view);

    const post = calls.find(([method, url]) => method === "POST" && url === "/api/providers/ollama/models");
    assert.deepEqual(post, [
      "POST",
      "/api/providers/ollama/models",
      {
        id: "qwen3.5:35b",
        context_window: 65536,
        max_tokens: 16384,
        vision: true,
        input: ["text", "image"],
        reasoning: true,
      },
    ]);
    assert.equal(idInput.value, "", "clears model id after save");
    await view.unmount();
  });

  test("quick-edit dialog updates fetched local model capabilities and preserves non-image modalities", async () => {
    const calls = serveOllama();
    const { view } = await openDetail();

    await view.act(() => button(view.container, "Edit gemma4:12b").click());
    await settle(view);

    const dialog = document.querySelector('[data-model-capabilities-dialog="gemma4:12b"]');
    assert.ok(dialog, "opens the edit model capabilities dialog");
    const visionSwitch = dialog.querySelector('[aria-label="Vision (image input)"]');
    const reasoningSwitch = dialog.querySelector('[aria-label="Thinking / Reasoning"]');
    const ctxInput = dialog.querySelector('input[aria-label="Context window"]');
    const outInput = dialog.querySelector('input[aria-label="Max output tokens"]');

    assert.equal(visionSwitch.getAttribute("aria-checked"), "true");
    assert.equal(reasoningSwitch.getAttribute("aria-checked"), "false");
    assert.equal(ctxInput.value, "131072");
    assert.equal(outInput.value, "8192");

    // Disable Vision (keeping "audio"), enable Thinking, update context to 65536.
    await view.act(() => visionSwitch.click());
    await view.act(() => reasoningSwitch.click());
    await typeInto(view, ctxInput, "65536");
    const form = dialog.querySelector("#edit-model-capabilities-form");
    await view.act(() => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await settle(view);

    const post = calls.find(([method, url]) => method === "POST" && url === "/api/providers/ollama/models");
    assert.deepEqual(post, [
      "POST",
      "/api/providers/ollama/models",
      {
        id: "gemma4:12b",
        name: "Gemma 4 12B",
        context_window: 65536,
        max_tokens: 8192,
        vision: false,
        input: ["text", "audio"],
        reasoning: true,
      },
    ]);
    assert.equal(document.querySelector('[data-model-capabilities-dialog="gemma4:12b"]'), null, "closes dialog after save");
    await view.unmount();
  });

  test("rejects non-positive token limits with an alert", async () => {
    const calls = serveOllama();
    const { view } = await openDetail();
    const addSection = view.container.querySelector("[data-add-model-section]");
    await typeInto(view, addSection.querySelector('input[aria-label="Model id"]'), "bad-model");
    await typeInto(view, addSection.querySelector('input[aria-label="Context window"]'), "0");
    const form = addSection.querySelector("form");
    await view.act(() => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await settle(view);

    assert.match(addSection.querySelector('[role="alert"]').textContent, /positive integers/i);
    assert.equal(calls.some(([method, url]) => method === "POST" && url.endsWith("/models")), false);
    await view.unmount();
  });
});

describe("local server autostart and launch command section", () => {
  test("reads /config, shows Running badge and default placeholder, toggles autostart, and saves launch command", async () => {
    const calls = serveOllama();
    const { view } = await openDetail();
    const section = view.container.querySelector("[data-local-server-section]");
    assert.ok(section, "renders Local server section for local providers");

    assert.equal(section.querySelector('[data-server-running="true"]').textContent, "Running");
    const toggle = section.querySelector('[aria-label="Auto-start when needed"]');
    assert.equal(toggle.getAttribute("aria-checked"), "false");

    const commandInput = section.querySelector('input[aria-label="Launch command"]');
    assert.equal(commandInput.getAttribute("placeholder"), "ollama serve");
    assert.match(section.textContent, /Leave blank to use the built-in default: ollama serve/);

    await view.act(() => toggle.click());
    await settle(view);
    assert.deepEqual(
      calls.find(([method, url]) => method === "POST" && url === "/api/providers/ollama/config"),
      ["POST", "/api/providers/ollama/config", { server_autostart: true }],
    );
    assert.equal(toggle.getAttribute("aria-checked"), "true");

    await typeInto(view, commandInput, "ollama serve --host 127.0.0.1");
    await view.act(() => button(section, "Save").click());
    await settle(view);

    const configPosts = calls.filter(([method, url]) => method === "POST" && url === "/api/providers/ollama/config");
    assert.deepEqual(configPosts.at(-1), [
      "POST",
      "/api/providers/ollama/config",
      { server_command: "ollama serve --host 127.0.0.1" },
    ]);
    assert.equal(section.querySelector('[role="status"]').textContent, "Saved");

    // Clearing the command restores the built-in default.
    await typeInto(view, commandInput, "");
    await view.act(() => button(section, "Save").click());
    await settle(view);
    const allConfigPosts = calls.filter(([method, url]) => method === "POST" && url === "/api/providers/ollama/config");
    assert.deepEqual(allConfigPosts.at(-1), [
      "POST",
      "/api/providers/ollama/config",
      { server_command: "" },
    ]);
    await view.unmount();
  });

  test("disables auto-start and explains loopback requirement when server_loopback is false", async () => {
    serveOllama({
      "GET /api/providers/ollama/config": {
        ...OLLAMA_CONFIG,
        base_url: "http://192.168.1.50:11434/v1",
        server_loopback: false,
        server_running: false,
      },
    });
    const { view } = await openDetail();
    const section = view.container.querySelector("[data-local-server-section]");
    const toggle = section.querySelector('[aria-label="Auto-start when needed"]');
    assert.equal(toggle.disabled, true);
    assert.equal(section.querySelector('[data-server-running="false"]').textContent, "Not running");
    assert.match(section.textContent, /loopback addresses/i);
    await view.unmount();
  });

  test("is omitted for non-local cloud providers", async () => {
    fakeFetch({
      "GET /api/providers/deepseek/models": { models: [] },
      "GET /api/providers/deepseek/usage": EMPTY_USAGE,
      "GET /api/providers/deepseek/credentials": credentialList("deepseek", []),
    });
    const { view } = await openDetail({
      id: "deepseek",
      label: "DeepSeek",
      enabled: true,
      kind: "api",
      api_key_env: "DEEPSEEK_API_KEY",
      base_url: "https://api.deepseek.com",
    }, STATES.balance);
    assert.equal(view.container.querySelector("[data-local-server-section]"), null);
    await view.unmount();
  });
});
