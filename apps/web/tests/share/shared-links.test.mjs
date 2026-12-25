// Share by a link: what the dialog asks and sends, the address it shows, and
// the list in Settings. The Worker is a stub of /api/shares.
import assert from "node:assert/strict";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const pass = (names) => `import { createElement as h } from "react"; ${names.map((name) => `export const ${name} = ({ children }) => h("div", null, children);`).join(" ")}`;
installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/dialog.tsx": pass(["Dialog", "DialogContent", "DialogDescription", "DialogFooter", "DialogHeader", "DialogTitle"]),
    "/components/ui/dropdown-menu.tsx": `import { createElement as h } from "react";
      const box = ({ children }) => h("div", null, children);
      export const DropdownMenu = box, DropdownMenuContent = box, DropdownMenuTrigger = box, DropdownMenuSeparator = () => null;
      export const DropdownMenuItem = ({ children, onSelect }) => h("button", { onClick: onSelect }, children);`,
    "/components/ui/menu/menu-parts.tsx": 'export const MenuRow = ({ label }) => label;',
    "/components/ui/select.tsx": `import { createElement as h } from "react";
      export const SimpleSelect = (props) => h("div", { "aria-label": props["aria-label"] }, props.options.map((one) =>
        h("button", { key: one.value, type: "button", "data-on": one.value === props.value, onClick: () => props.onValueChange(one.value) }, one.label)));`,
    "/components/ui/switch.tsx": `import { createElement as h } from "react";
      export const Switch = ({ id, checked, onCheckedChange }) => h("button", { type: "button", id, "aria-checked": checked, onClick: () => onCheckedChange(!checked) });`,
    "/components/ui/checkbox.tsx": `import { createElement as h } from "react";
      export const Checkbox = ({ id, checked, disabled, onCheckedChange }) => h("button", { type: "button", id, disabled, "aria-checked": checked, onClick: () => onCheckedChange(!checked) });`,
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;",
    "/lib/nav/navigate.ts": "export const navigate = (to) => { globalThis.__went = to; };",
    "/lib/format-utils/toast.ts": "export const showToast = (said) => { (globalThis.__said ??= []).push(said); };",
  },
});
installDom();
window.fetch = (...args) => globalThis.fetch(...args);
const { act, createElement: h } = await import("react");
const links = await import("../../lib/share/shared-links.ts");
const { ShareDialog } = await import("../../components/share/share-dialog.tsx");
const { SharedLinksSettings } = await import("../../components/settings/sections/shared-links-settings.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 20)));
const URL_OF = "http://192.168.1.20:18190/share/token/";
const link = (over = {}) => ({
  id: "one", kind: "conversation", title: "Trip plan", session_id: "s1", path: "", chosen: {}, ways: ["lan"],
  links: [{ way: "lan", url: URL_OF }], created_at: 1, copied_at: 1, expires_at: null, password: false, messages: 4, files: 0,
  names: [], size: 0, secrets_removed: 0, left_out: 0, missing: [], views: 0, last_viewed_at: null, ...over,
});
const reach = (over = {}) => ({ lan: true, tailnet: false, tailnet_outdated: false, problem: "", warning: "", ...over });
const button = (label) => [...document.querySelectorAll("button")].find((one) => one.textContent.trim() === label);
const byLabel = (label) => document.getElementById([...document.querySelectorAll("label")].find((one) => one.textContent === label).getAttribute("for"));
const click = async (element) => { await act(async () => element.click()); await settle(); };

/** The Worker: its list, and what it was sent. */
function worker(state) {
  const sent = [];
  globalThis.fetch = async (url, init = {}) => {
    if (!init.method || init.method === "GET") return Response.json({ shares: state.shares ?? [], reach: state.reach ?? reach() });
    sent.push([init.method, url, init.body && JSON.parse(init.body)]);
    const answer = state.answer?.(init.method, url);
    return answer instanceof Response ? answer : Response.json(answer ?? { shares: [], reach: reach() });
  };
  invalidateAllSettings();
  return sent;
}

test("a conversation is shared up to a reply with only what was chosen", async () => {
  const sent = worker({ shares: [link()], answer: (method) => (method === "DELETE" ? { shares: [], reach: reach() }
    : { share: link({ secrets_removed: 2 }), reach: reach({ warning: "Windows Firewall is blocking", firewall_command: "New-NetFirewallRule -LocalPort 18190" }) }) });
  links.openShareDialog({ kind: "conversation", sessionId: "s1", messageId: "a1" });
  const view = await render(h(ShareDialog));
  await settle();
  assert.match(document.body.textContent, /only while this computer is on/);
  assert.match(document.body.textContent, /Nothing is put on the internet/);
  assert.ok(button("Shared already: 1 link"));
  assert.equal(byLabel("Files").getAttribute("aria-checked"), "false");
  assert.equal(byLabel("My tailnet").disabled, true, "a network this computer is not on");
  await click(byLabel("Files"));
  await click(button("7 days"));
  await act(async () => document.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  await settle();
  assert.deepEqual(sent, [["POST", "/api/shares", {
    kind: "conversation", session_id: "s1", head_id: "a1", files: true, tools: false, thinking: false, language: "en",
    ways: ["lan"], hours: 168, password: "" }]]);
  assert.equal(document.querySelector("input[readonly]").getAttribute("value"), URL_OF);
  assert.ok(document.querySelector('svg[aria-label="QR code of the address"]'));
  assert.match(document.body.textContent, /2 values that look like secrets were removed.*Windows Firewall keeps other devices.*New-NetFirewallRule -LocalPort 18190/s);
  await click(button("End the link"));
  assert.deepEqual(sent.at(-1).slice(0, 2), ["DELETE", "/api/shares/one"]);
  assert.equal(links.useShareDialog.getState().target, null);
  await view.unmount();
});

test("a dialog closed while the copy is made leaves no link", async () => {
  let finish;
  const sent = worker({});
  const listing = globalThis.fetch;
  globalThis.fetch = async (url, init = {}) => {
    const answer = await listing(url, init);
    if (init.method !== "POST") return answer;
    await new Promise((resolve) => { finish = resolve; });
    return Response.json({ share: link({ files: 6, names: ["a", "b", "c", "d", "e", "f"] }), reach: reach() });
  };
  links.openShareDialog({ kind: "conversation", sessionId: "s1" });
  const view = await render(h(ShareDialog));
  await settle();
  await act(async () => document.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  await settle();
  await click(button("Cancel"));
  await act(async () => finish());
  await settle();
  assert.deepEqual(sent.map(([method, url]) => [method, url]), [["POST", "/api/shares"], ["DELETE", "/api/shares/one"]]);
  await view.unmount();
});

test("a refusal is said in the dialog and leaves the choices", async () => {
  worker({ answer: () => Response.json({ error: "refused", code: "empty" }, { status: 409 }) });
  links.openShareDialog({ kind: "conversation", sessionId: "s1" });
  const view = await render(h(ShareDialog));
  await settle();
  await click(byLabel("Thinking"));
  await act(async () => document.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  await settle();
  assert.match(document.querySelector('[role="alert"]').textContent, /no messages to share yet/);
  assert.equal(byLabel("Thinking").getAttribute("aria-checked"), "true");
  assert.ok(button("Create link"));
  links.closeShareDialog();
  await view.unmount();
});

test("a page goes with its project, over the tailnet when there is no local network, and not at all without either", async () => {
  const sent = worker({ reach: reach({ lan: false, tailnet: true }), answer: () => ({ share: link({ kind: "page", ways: ["tailnet"] }), reach: reach() }) });
  links.openShareDialog({ kind: "page", path: "site/index.html", projectId: "p1" });
  let view = await render(h(ShareDialog));
  await settle();
  await click(byLabel("Everything in its folder"));
  await act(async () => document.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  await settle();
  assert.deepEqual(sent[0][2], { kind: "page", path: "site/index.html", project_id: "p1", folder: true, ways: ["tailnet"], hours: 24, password: "" });
  await view.unmount();

  worker({ reach: reach({ lan: false }) });
  links.openShareDialog({ kind: "page", path: "a.html" });
  view = await render(h(ShareDialog));
  await settle();
  assert.match(document.querySelector('[role="alert"]').textContent, /on no network/);
  assert.equal(button("Create link").disabled, true);
  links.closeShareDialog();
  await view.unmount();
});

test("Settings lists the links with their views, changes one, and ends one and all", async () => {
  const shares = [link({ views: 3, last_viewed_at: Date.now() / 1000 - 7200, password: true }), link({ id: "two", title: "", kind: "page", links: [{ way: "lan", url: "" }] })];
  const state = { shares, answer: (method, url) => (method === "PATCH" ? { share: link({ password: false }), reach: reach() } : { shares: url.endsWith("one") ? [shares[1]] : [], reach: reach() }) };
  const sent = worker(state);
  const view = await render(h(SharedLinksSettings));
  await settle();
  const text = document.body.textContent;
  assert.match(text, /Trip plan.*Password.*until you end it.*opened 3 times, last 2 h ago/s);
  assert.match(text, /Untitled.*Page.*Not reachable now.*not opened yet/s);
  await click(button("Change access…"));
  await click(button("1 hour"));
  await click(button("Save"));
  assert.deepEqual(sent[0], ["PATCH", "/api/shares/one", { ways: ["lan"], hours: 1 }]);
  await click(button("End the link"));
  assert.deepEqual(sent[1].slice(0, 2), ["DELETE", "/api/shares/one"]);
  assert.doesNotMatch(document.body.textContent, /Trip plan/);
  assert.equal(button("End all"), undefined, "one link has its own button");
  await view.unmount();
});

test("every reason of the Worker has a sentence in both languages, and an unknown one keeps its own", async () => {
  const { HttpError } = await import("../../lib/net/fetch-client.ts");
  const zh = (_en, said) => said;
  const en = (said) => said;
  for (const code of ["no_conversation", "other_computer", "private", "no_message", "empty", "no_page", "not_a_page", "not_shareable", "too_large", "no_network", "short_password", "long_password", "not_found"]) {
    const error = new HttpError("own words", 409, code);
    assert.notEqual(links.shareProblem(error, en), "own words", code);
    assert.match(links.shareProblem(error, zh), /[\u4e00-\u9fff]/, code);
  }
  assert.equal(links.shareProblem(new HttpError("own words", 507, "copy_failed"), en), "own words");
  assert.match(links.copyNotes(link({ missing: ["a.png", "b.png", "c.png", "d.png"], left_out: 1 }), en).join(), /1 file was left out.*a\.png, b\.png, c\.png …/);
  assert.match(links.copyNotes(link({ files: 6, names: ["a", "b", "c", "d", "e", "f"] }), en).join(), /6 files are in the copy: a, b, c, d, e …/);
});

test("a conversation of another computer, and a private one, say so before anything is made", async () => {
  const { useSessionStore } = await import("../../lib/session-store/index.ts");
  const sent = worker({});
  for (const [id, over, words] of [["far", { machine_id: "m1" }, /another computer/], ["quiet", { private: true }, /private chat/]]) {
    useSessionStore.setState({ conversations: { [id]: { id, title: "", ...over } } });
    links.openShareDialog({ kind: "conversation", sessionId: id });
    const view = await render(h(ShareDialog));
    await settle();
    assert.match(document.querySelector('[role="alert"]').textContent, words);
    assert.equal(button("Create link").disabled, true);
    links.closeShareDialog();
    await view.unmount();
  }
  assert.deepEqual(sent, []);
});
