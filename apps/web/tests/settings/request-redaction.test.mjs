// The secrets hidden from model providers: the chat's chip with what the model
// may see, and Settings → Model Services → Behavior → Hidden secrets.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

globalThis.boundChat = { sessionId: "chat", chatKey: "chat" };
globalThis.routes = [];
const SELECT = "import { createElement as h } from 'react'; export const SimpleSelect = ({ value, onValueChange, options, size, ...rest }) => h('select', { value, onChange: () => {}, 'data-value': value, ref: (node) => { if (node) node.pick = onValueChange; }, ...rest }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));";
installLoader({
  cssModules: "empty",
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/chat/top-bar/bound-chat.tsx": "export const useBoundChat = () => globalThis.boundChat;",
    "/components/project-commands/use-chat-folder.ts": "export const useChatFolder = () => ({ target: { session_id: 'chat' }, chat: 'chat', place: '' });",
    "/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({});",
    "/components/ui/popover.tsx": "const pass = ({ children }) => children; export { pass as Popover, pass as PopoverTrigger, pass as PopoverContent };",
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
    "/components/ui/select.tsx": SELECT,
    "/lib/nav/navigate.ts": "export const navigate = (path) => globalThis.routes.push(path);",
  },
});
installDom({ pathname: "/chat" });
const { createElement: h } = await import("react");
const { FolderChips } = await import("../../components/chat/composer/environment-row/folder-chips.tsx");
await import("../../components/chat/composer/environment-row/chips/hidden-secrets-chip.tsx"); // the chip itself, which the row loads when it is needed
const { folderFacts, renderFolder, settleFolder } = await import("../_support/chat-folder.mjs");
const { RequestRedactionSection } = await import("../../components/settings/sections/request-redaction-section.tsx");
const { hideFromProviders } = await import("../../lib/settings/hide-from-providers.ts");
const { canHide } = await import("../../lib/settings/can-hide.ts");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");
const { dispatchChanged } = await import("../../lib/net/ws/changes.ts");

const wait = () => new Promise((done) => setTimeout(done, 5));
const SECRET = { id: "3f9a1c2b", placeholder: "[[SECRET_3f9a1c2b]]", kind: "github", label: "GitHub token", label_zh: "GitHub 令牌",
  name: "GH_TOKEN", place: "tool_result", agent: "", agent_name: "", first: 1, last: 2, requests: 3, allowed: "", allowed_id: "" };
let sent, answer;
globalThis.fetch = async (url, init = {}) => {
  sent.push([init.method ?? "GET", String(url), init.body ? JSON.parse(init.body) : null]);
  const { status = 200, body } = answer(String(url), init);
  return String(url).startsWith("/api/chat-folder") ? folderFacts({ secrets: body }) : new Response(JSON.stringify(body), { status });
};
afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });
const button = (view, words) => [...view.container.querySelectorAll("button")].find((item) => item.textContent.includes(words));

test("a conversation in which nothing was hidden has no chip", async () => {
  sent = []; answer = () => ({ body: { enabled: true, secrets: [], project: { id: "", name: "" } } });
  const view = await renderFolder(h(FolderChips));
  assert.equal(view.container.querySelector("[data-hidden-secrets]"), null);
  // The first secret of the conversation shows it without a reload.
  answer = () => ({ body: { enabled: true, secrets: [SECRET], project: { id: "", name: "" } } });
  dispatchChanged("hidden_secrets", ["chat"]);
  await settleFolder(view);
  assert.equal(view.container.querySelector("[data-hidden-secrets]").dataset.hiddenSecrets, "1");
  await view.unmount();
});

test("the chip names what was hidden, lets the model see it and takes that back", async () => {
  sent = [];
  let allowed = "";
  answer = (_url, init) => {
    if (init.method === "POST") allowed = JSON.parse(init.body).allow;
    return { body: { enabled: true, secrets: [{ ...SECRET, allowed }], project: { id: "p1", name: "Shop" } } };
  };
  const view = await renderFolder(h(FolderChips));
  const row = view.container.querySelector('[data-secret="3f9a1c2b"]');
  assert.match(row.textContent, /GitHub token.*GH_TOKEN.*in a tool result/);
  const pick = () => view.container.querySelector("select");
  assert.deepEqual([...pick().options].map((o) => o.textContent), ["Hidden", "Show for one reply", "Show in Shop", "Always show"]);
  await view.act(async () => { pick().pick("once"); await wait(); });
  assert.deepEqual(sent.at(-1), ["POST", "/api/session/chat/hidden-secrets/3f9a1c2b", { allow: "once" }]);
  assert.match(view.container.querySelector("[data-hidden-secrets]").textContent, /Secrets shown/);
  await view.act(async () => { pick().pick(""); await wait(); });
  assert.equal(view.container.querySelector("[data-hidden-secrets]").dataset.hiddenSecrets, "1");
  button(view, "Redaction settings").click();
  assert.deepEqual(globalThis.routes, ["/settings/providers?show=behavior#request-redaction"]);
  await view.unmount();
});

test("a conversation without a project offers none, and a failure is said", async () => {
  sent = [];
  answer = (_url, init) => init.method === "POST" ? { status: 404, body: { error: "gone", code: "not_found" } }
    : { body: { enabled: true, secrets: [SECRET], project: { id: "", name: "" } } };
  const view = await renderFolder(h(FolderChips));
  assert.equal(view.container.querySelectorAll("option").length, 3);
  await view.act(async () => { view.container.querySelector("select").pick("always"); await wait(); });
  assert.match(view.container.querySelector('[role="alert"]').textContent, /gone/);
  await view.unmount();
});

const OVERVIEW = {
  enabled: true, recent: [SECRET], own: [], allowed: [], problem: "",
  summary: { days: 30, requests: 4, values: 9, different: 2, kept: 2, kept_days: 30, kinds: [{ kind: "github", label: "GitHub token", label_zh: "", amount: 9 }] },
};

test("with redaction off the chip does not say that anything is hidden", async () => {
  sent = []; answer = () => ({ body: { enabled: false, secrets: [SECRET], project: { id: "", name: "" } } });
  const view = await renderFolder(h(FolderChips));
  assert.match(view.container.querySelector("[data-hidden-secrets]").textContent, /Redaction off/);
  assert.equal(view.container.querySelector("select").disabled, true);
  await view.unmount();
});

test("Settings checks a text and says when the user's entries have no effect", async () => {
  sent = [];
  let found = [{ kind: "github", label: "GitHub token", label_zh: "", name: "GH_TOKEN", line: 2, length: 40 }];
  answer = (url) => ({ body: url.endsWith("/check") ? { found }
    : { ...OVERVIEW, problem: "x.sqlite: file is not a database", own: [{ id: "e", name: "Lost", kind: "value", created: 1, length: 0, unreadable: true }] } });
  const view = await render(h(RequestRedactionSection));
  await view.act(wait);
  assert.match(view.container.querySelector('[role="alert"]').textContent, /not a database/);
  assert.match(view.container.textContent, /Lost.*Hides nothing: it cannot be decrypted/);
  const box = view.container.querySelector("textarea");
  const check = async () => view.act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set.call(box, "a\nGH_TOKEN=…");
    box.dispatchEvent(new window.Event("input", { bubbles: true }));
    await wait();
    [...view.container.querySelectorAll("button")].find((item) => item.textContent === "Check").click();
    await wait();
  });
  await check();
  assert.deepEqual(sent.at(-1), ["POST", "/api/request-redaction/check", { text: "a\nGH_TOKEN=…" }]);
  assert.match(view.container.querySelector('[role="status"]').textContent, /Line 2.*GitHub token.*GH_TOKEN.*40 characters/);
  await view.unmount();
});

test("a text selected in the chat becomes an entry, and the notice takes it back", async () => {
  assert.deepEqual(["moon is blue", "short", "a\nlonger one", "sk-ant-a••••••"].map(canHide), [true, false, false, false]);
  sent = []; answer = () => ({ body: { ...OVERVIEW, added: "e9" } });
  const said = [];
  const hear = (event) => said.push(event.detail);
  window.addEventListener("op:toast", hear);
  await hideFromProviders("moon is blue", (en) => en);
  assert.equal(sent.at(-1)[2].text, "moon is blue");
  assert.match(said[0].message, /from the next request on/);
  assert.doesNotMatch(said[0].message, /moon/);
  said[0].action.run();
  await wait();
  assert.deepEqual(sent.at(-1).slice(0, 2), ["DELETE", "/api/request-redaction/own/e9"]);
  answer = () => ({ body: { ...OVERVIEW, enabled: false, added: "" } });
  await hideFromProviders("moon is blue", (en) => en);
  assert.match(said[1].message, /is off/);
  assert.equal(said[1].link.href, "/settings/providers?show=behavior#request-redaction");
  window.removeEventListener("op:toast", hear);
});

test("Settings counts, adds an entry of one's own and takes an allowance back", async () => {
  sent = [];
  let state = OVERVIEW;
  answer = (url, init) => {
    if (init.method === "POST" && url.endsWith("/own")) {
      const body = JSON.parse(init.body);
      if (body.text.length < 6) return { status: 400, body: { error: "short", code: "too_short" } };
      state = { ...state, own: [{ id: "e1", name: body.name, kind: body.kind, created: 1, length: body.text.length }] };
    }
    if (init.method === "POST" && url.endsWith("/allowed")) state = { ...state, recent: [], allowed: [{ ...SECRET, id: "a1", scope: "always" }] };
    if (init.method === "DELETE") state = { ...state, allowed: [], recent: [SECRET] };
    return { body: state };
  };
  const view = await render(h(RequestRedactionSection));
  await view.act(wait);
  assert.match(view.container.textContent, /Replaced 9 times in 4 requests, 2 different values/);
  assert.match(view.container.textContent, /GitHub token · 9/);

  const type = async (label, value) => view.act(async () => {
    const input = view.container.querySelector(`[aria-label="${label}"]`);
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
    await wait();
  });
  const submit = () => view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await wait();
  });
  await type("Name", "Customer number");
  await type("Value to hide", "12345");
  await submit();
  assert.match(view.container.querySelector('[role="alert"]').textContent, /at least 6 characters/);
  await type("Value to hide", "987654321");
  await submit();
  assert.deepEqual(sent.at(-1)[2], { name: "Customer number", kind: "value", text: "987654321" });
  assert.match(view.container.textContent, /Customer number.*Hides a value of 9 characters/);
  assert.equal(view.container.querySelector('[aria-label="Value to hide"]').value, "", "the value does not stay in the page");

  await view.act(async () => { button(view, "Always show").click(); await wait(); });
  assert.match(view.container.textContent, /in every conversation/);
  await view.act(async () => { button(view, "Hide again").click(); await wait(); });
  assert.deepEqual(sent.at(-1).slice(0, 2), ["DELETE", "/api/request-redaction/allowed/a1"]);
  await view.unmount();
});
