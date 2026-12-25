// Settings → General → Git hosting: the GitLab servers, the sign-in at each, and a server of one's own.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

globalThis.toasts = [];
globalThis.questions = [];
installLoader({
  cssModules: "empty",
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/format-utils/toast.ts": "export const showToast = (...said) => globalThis.toasts.push(said[0]);",
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (question) => { globalThis.questions.push(question); return true; };",
    "/lib/desktop/open-in-browser.ts": "export const openInBrowser = (url) => globalThis.toasts.push(url);",
  },
});
installDom({ pathname: "/settings/general" });
const { createElement: h } = await import("react");
const { GitHostingSection } = await import("../../components/settings/sections/git-hosting-section.tsx");
const { certificateText } = await import("../../components/settings/sections/gitlab-forms.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");
const { matchesSettingsTab } = await import("../../components/settings/settings-nav-search.ts");

const wait = () => new Promise((done) => setTimeout(done, 5));
const row = (change) => ({ address: "https://gitlab.com", host: "gitlab.com", ssh_hosts: [], own: false, certificate: null, account: null, glab: false, token_page: "", ...change });
const OWN = row({ address: "https://git.example.com", host: "git.example.com", own: true, certificate: { subject: "CN=Example", expires: 1 },
  account: { user: "ann", scopes: ["read_api"], expires_at: "2027-01-01", added_at: 1, can_write: false } });
let sent, answer;
globalThis.fetch = async (url, init = {}) => {
  sent.push([String(url), init.body ? JSON.parse(init.body) : null]);
  const { status = 200, body } = answer(String(url), init);
  return new Response(JSON.stringify(body), { status });
};
afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); globalThis.toasts.length = 0; });
const button = (view, label) => [...view.container.querySelectorAll("button")].find((item) => (item.getAttribute("aria-label") ?? item.textContent).includes(label));
const click = (view, label) => view.act(async () => { button(view, label).click(); await wait(); });

test("nothing is configured: gitlab.com can be signed in to and a server added", async () => {
  sent = []; answer = () => ({ body: { servers: [row()], glab_installed: false } });
  const view = await render(h(GitHostingSection));
  await view.act(wait);
  assert.match(view.container.textContent, /gitlab\.com.*Not signed in: public projects only/s);
  assert.equal(button(view, "Remove gitlab.com"), undefined);
  await click(view, "Sign in to gitlab.com");
  assert.match(view.container.textContent, /Access token for https:\/\/gitlab\.com/);
  await click(view, "Create a token");
  assert.match(globalThis.toasts.at(-1), /^https:\/\/gitlab\.com\/-\/user_settings\/personal_access_tokens\?name=OpenProgram&scopes=api$/);
  await click(view, "Cancel");
  assert.doesNotMatch(view.container.textContent, /Access token for/);
  await click(view, "Add GitLab server");
  assert.match(view.container.textContent, /Web address of the GitLab server/);
  await click(view, "Cancel");
  assert.doesNotMatch(view.container.textContent, /Web address of the GitLab server/);
  await view.unmount();
});

test("a server of one's own shows its account and certificate, is checked, signed out of and removed", async () => {
  sent = [];
  answer = (url) => {
    if (url.endsWith("/check")) return { status: 400, body: { error: "x", code: "gl_offline", host: { kind: "gitlab", name: "GitLab", host: OWN.host, address: OWN.address, url: "" } } };
    if (url.endsWith("/sign-out")) return { body: { servers: [row(), { ...OWN, account: null }], glab_installed: false } };
    if (url.endsWith("/remove")) return { body: { servers: [row()], glab_installed: false } };
    return { body: { servers: [row(), OWN], glab_installed: false } };
  };
  const view = await render(h(GitHostingSection));
  await view.act(wait);
  assert.match(view.container.textContent, /Signed in as ann with a token · expires 2027-01-01 · own certificate: CN=Example/);
  assert.match(view.container.textContent, /read only/);
  await click(view, "Check git.example.com");
  assert.match(globalThis.toasts.at(-1), /git\.example\.com did not answer/);
  await click(view, "Sign out of git.example.com");
  assert.deepEqual(sent.at(-1), ["/api/git-hosting/sign-out", { address: OWN.address }]);
  assert.doesNotMatch(view.container.textContent, /Signed in as ann/);
  await click(view, "Remove git.example.com");
  assert.match(globalThis.questions.at(-1).title, /Remove git\.example\.com/);
  assert.doesNotMatch(view.container.textContent, /git\.example\.com/);
  await view.unmount();
});

test("a check that finds an untrusted certificate asks for it, also in the binary form of Windows", async () => {
  sent = [];
  answer = (url) => (url.endsWith("/check")
    ? { status: 400, body: { error: "x", code: "gl_untrusted", host: { kind: "gitlab", name: "GitLab", host: OWN.host, address: OWN.address, url: "" } } }
    : { body: { servers: [row(), OWN], glab_installed: false } });
  const view = await render(h(GitHostingSection));
  await view.act(wait);
  assert.match(view.container.textContent, /certificate expired/);
  await click(view, "Check git.example.com");
  assert.match(view.container.textContent, /Certificate it is signed with/);
  const pem = certificateText(new Uint8Array([0x30, ...Array(60).fill(1)]));
  assert.match(pem, /^-----BEGIN CERTIFICATE-----\nMAEB.{60}\n.+\n-----END CERTIFICATE-----\n$/);
  assert.equal(certificateText(new TextEncoder().encode("-----BEGIN")), "-----BEGIN");
  const field = view.container.querySelector("textarea");
  await view.act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), "value").set.call(field, pem);
    field.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  await view.act(async () => { view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })); await wait(); });
  assert.deepEqual(sent.at(-1), ["/api/git-hosting/add", { address: OWN.address, certificate: pem }]);
  await view.unmount();
});

test("servers that cannot be read say so", async () => {
  sent = []; answer = () => ({ status: 500, body: { error: "the file is damaged" } });
  const view = await render(h(GitHostingSection));
  await view.act(wait);
  assert.match(view.container.textContent, /could not be read.*the file is damaged.*Try again/s);
  await view.unmount();
});

test("the settings search finds it in both languages", () => {
  const tab = { id: "general", href: "", label: "General" };
  for (const words of ["gitlab", "merge requests", "合并请求", "certificate"]) assert.equal(matchesSettingsTab(tab, "Personal", words), true, words);
});
