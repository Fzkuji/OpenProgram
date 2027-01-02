import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";
import { UI_STUBS, fakeFetch, settle, button, typeInto } from "../../_support/provider-fixtures.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n }, replace: {
  ...UI_STUBS,
  "/components/settings/providers/detail/credentials-section.tsx": "export const CredentialsSection = () => null;",
  "/components/settings/providers/detail/usage-panel.tsx": "export const UsagePanel = () => null;",
  "/components/settings/providers/auth/base-url.tsx": "export const BaseUrl = () => null;",
  "/components/settings/providers/model-list.tsx": "export const ModelList = () => null;",
} });
installDom();
const { createElement: h } = await import("react");
const { Detail } = await import("../../../components/settings/providers/detail.tsx");
const { invalidateAllSettings } = await import("../../../lib/prefs/settings-cache.ts");

const studio = { id: "studio", label: "Studio", enabled: true, custom: true, kind: "api", base_url: "https://studio.example", remote_openprogram: true };
const remoteUrl = "/api/providers/studio/remote";
const status = {
  ok: true, id: "studio", name: "Studio", addresses: [studio.base_url, "https://studio-vpn.example"],
  reached: "https://studio-vpn.example", self: false, keep_self: false, mcp: false, mcp_server: "",
  library: false, library_note: "", connect_agents: false, following: true, quotas: [],
};
const element = (provider) => h(Detail, { provider, onChanged() {}, onToggle() {} });

async function mount(t, provider, routes = {}) {
  const calls = fakeFetch({
    ["GET " + remoteUrl]: status,
    ...Object.fromEntries(["studio", "office", "generic"].flatMap((id) => [
      ["GET /api/providers/" + id + "/models", { models: [] }],
      ["GET /api/providers/" + id + "/usage", { models: [] }],
    ])),
    ...routes,
  });
  const view = await render(element(provider));
  t.after(async () => { await view.unmount(); invalidateAllSettings(); });
  await settle(view);
  return { view, calls };
}

test("an existing OpenProgram provider loads its own sharing settings", async (t) => {
  const { calls } = await mount(t, studio);
  assert.equal(calls.filter(([method, url]) => method === "GET" && url === remoteUrl).length, 1);
});

test("an ordinary custom provider never probes for remote sharing", async (t) => {
  const { calls } = await mount(t, { ...studio, id: "generic", remote_openprogram: undefined });
  assert.equal(calls.some(([, url]) => url.endsWith("/remote")), false);
});

function statefulRoutes(initial = status) {
  let saved = { ...initial };
  return {
    ["GET " + remoteUrl]: () => saved,
    ["PUT " + remoteUrl]: (patch) => {
      saved = { ...saved, ...patch };
      if (patch.addresses) saved.addresses = [studio.base_url, ...patch.addresses];
      return saved;
    },
  };
}

async function click(view, label) {
  const control = button(view.container, label);
  assert.ok(control, `missing control: ${label}`);
  await view.act(() => control.click());
  await settle(view);
}

const puts = (calls) => calls.filter(([method, url]) => method === "PUT" && url === remoteUrl).map(([, , body]) => body);

test("each sharing switch saves one setting and enabled skills can sync", async (t) => {
  const { calls, view } = await mount(t, studio, {
    ...statefulRoutes(),
    ["POST " + remoteUrl + "/library"]: { ok: true },
  });
  assert.equal(button(view.container, "Sync Library").disabled, true);
  for (const label of ["Skills", "Agents", "MCP servers"]) {
    await click(view, label);
    assert.equal(button(view.container, label).getAttribute("aria-checked"), "true");
  }
  assert.deepEqual(puts(calls), [{ library: true }, { connect_agents: true }, { mcp: true }]);
  assert.equal(button(view.container, "Sync Library").disabled, false);
  await click(view, "Sync Library");
  assert.ok(calls.some(([method, url]) => method === "POST" && url === remoteUrl + "/library"));
  assert.equal(button(view.container, "Connect anyway"), undefined);
});

test("a failed save keeps the confirmed setting and lets the user retry", async (t) => {
  let attempts = 0;
  const { view, calls } = await mount(t, studio, {
    ["PUT " + remoteUrl]: () => ++attempts === 1
      ? { status: 400, body: { error: "Remote setup failed" } }
      : { ...status, mcp: true },
  });
  await click(view, "MCP servers");
  assert.equal(button(view.container, "MCP servers").getAttribute("aria-checked"), "false");
  assert.match(view.container.textContent, /Remote setup failed/);
  await click(view, "MCP servers");
  assert.equal(button(view.container, "MCP servers").getAttribute("aria-checked"), "true");
  assert.doesNotMatch(view.container.textContent, /Remote setup failed/);
  assert.deepEqual(puts(calls), [{ mcp: true }, { mcp: true }]);
});

test("backup address edits send ordered alternates without the primary address", async (t) => {
  const { view, calls } = await mount(t, studio, statefulRoutes());
  const endpoint = view.container.querySelector('[aria-label="Endpoint"]');
  assert.equal(button(endpoint, "Manage").getAttribute("aria-expanded"), "false");
  await click(view, "Manage");
  assert.equal(button(endpoint, "Hide").getAttribute("aria-expanded"), "true");
  const draft = endpoint.querySelector('input[aria-label="Backup address"]');
  const vpn = status.addresses[1];
  const extra = "https://studio-lan.example";
  assert.ok(endpoint.textContent.includes(vpn));
  assert.equal(button(endpoint, "Remove backup address " + studio.base_url), undefined);
  await typeInto(view, draft, extra);
  await click(view, "Hide");
  assert.equal(endpoint.querySelector('input[aria-label="Backup address"]'), null);
  await click(view, "Manage");
  assert.equal(endpoint.querySelector('input[aria-label="Backup address"]').value, extra);
  await click(view, "Add address");
  assert.ok(button(endpoint, "Remove backup address " + extra));
  await click(view, "Remove backup address " + vpn);
  assert.deepEqual(puts(calls), [{ addresses: [vpn, extra] }, { addresses: [extra] }]);
  assert.equal(button(endpoint, "Remove backup address " + vpn), undefined);
});

test("the eight-backup limit also applies when submitting with Enter", async (t) => {
  const addresses = [studio.base_url, ...Array.from({ length: 8 }, (_, i) => `https://studio-${i}.example`)];
  const { view, calls } = await mount(t, studio, statefulRoutes({ ...status, addresses }));
  await click(view, "Manage");
  const draft = view.container.querySelector('input[aria-label="Backup address"]');
  if (draft && !draft.disabled) {
    await typeInto(view, draft, "https://studio-extra.example");
    assert.equal(button(view.container, "Add address").disabled, true);
    const enter = new Event("keydown", { bubbles: true });
    Object.assign(enter, { key: "Enter" });
    await view.act(() => draft.dispatchEvent(enter));
  }
  assert.deepEqual(puts(calls), []);
});

test("refresh replaces the visible remote quotas", async (t) => {
  const oldCard = { provider: "studio/old", label: "Studio / Old account", limits: [] };
  const newCard = { provider: "studio/new", label: "Studio / New account", limits: [], error: "Quota unavailable", read_error: "Remote is offline" };
  const { view, calls } = await mount(t, studio, {
    ["GET " + remoteUrl]: { ...status, quotas: [oldCard] },
    ["POST " + remoteUrl + "/quotas/refresh"]: { quotas: [newCard] },
  });
  assert.ok(view.container.textContent.includes(oldCard.label));
  await click(view, "Refresh remote quotas");
  assert.ok(calls.some(([method, url]) => method === "POST" && url === remoteUrl + "/quotas/refresh"));
  assert.ok(view.container.textContent.includes(newCard.label));
  assert.ok(view.container.textContent.includes(newCard.error));
  assert.ok(view.container.textContent.includes(newCard.read_error));
  assert.equal(view.container.textContent.includes(oldCard.label), false);
});

test("a self connection offers a reversible explicit override", async (t) => {
  const { view, calls } = await mount(t, studio, statefulRoutes({ ...status, self: true }));
  await click(view, "Connect anyway");
  await click(view, "Connect this computer");
  assert.deepEqual(puts(calls), [{ keep_self: true }, { keep_self: false }]);
  assert.ok(button(view.container, "Connect anyway"));
});

test("switching providers drops address drafts and ignores late writes from the previous provider", async (t) => {
  let complete;
  const pending = new Promise((resolve) => { complete = resolve; });
  const office = { ...studio, id: "office", label: "Office", base_url: "https://office.example" };
  const { view } = await mount(t, studio, {
    ["PUT " + remoteUrl]: () => pending,
    "GET /api/providers/office/remote": { ...status, id: "office", addresses: [office.base_url] },
  });
  const editor = () => view.container.querySelector('input[aria-label="Backup address"]');
  await click(view, "Manage");
  await typeInto(view, editor(), "https://draft.studio.example");
  await click(view, "Skills");
  await view.rerender(element(office));
  await settle(view);
  assert.equal(editor(), null);
  await click(view, "Manage");
  assert.equal(editor().value, "");
  await view.act(() => complete({ ...status, library: true }));
  await settle(view);
  assert.equal(button(view.container, "Skills").getAttribute("aria-checked"), "false");
  assert.equal(button(view.container, "Remove backup address " + status.addresses[1]), undefined);
});

test("model scope selector switches between Local only, Smart, and All", async (t) => {
  const { view, calls } = await mount(t, studio, statefulRoutes({ ...status, model_scope: "smart" }));
  const localBtn = button(view.container, "Local only");
  const allBtn = button(view.container, "All");
  assert.ok(localBtn && allBtn);
  await click(view, "Local only");
  await click(view, "All");
  assert.deepEqual(puts(calls), [{ model_scope: "local" }, { model_scope: "all" }]);
});
