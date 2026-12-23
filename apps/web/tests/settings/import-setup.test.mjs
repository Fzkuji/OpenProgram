// Settings → Import → Setup of other apps: what is new is ticked, what is here
// is not offered, and a secret is sent for only when it is ticked.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/checkbox.tsx": "import { createElement as h } from 'react'; export const Checkbox = ({ checked, onCheckedChange, disabled, className, ...rest }) => h('button', { type: 'button', role: 'checkbox', 'aria-checked': String(checked), disabled, onClick: () => onCheckedChange?.(!checked), ...rest });",
    "/components/ui/disclosure-motion.tsx": "import { createElement as h } from 'react'; export const MotionDrawer = ({ children }) => h('div', null, children);",
  },
});
installDom();

const { createElement: h } = await import("react");
const { byApp, isChosen, offersSecrets } = await import("../../lib/settings/app-import.ts");
const { ImportSetupSection } = await import("../../components/settings/sections/import-setup-section.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });

const item = (id, over = {}) => {
  const [app, kind, name] = id.split("/");
  return {
    id, app, kind, name, app_label: app === "codex" ? "Codex" : "Claude Code", source: `/home/${name}`, detail: "",
    secrets: [], missing: [], notes: [], state: "new", target: name, same_as: "", suggested: true, ...over,
  };
};

test("an item is ticked as suggested until the person decides, and never when it is here", () => {
  const one = item("codex/skill/a");
  assert.equal(isChosen(one, {}), true);
  assert.equal(isChosen(one, { [one.id]: false }), false);
  assert.equal(isChosen({ ...one, state: "present" }, { [one.id]: true }), false);
  assert.equal(offersSecrets(item("codex/mcp/a", { secrets: ["K"] })), true);
  assert.equal(offersSecrets(item("codex/memory/a", { secrets: ["K"] })), false);
  assert.deepEqual(byApp([one, item("claude-code/mcp/b"), item("codex/mcp/c")]).map((g) => [g.app, g.items.length]),
    [["codex", 2], ["claude-code", 1]]);
});

test("the chosen items are sent, the conversations first, secrets only where ticked", async () => {
  const order = [], posted = [];
  const items = [
    item("claude-code/mcp/github", { secrets: ["GITHUB_TOKEN"] }),
    item("claude-code/mcp/other", { secrets: ["OTHER_KEY"] }),
    item("claude-code/skill/here", { state: "present", suggested: false }),
    item("claude-code/setting/permissions.allow", {
      detail: "permission_allow", suggested: false, notes: [{ code: "rules", rules: ["bash(ls:*)"], left_out: 1 }],
    }),
  ];
  globalThis.fetch = async (url, init) => {
    if (init?.method === "POST") {
      order.push("setup");
      posted.push(JSON.parse(init.body));
      return new Response(JSON.stringify({ servers: [], results: [
        { id: "claude-code/mcp/github", status: "added" },
        { id: "claude-code/mcp/other", status: "failed", error: "no such program" },
      ] }), { status: 200 });
    }
    return new Response(JSON.stringify(String(url).includes("app-import")
      ? { items, unreadable: [{ app: "cursor", path: "/home/mcp.json" }] } : { settings: [] }), { status: 200 });
  };
  const view = await render(h(ImportSetupSection, {
    conversations: [{ app: "claude-code", label: "Claude Code", paths: ["/a.jsonl", "/b.jsonl"] }],
    importConversations: async (paths) => { order.push(paths.length); },
  }));
  await view.act(settle);
  const said = () => view.container.textContent;
  assert.match(said(), /2 of 4 selected · 1 already here/);
  assert.match(said(), /Not copied: 1 for other tools/);
  assert.match(said(), /Couldn't read \/home\/mcp\.json/);
  const box = (words) => [...view.container.querySelectorAll("label")]
    .find((label) => label.textContent.includes(words)).querySelector('[role="checkbox"]');
  await view.act(async () => { box("Conversations (2 new)").click(); await settle(); });
  await view.act(async () => { box("Also copy the secret: GITHUB_TOKEN").click(); await settle(); });
  const button = [...view.container.querySelectorAll("button")].find((b) => b.textContent.startsWith("Import selected"));
  assert.equal(button.textContent, "Import selected (3)");
  await view.act(async () => { button.click(); await settle(); await settle(); });
  assert.deepEqual(order, [2, "setup"]);
  assert.deepEqual(posted, [{
    items: ["claude-code/mcp/github", "claude-code/mcp/other"], with_secrets: ["claude-code/mcp/github"],
  }]);
  assert.match(said(), /Not imported: no such program/);
});
