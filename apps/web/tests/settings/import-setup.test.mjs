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
    "/components/ui/disclosure-motion.tsx": "import { createElement as h } from 'react'; export const MotionDrawer = ({ children }) => h('div', null, children); export const MorphLabel = ({ text }) => h('span', null, text);",
    "/components/mcp/sign-in-waiting.tsx": "import { createElement as h } from 'react'; export const SignInWaiting = ({ url }) => h('a', { href: url }, 'sign in there');",
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (request) => { globalThis.asked = request; return true; };",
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
    secrets: [], missing: [], notes: [], state: "new", target: name, same_as: "", folder: "", suggested: true, ...over,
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
  // What is for one project stands under its folder, after the apps.
  assert.deepEqual(byApp([item("claude-code/mcp/x", { folder: "C:\\work\\api" }), one]).map((g) => [g.key, g.label]),
    [["codex", "Codex"], ["C:\\work\\api", "api"]]);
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
    if (init?.method === "POST" && String(url).endsWith("/preview")) {
      return new Response(JSON.stringify({ more: 0, parts: [
        { name: "mcp_servers.json", text: "the whole", diff: "--- a\n+++ b\n@@ -1 +1 @@\n-old line\n+new line", cut: false },
        { name: "logo.png", text: "", diff: "", cut: false, bytes: 12 },
      ] }), { status: 200 });
    }
    if (init?.method === "POST") {
      order.push("setup");
      posted.push(JSON.parse(init.body));
      return new Response(JSON.stringify({ servers: ["github"], run: "r1", results: [
        { id: "claude-code/mcp/github", kind: "mcp", status: "added" },
        { id: "claude-code/mcp/other", kind: "mcp", status: "failed", error: "no such program" },
      ] }), { status: 200 });
    }
    if (String(url).endsWith("/history")) return new Response(JSON.stringify({ runs: [] }), { status: 200 });
    if (String(url).endsWith("/api/mcp/servers")) {
      return new Response(JSON.stringify({ servers: [{ name: "github", ready: false, error: "x", error_kind: "needs_reauth", tool_count: 0 }] }), { status: 200 });
    }
    return new Response(JSON.stringify(String(url).includes("app-import") ? {
      items, unreadable: [{ app: "cursor", app_label: "Cursor", path: "/home/mcp.json" }, { app: "hermes", app_label: "Hermes", path: "" }],
      left_out: [{ app: "claude-code", app_label: "Claude Code", kind: "hook", count: 2, reason: "hook_kind" }],
    } : { settings: [] }), { status: 200 });
  };
  const view = await render(h(ImportSetupSection, {
    conversations: [{ app: "claude-code", label: "Claude Code", paths: ["/a.jsonl", "/b.jsonl"] }],
    importConversations: async (paths) => { order.push(paths.length); return ["s1"]; },
  }));
  await view.act(settle);
  const said = () => view.container.textContent;
  assert.match(said(), /2 of 4 selected · 1 already here/);
  assert.match(said(), /Not copied: 1 without a counterpart here/);
  assert.match(said(), /Claude Code: 2 hooks are not listed/);
  assert.match(said(), /Couldn't read \/home\/mcp\.json/);
  const box = (words) => [...view.container.querySelectorAll("label")]
    .find((label) => label.textContent.includes(words)).querySelector('[role="checkbox"]');
  await view.act(async () => { box("Conversations (2 new)").click(); await settle(); });
  await view.act(async () => { box("Also copy the secret: GITHUB_TOKEN").click(); await settle(); });
  await view.act(async () => {
    view.container.querySelector('[aria-label="Preview github"]').click(); await settle(); await settle();
  });
  assert.match(said(), /new line/);
  assert.doesNotMatch(said(), /the whole/);
  assert.match(said(), /12 bytes, not text/);
  const button = [...view.container.querySelectorAll("button")].find((b) => b.textContent.startsWith("Import selected"));
  assert.equal(button.textContent, "Import selected (3)");
  await view.act(async () => { button.click(); await settle(); await settle(); });
  assert.deepEqual(order, [2, "setup"]);
  assert.deepEqual(posted, [{
    items: ["claude-code/mcp/github", "claude-code/mcp/other"], with_secrets: ["claude-code/mcp/github"],
    conversations: ["s1"],
  }]);
  assert.match(said(), /Not imported: no such program/);
  assert.match(said(), /Couldn't read all of Hermes\./);
  assert.match(said(), /Imported 1 MCP server, 1 conversation\. 1 failed/);
  assert.match(said(), /Needs a sign-in/);
  assert.ok([...view.container.querySelectorAll("button")].some((b) => b.textContent === "Sign in"));
  await view.unmount();
});

test("an earlier import is listed and taken back after a question", async () => {
  const sent = [];
  let undone = null;
  globalThis.fetch = async (url, init) => {
    const reply = (body) => new Response(JSON.stringify(body), { status: 200 });
    if (init?.method === "POST") {
      sent.push([String(url), JSON.parse(init.body)]);
      undone = 5;
      return reply({ run: "r1", conversations_deleted: 1, conversations_kept: 1, results: [
        { id: "codex/skill/a", name: "a", kind: "skill", status: "undone" },
        { id: "codex/skill/b", name: "b", kind: "skill", status: "kept" },
      ] });
    }
    if (String(url).endsWith("/history")) return reply({ runs: [{ id: "r1", at: 1, undone_at: undone, conversations: 2, items: [
      { id: "codex/skill/a", app_label: "Codex", kind: "skill", name: "a", folder: "", status: "added", undo: undone ? "undone" : "" },
      { id: "codex/skill/b", app_label: "Codex", kind: "skill", name: "b", folder: "", status: "updated", undo: undone ? "kept" : "" },
    ] }] });
    return reply(String(url).includes("app-import") ? { items: [], unreadable: [], left_out: [] } : { settings: [] });
  };
  let looked = 0;
  const view = await render(h(ImportSetupSection, {
    conversations: [], importConversations: async () => [], refreshConversations: () => { looked += 1; },
  }));
  await view.act(settle);
  const said = () => view.container.textContent;
  assert.match(said(), /2 skills, 2 conversations/);
  await view.act(async () => {
    [...view.container.querySelectorAll("button")].find((b) => b.textContent === "Undo").click();
    await settle(); await settle(); await settle();
  });
  assert.equal(globalThis.asked.destructive, true);
  assert.deepEqual(sent, [["/api/app-import/undo", { run: "r1" }]]);
  assert.match(said(), /Undone/);
  assert.match(said(), /Changed here since, and kept/);
  assert.equal(looked, 1);
  await view.unmount();
});
