// Settings → Third-Party Harnesses → Sessions (after yetone/magpie's
// sessions-manage.test.cjs): sessions grouped by the folder they ran in, the
// newest folder open; a session that can't be moved (running) has its trash
// control disabled with the reason in the tip; a move asks nothing and its
// toast's Undo restores; Select picks a folder's deletable sessions; the Trash
// segment restores one, and Empty Trash erases only after its confirm.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";
import { UI_STUBS, settle } from "../_support/provider-fixtures.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/tooltip.tsx": UI_STUBS["/components/ui/tooltip.tsx"],
    "/components/ui/toggle-group.tsx": UI_STUBS["/components/ui/toggle-group.tsx"],
    "/components/ui/checkbox.tsx": "import { createElement as h } from 'react'; export const Checkbox = ({ checked, onCheckedChange, disabled, ...rest }) => h('button', { type: 'button', role: 'checkbox', 'aria-checked': String(checked), disabled, onClick: () => onCheckedChange?.(checked !== true), ...rest });",
    "/components/ui/confirm-dialog.tsx": "import { createElement as h } from 'react'; export const ConfirmDialog = ({ title, confirmLabel, onConfirm, onCancel }) => h('div', { role: 'alertdialog' }, h('h2', null, title), h('button', { onClick: onCancel }, 'Cancel'), h('button', { onClick: onConfirm }, confirmLabel));",
    "/third-party-harnesses/harness-models.tsx": "export const HarnessModels = () => null;",
    "/third-party-harnesses/bus-mcp-section.tsx": "export const BusMcpSection = () => null; export default BusMcpSection;",
    // Parts of their own, read through React Query; not what these tests are about.
    "/third-party-harnesses/acp-agents.tsx": "export const AcpAgents = () => null;",
    "/third-party-harnesses/restore-on-quit.tsx": "export const RestoreOnQuit = () => null;",
    "/sections/schema-settings.tsx": "export const SchemaSettings = () => null;",
    "/token-usage/stacked-bar-chart.tsx": "export const StackedBarChart = () => null;",
    "/lib/format-utils/toast.ts": "export const showToast = (message, opts) => (globalThis.toasts ??= []).push({ message, ...opts });",
    "/lib/net/fetch-client.ts": "export const jsonFetch = (url, init) => globalThis.post(url, JSON.parse(init.body));",
  },
});
installDom();

const { createElement: h } = await import("react");
const { ThirdPartyHarnessesSection } = await import("../../components/settings/third-party-harnesses/index.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const now = Date.now() / 1000;
const totals = { calls: 3, input_tokens: 10, cache_read_tokens: 0, cache_write_tokens: 0, output_tokens: 5, total_tokens: 15, cost: 0.1, unpriced_calls: 0 };
const sess = (id, cwd, title, minutes, extra = {}) => ({
  ...totals, agent: "claude_code", id, title, first_prompt: title, cwd, branch: "", client: "cli", models: ["claude-test"],
  first_ts: now - minutes * 60 - 60, last_ts: now - minutes * 60, resume: `claude --resume ${id}`,
  path: `/h/.claude/projects/x/${id}.jsonl`, files: 2, size: 2048, deletable: true, undeletable: "", ...extra,
});

let store;
let posts;
let reads;
function serve() {
  store = {
    enabled: true,
    agents: [{ ...totals, agent: "claude_code", label: "Claude Code", sessions: 3 }],
    by_model: [], by_client: [], trend: [], quota: [],
    sessions: [
      sess("run", "/work/app", "still running", 0.2, { deletable: false, undeletable: "running" }),
      sess("a1", "/work/app", "fix the login", 30),
      sess("b1", "/work/blog", "write the post", 120),
    ],
    trash: [],
  };
  posts = [];
  reads = 0;
  globalThis.toasts = [];
  globalThis.fetch = async (url) => {
    reads++;
    return { ok: true, json: async () => (url.startsWith("/api/usage/harnesses/session") ? { messages: 6, files: 2, size: 2048, paths: [] } : structuredClone(store)) };
  };
  globalThis.post = async (url, body) => {
    posts.push([url, body]);
    if (url.endsWith("/delete")) {
      const moved = [];
      for (const id of body.ids) {
        const s = store.sessions.find((x) => x.id === id);
        store.sessions = store.sessions.filter((x) => x.id !== id);
        const entry = { key: `claude_code/t-${id}`, agent: "claude_code", id, title: s.title, cwd: s.cwd, last: s.last_ts, deleted: now, size: 2048, files: 2 };
        store.trash.unshift(entry);
        moved.push(entry);
      }
      return { moved, refused: [] };
    }
    if (url.endsWith("/restore")) {
      const t = store.trash.find((x) => x.key === body.key);
      store.trash = store.trash.filter((x) => x !== t);
      store.sessions.push(sess(t.id, t.cwd, t.title, 30));
      return t;
    }
    if (url.endsWith("/purge")) {
      const erased = store.trash.length;
      store.trash = [];
      return { erased };
    }
    return {};
  };
}

const activeViews = new Set();
async function mountSection() {
  const view = await render(h(ThirdPartyHarnessesSection));
  activeViews.add(view);
  return view;
}

async function open() {
  serve();
  const view = await mountSection();
  await settle(view);
  assert.equal(button(view.container, "Clients").getAttribute("aria-pressed"), "true");
  assert.equal(view.container.querySelector(".sessionTitle"), null);
  assert.equal(reads, 0);
  await view.act(async () => { button(view.container, "Sessions and Usage").click(); await settle(view); });
  return view;
}

const titles = (view) => [...view.container.querySelectorAll(".sessionTitle")].map((n) => n.textContent);
const button = (root, text) => [...root.querySelectorAll("button")].find((b) => b.textContent.trim() === text || b.getAttribute("aria-label") === text);
const row = (view, title) => [...view.container.querySelectorAll(".session")].find((r) => r.querySelector(".sessionTitle")?.textContent === title);

afterEach(async () => {
  for (const view of activeViews) {
    try { await view.unmount(); } catch {}
  }
  activeViews.clear();
  document.body.innerHTML = "";
  invalidateAllSettings();
});

test("sessions are grouped by folder, the newest open; a running one can't be moved, and says why", async () => {
  const view = await open();
  const folders = [...view.container.querySelectorAll(".folderToggle")];
  assert.deepEqual(folders.map((f) => f.querySelector(".folderName").textContent), ["app", "blog"]);
  assert.deepEqual(folders.map((f) => f.getAttribute("aria-expanded")), ["true", "false"]);
  assert.deepEqual(titles(view), ["still running", "fix the login"]);

  const running = row(view, "still running");
  assert.equal(button(running, "Move to Trash").disabled, true);
  assert.match(button(running, "Move to Trash").closest("[data-tip]").getAttribute("data-tip"), /Still running in Terminal/);
  assert.equal(button(row(view, "fix the login"), "Move to Trash").disabled, false);

  await view.act(async () => { folders[1].click(); await settle(view); });
  assert.deepEqual(titles(view), ["still running", "fix the login", "write the post"]);

  // A row's details, its messages read when it opens.
  await view.act(async () => { row(view, "fix the login").querySelector(".sessionMain").click(); await settle(view); });
  const detail = view.container.querySelector(".detail").textContent;
  assert.match(detail, /a1/);
  assert.match(detail, /claude --resume a1/);
  assert.match(detail, /2 files · 2 KB/);
  assert.match(detail, /Messages6/);
  await view.unmount();
});

test("a move to the trash asks nothing, and its Undo puts the session back", async () => {
  const view = await open();
  await view.act(async () => { button(row(view, "fix the login"), "Move to Trash").click(); await settle(view); });
  assert.deepEqual(posts[0], ["/api/usage/harnesses/delete", { agent: "claude_code", ids: ["a1"] }]);
  assert.equal(document.querySelector("[role=alertdialog]"), null);
  assert.deepEqual(titles(view), ["still running"]);
  const [toast] = globalThis.toasts;
  assert.equal(toast.message, "Moved 1 session to Trash");
  assert.equal(toast.duration, 6000);
  assert.equal(toast.action.label, "Undo");

  await view.act(async () => { toast.action.run(); await settle(view); });
  assert.deepEqual(posts[1], ["/api/usage/harnesses/restore", { key: "claude_code/t-a1" }]);
  assert.deepEqual(titles(view), ["still running", "fix the login"]);
  await view.unmount();
});

test("Select: the folder's box picks its deletable sessions, the bar moves them", async () => {
  const view = await open();
  await view.act(async () => { button(view.container, "Select").click(); await settle(view); });
  const folderBox = view.container.querySelector(".folder [role=checkbox]");
  await view.act(async () => { folderBox.click(); await settle(view); });
  const bar = view.container.querySelector(".selectionBar");
  assert.match(bar.textContent, /1 selected/);
  assert.equal(row(view, "still running").querySelector("[role=checkbox]").disabled, true);
  await view.act(async () => { button(bar, "Move to Trash").click(); await settle(view); });
  assert.deepEqual(posts[0], ["/api/usage/harnesses/delete", { agent: "claude_code", ids: ["a1"] }]);
  assert.equal(view.container.querySelector(".selectionBar"), null);
  await view.unmount();
});

const trashed = { key: "claude_code/t-old", agent: "claude_code", id: "old", title: "an old task", cwd: "/work/app", last: now - 9000, deleted: now - 10, size: 2048, files: 2 };

async function openTrash() {
  const view = await open();
  store.trash = [structuredClone(trashed)];
  invalidateAllSettings();
  await view.unmount();
  const again = await mountSection();
  await settle(again);
  await again.act(async () => { button(again.container, "Sessions and Usage").click(); await settle(again); });
  const tab = [...again.container.querySelectorAll("[role=tab]")].find((t) => t.textContent.startsWith("Trash"));
  assert.match(tab.textContent, /1/);
  await again.act(async () => { tab.click(); await settle(again); });
  return again;
}

test("the Trash lists what was deleted, and Restore puts one back", async () => {
  const view = await openTrash();
  assert.match(view.container.querySelector("[data-trash]").textContent,
    /an old task.*app · Claude Code · deleted just now · 2 files · 2 KB/);
  await view.act(async () => { button(view.container, "Restore").click(); await settle(view); });
  assert.deepEqual(posts, [["/api/usage/harnesses/restore", { key: "claude_code/t-old" }]]);
  assert.match(view.container.textContent, /The trash is empty/);
  await view.unmount();
});

test("Empty Trash erases only once confirmed", async () => {
  const view = await openTrash();
  await view.act(async () => { button(view.container, "Empty Trash…").click(); await settle(view); });
  await view.act(async () => { button(document.querySelector("[role=alertdialog]"), "Cancel").click(); await settle(view); });
  assert.deepEqual(posts, []);
  await view.act(async () => { button(view.container, "Empty Trash…").click(); await settle(view); });
  await view.act(async () => { button(document.querySelector("[role=alertdialog]"), "Empty Trash").click(); await settle(view); });
  assert.deepEqual(posts, [["/api/usage/harnesses/purge", { all: true }]]);
  assert.match(view.container.textContent, /The trash is empty/);
  await view.unmount();
});
