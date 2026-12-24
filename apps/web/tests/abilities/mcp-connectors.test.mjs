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
const { reasonText } = await import("../../components/mcp/mcp-words.ts");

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
const google = (name, title) => ({
  name, title, icon: "mail", type: "http", url: `https://${name}.example/mcp`,
  description: { en: `${title} data.`, zh: `${title} 数据。` },
  auth: { kind: "oauth", scope: `${name}.read`, redirect_port: 18190 },
  client: {
    maker: "google", page: "https://console.example/clients", secret: "required",
    redirect_address: "http://127.0.0.1:18190/callback", steps: [{ en: "Create a client.", zh: "创建客户端。" }],
  },
});
const GMAIL = google("gmail", "Gmail");
const DRIVE = google("google-drive", "Google Drive");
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
const type = (view, input, value) => view.act(() => {
  input.type ||= "text"; // linkedom has no default type, and React only treats text inputs as changing.
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value").set.call(input, value);
  input.dispatchEvent(new window.Event("input", { bubbles: true }));
});
const submit = async (view) => {
  await view.act(() => { view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })); });
  await flush(view);
};
const flush = (view) => view.act(async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve(); });

let view;
afterEach(async () => { await view?.unmount(); view = null; });

const element = (props = {}) => createElement(ConnectorsSection, {
  connectors: [NOTION], servers: [], query: "", onChanged: async () => {}, onOpen: () => {}, ...props,
});

test("the reasons of the Worker are said in Chinese too, and an unknown one stays as it is", () => {
  const zh = (_en, chinese) => chinese;
  assert.equal(reasonText(zh, "the sign-in was refused"), "登录被拒绝");
  assert.equal(reasonText(zh, "the sign-in was not accepted (invalid_code)"), "登录未被接受（invalid_code）");
  assert.equal(reasonText(zh, "server 'notion' was changed or removed while it connected"), "连接过程中，服务器 notion 被更改或移除");
  assert.equal(reasonText(zh, "HTTP 503 Service Unavailable"), "HTTP 503 Service Unavailable");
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

  test("Cancel asks the Worker to stop waiting, and the late answer shows nothing", async () => {
    const pending = deferred();
    serve((url) => (url.endsWith("/auth/cancel") ? Promise.resolve({ removed: "notion" }) : pending.promise));
    view = await render(element());
    await click(view, button(view.container, "Connect"));
    await click(view, button(view.container, "Cancel"));
    await flush(view);
    assert.deepEqual(requests.at(-1).slice(0, 2), ["POST", "/api/mcp/servers/notion/auth/cancel"]);
    pending.reject(new Error("server was removed while it connected"));
    await flush(view);
    assert.equal(view.container.querySelector('[role="alert"]'), null);
    assert.deepEqual(buttons(view.container), ["Connect"]);
  });

  test("a sign-in that waits while the page is loaded again is shown and can be cancelled", async () => {
    serve(() => Promise.resolve({}));
    const waiting = server({ ready: false, sign_in_url: "https://mcp.notion.com/authorize", auth: { kind: "oauth" } });
    view = await render(element({ servers: [waiting] }));
    assert.deepEqual(buttons(view.container), ["Signing in on another device?", "Cancel"]);
    await click(view, button(view.container, "Cancel"));
    await flush(view);
    assert.deepEqual(requests.map((request) => request.slice(0, 2)), [["POST", "/api/mcp/servers/notion/auth/cancel"]]);
  });

  test("the address another device ended on finishes the sign-in, and a wrong one says why", async () => {
    const sentence = "this address belongs to another sign-in";
    serve(() => Promise.reject(new Error(sentence)));
    const page = "https://mcp.notion.com/authorize?redirect_uri=http%3A%2F%2F127.0.0.1%3A5%2Fcallback";
    view = await render(element({ servers: [server({ ready: false, sign_in_url: page })] }));
    await click(view, button(view.container, "Signing in on another device?"));
    assert.match(view.container.textContent, /http:\/\/127\.0\.0\.1:5\/callback/);
    assert.equal(button(view.container, "Finish sign-in").disabled, true);
    const address = "http://127.0.0.1:5/callback?code=c&state=s";
    await type(view, view.container.querySelector("input"), ` ${address}`);
    await submit(view);
    assert.deepEqual(requests, [["POST", "/api/mcp/servers/notion/auth/callback", { address }]]);
    assert.equal(view.container.querySelector('[role="alert"]').textContent, sentence);
    serve(() => Promise.resolve({ accepted: true }));
    await submit(view);
    assert.equal(view.container.querySelector("input"), null, "the dialog closes");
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

  test("a service that needs an own client says where it is made and takes its ID and secret", async () => {
    serve(() => Promise.resolve(server({ name: "gmail", url: GMAIL.url })));
    view = await render(element({ connectors: [GMAIL, DRIVE] }));
    await click(view, button(view.container, "Connect"));
    assert.equal(requests.length, 0);
    assert.match(view.container.textContent, /Create a client\..*http:\/\/127\.0\.0\.1:18190\/callback/);
    assert.equal(view.container.querySelector("form a").getAttribute("href"), GMAIL.client.page);
    const [id, secret] = view.container.querySelectorAll("form input");
    await type(view, id, " cid ");
    await submit(view);
    assert.equal(requests.length, 0, "the secret is needed");
    await type(view, secret, "sec");
    await submit(view);
    assert.deepEqual(requests, [["POST", "/api/mcp/servers", {
      name: "gmail", type: "http", url: GMAIL.url, auth: { ...GMAIL.auth, client_id: "cid", client_secret: "sec" } }]]);
  });

  test("a client entered for one service of a maker is offered for the next, without its secret", async () => {
    const gmail = server({ name: "mail", url: GMAIL.url, auth: { kind: "oauth", client_id: "cid", has_client_secret: true } });
    serve(() => Promise.resolve(server({ name: "google-drive", url: DRIVE.url })));
    view = await render(element({ connectors: [GMAIL, DRIVE], servers: [gmail] }));
    await click(view, button(view.container, "Connect"));
    assert.match(view.container.textContent, /registered for Gmail works here too/);
    await click(view, button(view.container, "Use it"));
    assert.deepEqual(requests[0][2].auth, { ...DRIVE.auth, client_of: "mail" });
  });

  test("a refused client is asked for again, and any other failure is tried again with it", async () => {
    serve(() => Promise.resolve(server()));
    const failed = (error_detail) => server({ name: "gmail", url: GMAIL.url, ready: false, error: "x", error_kind: "needs_reauth",
      error_detail, auth: { kind: "oauth", client_id: "cid", has_client_secret: true } });
    view = await render(element({ connectors: [GMAIL], servers: [failed("the client ID or client secret was not accepted")] }));
    await click(view, button(view.container, "Connect again"));
    assert.equal(view.container.querySelector("form input").value, "cid");
    await submit(view);
    assert.deepEqual(requests, [["PATCH", "/api/mcp/servers/gmail", { enabled: true, auth: { ...GMAIL.auth, client_id: "cid" } }]],
      "an unchanged client keeps its stored secret");
    await view.rerender(element({ connectors: [GMAIL], servers: [failed("the sign-in was refused")] }));
    await click(view, button(view.container, "Connect again"));
    assert.deepEqual(requests.at(-1).slice(0, 2), ["POST", "/api/mcp/servers/gmail/auth/reauth"]);
  });

  test("a service whose name another server has gets a free one, also for Cancel", async () => {
    serve((url) => (url.endsWith("/auth/cancel") ? Promise.resolve({ removed: "notion-2" }) : deferred().promise));
    view = await render(element({ servers: [server({ url: "https://other.example/mcp" })] }));
    await click(view, button(view.container, "Connect"));
    assert.equal(requests[0][2].name, "notion-2");
    await click(view, button(view.container, "Cancel"));
    await flush(view);
    assert.deepEqual(requests.at(-1).slice(0, 2), ["POST", "/api/mcp/servers/notion-2/auth/cancel"]);
  });

  test("two services can wait at once, and one that ends leaves the other waiting", async () => {
    const answers = { notion: deferred(), linear: deferred() };
    const LINEAR = { ...NOTION, name: "linear", title: "Linear", url: "https://mcp.linear.app/mcp" };
    serve((_url, init) => answers[JSON.parse(init.body).name].promise);
    view = await render(element({ connectors: [NOTION, LINEAR] }));
    await click(view, button(view.container, "Connect"));
    await click(view, button(view.container, "Connect"));
    assert.deepEqual(buttons(view.container), ["Cancel", "Cancel"]);
    answers.notion.reject(new Error("no answer"));
    await flush(view);
    assert.deepEqual(buttons(view.container), ["Connect", "Cancel"]);
    assert.equal(view.container.querySelector('[role="alert"]').textContent, "no answer");
  });

  test("the search looks in both languages", async () => {
    view = await render(element());
    await view.rerender(element({ query: "工作区" }));
    assert.match(view.container.textContent, /Notion/);
    await view.rerender(element({ query: "nothing" }));
    assert.equal(view.container.textContent, "");
  });
});
