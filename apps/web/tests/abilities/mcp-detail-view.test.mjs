// PROD-03: MCP DetailView renders DelayedLoading while loading, responsive
// Update available banner, metadata grid without Sep dots, break-all secret
// previews, and expandable tool input_schema rows via MotionDrawer.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/format-utils/toast": "export const showToast = () => {};",
    "@/lib/net/error-text": "export const errorDetailText = (v, fb) => (typeof v === 'string' ? v : fb);",
  },
  replace: {
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;",
    "/components/ui/delayed-skeleton.tsx": [
      "import { createElement as h } from 'react';",
      "export const DelayedLoading = ({ rows, compact }) => h('div', { 'data-slot': 'delayed-loading', 'data-rows': rows, 'data-compact': String(Boolean(compact)) });",
    ].join("\n"),
    "/components/ui/disclosure-motion.tsx": [
      "import { createElement as h } from 'react';",
      "export const MotionDrawer = ({ open, children }) => (open ? h('div', { 'data-slot': 'motion-drawer' }, children) : null);",
    ].join("\n"),
  },
});
installDom();

const { createElement: h } = await import("react");
const { DetailView, stateBadge } = await import("../../components/mcp/mcp-detail-view.tsx");

const settle = () => new Promise((resolve) => setTimeout(resolve, 15));

const baseServer = {
  name: "github-mcp",
  type: "http",
  enabled: true,
  timeout_seconds: 30,
  always_load: false,
  ready: true,
  error: null,
  tool_count: 1,
  tools: ["search_issues"],
  url: "https://mcp.example.com/github",
  source_catalog_url: "https://catalog.example.com/mcp.json",
  headers: {
    AUTHORIZATION: { has_value: true, masked: "Bearer ••••••••••••••••1234" },
  },
  auth: { kind: "bearer", authenticated: true, has_token: true, masked_token: "••••••••1234" },
};

afterEach(() => {
  document.body.innerHTML = "";
});

test("PROD-03: DetailView shows DelayedLoading when detail is null and responsive update banner when outdated", async () => {
  globalThis.fetch = async (url) => {
    if (String(url).includes("/api/mcp/catalog/diff")) {
      return new Response(JSON.stringify({ outdated: { "github-mcp": true } }), { status: 200 });
    }
    return new Response("{}", { status: 200 });
  };

  const view = await render(h(DetailView, { server: baseServer, detail: null, onChanged: () => {} }));
  await view.act(settle);

  assert.ok(view.container.querySelector('[data-slot="delayed-loading"]'), "shows DelayedLoading skeleton instead of bare text");
  assert.ok(view.container.textContent.includes("Update available"), "shows catalog update banner");
  const banner = [...view.container.querySelectorAll("div")].find((el) =>
    el.textContent.includes("Update available") && el.className.includes("sm:flex-row"),
  );
  assert.ok(banner, "Update available banner stacks cleanly on narrow viewports (flex-col sm:flex-row)");
  const secretRow = [...view.container.querySelectorAll("div")].find((el) =>
    el.textContent.includes("AUTHORIZATION: Bearer ••••••••••••••••1234") && el.className.includes("break-all"),
  );
  assert.ok(secretRow, "secret masks break cleanly inside dialog");
  await view.unmount();
});

test("PROD-03: ToolRow expands via MotionDrawer to display full description and formatted input_schema JSON", async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({ outdated: [] }), { status: 200 });

  const detail = {
    ...baseServer,
    tool_schemas: [
      {
        name: "search_issues",
        title: "Search Issues",
        description: "Search GitHub issues and pull requests across repositories with full query syntax support.",
        input_schema: {
          type: "object",
          properties: {
            query: { type: "string", description: "GitHub search query" },
            limit: { type: "integer" },
          },
          required: ["query"],
        },
      },
    ],
  };

  const view = await render(h(DetailView, { server: baseServer, detail, onChanged: () => {} }));
  await view.act(settle);

  const toggle = view.container.querySelector('button[aria-expanded]');
  assert.ok(toggle, "tool row renders an accessible expandable trigger button");
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  assert.ok(toggle.querySelector(".op-disclosure-chev"), "uses shared .op-disclosure-chev");
  assert.equal(view.container.querySelector('[data-slot="motion-drawer"]'), null, "collapsed before click");

  await view.act(() => toggle.click());
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  const drawer = view.container.querySelector('[data-slot="motion-drawer"]');
  assert.ok(drawer, "MotionDrawer opens on click");
  assert.ok(drawer.textContent.includes("Search GitHub issues and pull requests"), "shows full description");
  assert.ok(drawer.textContent.includes('"query"'), "shows formatted JSON input_schema");
  assert.ok(drawer.textContent.includes('"required"'), "shows schema required fields");
  await view.unmount();
});

test("a server that is not connected says why, and the call limit says whether it is the default", async () => {
  globalThis.fetch = async () => new Response("{}", { status: 200 });
  const show = async (server) => {
    const view = await render(h(DetailView, { server: { ...baseServer, ...server }, detail: null, onChanged() {} }));
    const text = view.container.textContent;
    await view.unmount();
    return text;
  };
  const broken = await show({ ready: false, error: "mcp_server_unavailable", error_kind: "transient",
    error_detail: "HTTP 503 Service Unavailable (https://mcp.example.com)", call_limit_seconds: 300, tool_timeout_seconds: null });
  assert.match(broken, /HTTP 503 Service Unavailable \(https:\/\/mcp\.example\.com\)/);
  assert.doesNotMatch(broken, /mcp_server_unavailable/);
  assert.match(broken, /Tool call timeout300sdefault/);
  assert.match(await show({ call_limit_seconds: 900, tool_timeout_seconds: 900 }), /Tool call timeout900s(?!default)/);
  assert.doesNotMatch(await show({ ready: false, enabled: false, error: "disabled" }), /Error|failed/);
});

test("a server in standby is neither starting nor failed, and a local one says when it runs", async () => {
  assert.equal(stateBadge({ ...baseServer, ready: false, standby: true }).label, "standby");
  assert.equal(stateBadge({ ...baseServer, ready: false }).label, "starting");
  globalThis.fetch = async () => new Response("{}", { status: 200 });
  for (const [keepRunning, said] of [[false, /Runningwhen used/], [true, /Runningalways/]]) {
    const server = { ...baseServer, type: "local", command: ["uvx", "files"], keep_running: keepRunning };
    const view = await render(h(DetailView, { server, detail: null, onChanged() {} }));
    assert.match(view.container.textContent, said);
    await view.unmount();
  }
});

test("a waiting sign-in shows its page and can be cancelled, also after the page was loaded again", async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({ outdated: {} }), { status: 200 });
  let cancelled = 0;
  const server = { ...baseServer, ready: false, sign_in_url: "https://auth.example.com/authorize" };
  const view = await render(h(DetailView, { server, detail: server, onChanged() {}, onCancel() { cancelled += 1; } }));
  assert.ok(view.container.querySelector('a[href="https://auth.example.com/authorize"]'));
  const cancel = [...view.container.querySelectorAll("button")].find((node) => node.textContent.trim() === "Cancel");
  await view.act(() => { cancel.dispatchEvent(new window.Event("click", { bubbles: true })); });
  assert.equal(cancelled, 1);
  await view.rerender(h(DetailView, { server: baseServer, detail: baseServer, onChanged() {}, onCancel() {} }));
  assert.doesNotMatch(view.container.textContent, /Waiting for your sign-in/);
  await view.unmount();
});

test("a local server says when it stops", async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({ outdated: {} }), { status: 200 });
  const local = { ...baseServer, type: "local", url: undefined, command: ["npx", "x"], auth: undefined, headers: undefined, keep_running: false, idle_limit_minutes: 5 };
  const view = await render(h(DetailView, { server: local, detail: local, onChanged() {} }));
  assert.match(view.container.textContent, /stops after 5 min without use/);
  await view.unmount();
});

test("a server of one project says so, and where it starts", async () => {
  globalThis.fetch = async () => new Response("{}", { status: 200 });
  const server = { ...baseServer, type: "local", command: ["uvx", "files"], projects: [{ id: "p1", name: "api", path: "/work/api" }], cwd: "/work/api" };
  const view = await render(h(DetailView, { server, detail: null, onChanged() {} }));
  assert.match(view.container.textContent, /Only inapi.*Starts in\/work\/api/);
  await view.unmount();
});

test("another account: the present status stays after a refused sign-in, and nothing is connected a second time", async () => {
  const connected = { ...baseServer, source_catalog_url: null, auth: { kind: "oauth", authenticated: true } };
  const answer = { ...connected, sign_in_error: "the sign-in was refused" };
  const asked = [], changed = [];
  globalThis.fetch = async (url, init) => { asked.push([init?.method, String(url)]); return new Response(JSON.stringify(answer)); };
  const view = await render(h(DetailView, { server: connected, detail: null, onChanged: (server) => changed.push(server) }));
  const button = [...view.container.querySelectorAll("button")].find((node) => node.textContent === "Sign in again");
  await view.act(async () => { button.dispatchEvent(new window.Event("click", { bubbles: true })); await settle(); });
  assert.deepEqual(asked, [["POST", "/api/mcp/servers/github-mcp/auth/reauth"]]);
  assert.deepEqual(changed, [answer]);
  await view.unmount();
});

test("a server that needs a client of the user's own names the place to enter it instead of another sign-in", async () => {
  globalThis.fetch = async () => new Response("{}");
  const reason = "the server registers no clients by itself: enter a client ID registered with its maker";
  const server = { ...baseServer, source_catalog_url: null, ready: false, error: "x", error_kind: "needs_reauth", error_detail: reason };
  const view = await render(h(DetailView, { server, detail: null, onChanged: () => {} }));
  assert.match(view.container.textContent, /Another OAuth client is needed.*registers no clients.*under Edit/);
  assert.equal([...view.container.querySelectorAll("button")].some((node) => /authenticate/.test(node.textContent)), false);
  await view.unmount();
});
