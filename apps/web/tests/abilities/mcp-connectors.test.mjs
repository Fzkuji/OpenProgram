import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/fetch-client": "export const jsonFetch = (...args) => globalThis.__jsonFetch(...args);",
  },
  replace: {
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
    "/components/ui/dialog.tsx": [
      "export const Dialog = ({ open, children }) => open ? children : null;",
      "export const DialogContent = ({ children }) => children;",
      "export const DialogHeader = DialogContent;",
      "export const DialogTitle = DialogContent;",
      "export const DialogDescription = DialogContent;",
      "export const DialogFooter = DialogContent;",
    ].join("\n"),
  },
});
installDom();

const { createElement } = await import("react");
const { ConnectorsSection, connectRequest, connectorServer } =
  await import("../../components/mcp/connectors-section.tsx");

const NOTION = {
  name: "notion", title: "Notion", icon: "notes", type: "http", url: "https://mcp.notion.com/mcp",
  description: { en: "Pages of your workspace.", zh: "工作区中的页面。" },
  auth: { kind: "oauth", client_name: "OpenProgram" },
};
const GITHUB = {
  name: "github", title: "GitHub", icon: "code", type: "http", url: "https://api.githubcopilot.com/mcp/",
  description: { en: "Repositories and issues.", zh: "代码仓库和议题。" }, auth: { kind: "bearer" },
  token_page: "https://github.com/settings/personal-access-tokens/new",
  token_help: { en: "Create a token.", zh: "创建令牌。" },
};
const server = (over = {}) => ({
  name: "notion", type: "http", url: NOTION.url, enabled: true, ready: true, error: null, tools: [], tool_count: 1,
  auth: { kind: "oauth", authenticated: true }, ...over,
});

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

let requests = [];
function serve(answer) {
  requests = [];
  globalThis.__jsonFetch = (url, init = {}) => {
    requests.push([init.method ?? "GET", url, init.body ? JSON.parse(init.body) : undefined]);
    return answer(url, init);
  };
}

const buttons = (container) => [...container.querySelectorAll("button")].map((node) => node.textContent.trim());
const button = (container, label) => [...container.querySelectorAll("button")].find((node) => node.textContent.trim() === label);
const click = (view, node) => view.act(() => { node.dispatchEvent(new window.Event("click", { bubbles: true })); });
const flush = (view) => view.act(async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve(); });

let view;
afterEach(async () => { await view?.unmount(); view = null; });

const element = (props = {}) => createElement(ConnectorsSection, {
  connectors: [NOTION], servers: [], query: "", onChanged: async () => {}, onOpen: () => {}, ...props,
});

describe("services with a Connect button", () => {
  test("a service is known by its address, and each state has its request", () => {
    const own = server({ name: "my-notion", url: `${NOTION.url}/` });
    assert.equal(connectorServer(NOTION, [own]), own);
    assert.equal(connectorServer(NOTION, [server({ url: "https://other.example/mcp" })]), undefined);
    const paths = [
      server({ enabled: false }),
      server({ ready: false, error: "x", error_kind: "needs_reauth" }),
      server({ ready: false, error: "x", error_kind: "transient" }),
    ].map((state) => connectRequest(NOTION, state)[0]);
    assert.deepEqual(paths, [
      "/api/mcp/servers/notion/enable", "/api/mcp/servers/notion/auth/reauth", "/api/mcp/servers/notion/restart",
    ]);
  });

  test("Connect adds the server, shows the sign-in page's link while it waits, then the list is read again", async () => {
    const pending = deferred();
    let changed = 0;
    serve(() => pending.promise);
    const onChanged = async () => { changed += 1; };
    view = await render(element({ onChanged }));
    await click(view, button(view.container, "Connect"));
    assert.deepEqual(requests, [["POST", "/api/mcp/servers",
      { name: "notion", type: "http", url: NOTION.url, auth: NOTION.auth }]]);
    assert.deepEqual(buttons(view.container), ["Cancel"]);

    const waiting = server({ ready: false, sign_in_url: "https://mcp.notion.com/authorize", auth: { kind: "oauth", authenticated: false } });
    await view.rerender(element({ onChanged, servers: [waiting] }));
    assert.equal(view.container.querySelector("a").getAttribute("href"), "https://mcp.notion.com/authorize");

    pending.resolve(server());
    await flush(view);
    await view.rerender(element({ onChanged, servers: [server()] }));
    assert.equal(changed, 1);
    assert.match(view.container.textContent, /Connected/);
    assert.deepEqual(buttons(view.container), ["Details"]);
  });

  test("Cancel removes a service nobody signed in to, and the late answer shows nothing", async () => {
    const pending = deferred();
    serve((url, init) => (init.method === "POST" ? pending.promise : Promise.resolve({})));
    view = await render(element());
    await click(view, button(view.container, "Connect"));
    await click(view, button(view.container, "Cancel"));
    await flush(view);
    assert.deepEqual(requests.at(-1).slice(0, 2), ["DELETE", "/api/mcp/servers/notion"]);
    pending.reject(new Error("server was removed while it connected"));
    await flush(view);
    assert.equal(view.container.querySelector('[role="alert"]'), null);
    assert.deepEqual(buttons(view.container), ["Connect"]);
  });

  test("Cancel of a new sign-in switches a configured service off and keeps its configuration", async () => {
    const pending = deferred();
    serve((url) => (url.endsWith("/auth/reauth") ? pending.promise : Promise.resolve({})));
    const expired = server({ ready: false, error: "mcp_server_unavailable", error_kind: "needs_reauth",
      error_detail: "a sign-in in the browser is needed" });
    view = await render(element({ servers: [expired] }));
    await click(view, button(view.container, "Connect again"));
    // The Worker has forgotten the old sign-in and waits for the new one.
    await view.rerender(element({ servers: [server({ ready: false, auth: { kind: "oauth", authenticated: false } })] }));
    await click(view, button(view.container, "Cancel"));
    await flush(view);
    assert.deepEqual(requests.map((request) => request.slice(0, 2)), [
      ["POST", "/api/mcp/servers/notion/auth/reauth"], ["POST", "/api/mcp/servers/notion/disable"],
    ]);
  });

  test("a failed connection says why and can be tried again", async () => {
    const failed = server({ ready: false, error: "mcp_server_unavailable", error_kind: "needs_reauth", error_detail: "the sign-in was refused" });
    serve(() => Promise.resolve(failed));
    view = await render(element());
    await click(view, button(view.container, "Connect"));
    await flush(view);
    await view.rerender(element({ servers: [failed] }));
    assert.equal(view.container.querySelector('[role="alert"]').textContent, "the sign-in was refused");
    assert.deepEqual(buttons(view.container), ["Connect again"]);
  });

  test("a service that takes a token asks for it first and links to where it is made", async () => {
    serve(() => Promise.resolve(server({ name: "github", url: GITHUB.url })));
    view = await render(element({ connectors: [GITHUB] }));
    await click(view, button(view.container, "Connect"));
    assert.equal(requests.length, 0);
    assert.equal(view.container.querySelector("a").getAttribute("href"), GITHUB.token_page);
    assert.match(view.container.textContent, /Create a token\./);
    assert.deepEqual(connectRequest(GITHUB, undefined, "abc").map((part) => part.body ?? part), [
      "/api/mcp/servers",
      JSON.stringify({ name: "github", type: "http", url: GITHUB.url, auth: { kind: "bearer", token: "abc" } }),
    ]);
  });

  test("a name taken by another server is said, and the search looks in both languages", async () => {
    view = await render(element({ servers: [server({ url: "https://other.example/mcp" })] }));
    assert.match(view.container.textContent, /Another server is named notion/);
    assert.equal(button(view.container, "Connect").disabled, true);
    await view.rerender(element({ query: "工作区" }));
    assert.match(view.container.textContent, /Notion/);
    await view.rerender(element({ query: "nothing" }));
    assert.equal(view.container.textContent, "");
  });
});
