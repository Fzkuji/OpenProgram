import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";
import { button, credential, fakeFetch, settle, UI_STUBS } from "../../_support/provider-fixtures.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n }, replace: {
  ...UI_STUBS,
  "/components/ui/select.tsx": `import { createElement as h } from 'react';
    export const SimpleSelect = ({ value, options, onValueChange, 'aria-label': label }) =>
      h('div', { 'aria-label': label }, options.map(o => h('button', { key:o.value, 'aria-pressed': value === o.value,
        onClick: () => onValueChange(o.value) }, o.label)));`,
} });
installDom();
const { createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { default: ModelUpstream } = await import("../../../components/settings/providers/detail/model-upstream.tsx");
const { default: AccountEditor } = await import("../../../components/settings/providers/detail/account-assignments.tsx");
const { BuiltinServers } = await import("../../../components/mcp/builtin-servers.tsx");

async function mount(t, element) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const view = await render(h(QueryClientProvider, { client }, element));
  t.after(async () => { await view.unmount(); client.clear(); });
  await settle(view);
  return view;
}

test("restore an OpenRouter model's default while upstream discovery is offline", async (t) => {
  const model = "relay/vendor/model";
  const calls = fakeFetch({
    "GET /api/gateway/model-upstreams": { upstreams: { relay: { "vendor/model": "upstream" } } },
    "GET /api/gateway/model-upstreams/endpoints": { status: 503, body: { error: "offline" } },
    "PUT /api/gateway/model-upstreams": { upstreams: {} },
  });
  let closed = false;
  const v = await mount(t, h(ModelUpstream, { model, onClose: () => { closed = true; } }));
  assert.equal(button(v.container, "upstream").getAttribute("aria-pressed"), "true");
  await v.act(() => button(v.container, "OpenRouter default").click());
  await v.act(() => button(v.container, "Save").click());
  assert.deepEqual(calls.at(-1), ["PUT", "/api/gateway/model-upstreams", { model, upstream: "" }]);
  assert.ok(closed);
});

test("account selection is staged and removing a pin affects only its agent", async (t) => {
  const calls = fakeFetch({
    "GET /api/harnesses/models": { harnesses: [{ id: "codex", label: "Codex App", gateway: true }, { id: "codex_cli", label: "Codex CLI", gateway: true }] },
    "GET /api/gateway/agent-accounts": { agents: { codex: "work", codex_cli: "other" } },
    "PUT /api/gateway/agent-accounts": { agents: { codex_cli: "other" } },
  });
  const v = await mount(t, h(AccountEditor, { provider: "relay", rows: [credential("work", { label: "Work" }), credential("other", { label: "Other" })] }));
  const codex = v.container.querySelector('[aria-label="Codex App"]');
  await v.act(() => button(codex, "All accounts").click());
  assert.ok(!calls.some(([method]) => method === "PUT"));
  await v.act(() => button(v.container, "Save").click());
  const cli = v.container.querySelector('[aria-label="Codex CLI"]');
  assert.equal(button(cli, "Other").getAttribute("aria-pressed"), "true");
  assert.deepEqual(calls.at(-1), ["PUT", "/api/gateway/agent-accounts", { provider: "relay", agent: "codex", account: "" }]);
});

test("the MCP server switch changes only that server for the selected client", async (t) => {
  const given = { codex: false, codex_cli: false };
  const calls = fakeFetch({
    "GET /api/harnesses/builtin-mcp": () => ({ agents: Object.entries(given).map(([id, checked]) => ({
      id, label: id === "codex" ? "Codex App" : "Codex CLI", servers: [{ name: "memory", title: "Memory", given: checked }],
    })) }),
    "PATCH /api/harnesses/codex_cli/mcp-servers": (body) => { given.codex_cli = body.given; return {}; },
  });
  const v = await mount(t, h(BuiltinServers, { filter: "" }));
  await v.act(() => button(v.container, "OpenProgram built-in servers").click());
  await settle(v);
  const toggle = (client) => v.container.querySelector(`[aria-label="Memory · Codex ${client}"]`);
  await v.act(() => toggle("CLI").click());
  await settle(v);
  assert.deepEqual(calls.find(([method]) => method === "PATCH"), ["PATCH", "/api/harnesses/codex_cli/mcp-servers", { server: "memory", given: true }]);
  assert.equal(toggle("CLI").getAttribute("aria-checked"), "true");
  assert.equal(toggle("App").getAttribute("aria-checked"), "false");
});
