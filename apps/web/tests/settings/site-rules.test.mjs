// Settings → Browser → Websites: each website the global rules name is one row,
// a change is one `set_site_rule` request, and the sign-in and payment switch
// writes its setting.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/switch.tsx": "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, disabled, ...rest }) => h('button', { type: 'button', role: 'switch', 'aria-checked': String(Boolean(checked)), disabled, onClick: () => onCheckedChange?.(!checked), ...rest });",
    "/components/ui/select.tsx": "import { createElement as h } from 'react'; export const SimpleSelect = ({ value, onValueChange, options, size, ...rest }) => h('select', { value, onChange: (e) => onValueChange(e.target.value), 'data-value': value, 'data-pick': '', ref: (node) => { if (node) node.pick = onValueChange; }, ...rest }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
    "/lib/net/ws/ws-request.ts": "export const wsRequest = async (action, payload) => globalThis.__ws(action, payload);",
  },
});
installDom();

const { createElement: h } = await import("react");
const { siteRows } = await import("../../lib/browser/site-rules.ts");
const { SiteRulesSection } = await import("../../components/settings/sections/site-rules-section.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });

test("the rules of both page tools are one row per website, the strictest list first", () => {
  assert.deepEqual(siteRows({
    allow: ["bash(git:*)", "computer_use(domain:b.test)", "web_fetch(domain:b.test)", "computer_use(domain:a.test)"],
    ask: ["web_fetch(domain:c.test)"],
    deny: ["computer_use(domain:a.test)", "computer_use(window notes)"],
  }), [
    { host: "a.test", browser: "deny", fetch: null },
    { host: "b.test", browser: "allow", fetch: "allow" },
    { host: "c.test", browser: null, fetch: "ask" },
  ]);
});

describe("the Websites section", () => {
  test("lists the websites, changes one and turns the switch on", async () => {
    const sent = [], posted = [];
    globalThis.__ws = async (action, payload) => {
      sent.push([action, payload]);
      const list = action === "set_site_rule" ? payload.behavior : "ask";
      return { project_id: "__global__", status: "ok", allow: [], ask: [], deny: [],
        ...(list ? { [list]: ["computer_use(domain:a.test)", "web_fetch(domain:a.test)"] } : {}) };
    };
    globalThis.fetch = async (url, init) => {
      if (init?.method === "POST") posted.push(JSON.parse(init.body));
      return new Response(JSON.stringify({ settings: [{ key: "computer_use.ask_on_sensitive_pages", value: false }] }), { status: 200 });
    };
    const view = await render(h(SiteRulesSection));
    await view.act(settle);
    const pick = view.container.querySelector('[aria-label="Rule for a.test"]');
    assert.equal(pick.getAttribute("data-value"), "ask");
    await view.act(async () => { pick.pick("deny"); await settle(); });
    const change = sent.find(([action]) => action === "set_site_rule")[1];
    assert.equal(change.host, "a.test");
    assert.equal(change.behavior, "deny");
    assert.equal(view.container.querySelector('[aria-label="Rule for a.test"]').getAttribute("data-value"), "deny");
    await view.act(async () => { view.container.querySelector('[aria-label="Remove a.test"]').click(); await settle(); });
    assert.equal(view.container.querySelector('[aria-label="Rule for a.test"]'), null);
    await view.act(async () => { view.container.querySelector('[role="switch"]').click(); await settle(); });
    assert.deepEqual(posted, [{ key: "computer_use.ask_on_sensitive_pages", value: true }]);
    await view.unmount();
  });
});
