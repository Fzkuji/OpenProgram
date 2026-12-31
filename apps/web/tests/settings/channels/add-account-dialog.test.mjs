// Settings > Channels > Add a bot: the form is the one the Worker names for the
// chosen channel, so every channel, Feishu and DingTalk included, is added here.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const plain = "import { createElement as h } from 'react'; const part = ({ children }) => h('div', null, children);";
const input = (name) => `import { createElement as h } from 'react';
  export const ${name} = (props) => { (globalThis.inputs ??= []).push(props); return h('input', { placeholder: props.placeholder }); };`;
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/ui/dialog": `${plain} export { part as Dialog, part as DialogContent, part as DialogFooter, part as DialogHeader, part as DialogTitle };`,
    "@/components/ui/select": "export const SimpleSelect = (props) => { globalThis.select = props; return null; };",
    "@/components/ui/input": input("Input"),
    "@/components/ui/secret-input": input("SecretInput"),
    "@/components/ui/qr-code": "export const QrCode = () => null;",
    "@/lib/net/ws/socket": "export const getSocket = () => null;",
    "@/lib/net/fetch-client": "export const jsonFetch = async (url, init) => { globalThis.posted = [url, JSON.parse(init.body)]; };",
  },
});
installDom();

const { act, createElement: h } = await import("react");
const { AddAccountDialog } = await import("../../../components/settings/channels/add-account-dialog.tsx");

const field = (key, secret) => ({ key, secret, label: [`the ${key}`, key], hint: [`where ${key} is`, key] });
const forms = {
  telegram: { fields: [field("bot_token", true)] },
  feishu: { fields: [field("app_id", false), field("app_secret", true)], note: ["then subscribe", ""] },
};

test("the chosen channel's fields are shown, and what was entered is saved", async () => {
  let added = 0;
  const view = await render(h(AddAccountDialog, { forms, onClose() {}, onAdded() { added += 1; } }));
  assert.match(view.container.textContent, /the bot_token/);
  assert.deepEqual(globalThis.select.options.map(({ value }) => value).slice(-2), ["feishu", "dingtalk"]);

  await act(async () => globalThis.select.onValueChange("feishu"));
  assert.match(view.container.textContent, /the app_id.*the app_secret.*then subscribe/s);
  assert.doesNotMatch(view.container.textContent, /bot_token/);
  for (const value of ["cli_1", "secret"]) {
    const [first, second] = globalThis.inputs.filter(({ placeholder }) => placeholder === "paste here").slice(-2);
    await act(async () => (value === "cli_1" ? first : second).onChange({ target: { value } }));
  }
  await act(async () => {
    view.container.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  assert.deepEqual(globalThis.posted, ["/api/channels/accounts", {
    channel: "feishu", account_id: "default", credentials: { app_id: "cli_1", app_secret: "secret" },
  }]);
  assert.equal(added, 1);
  await view.unmount();
});
