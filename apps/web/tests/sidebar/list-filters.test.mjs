import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";
installLoader({});
const { ConversationView, conversationTotals } = await import("../../lib/session-store/conversation-views.ts");
const { listView, listSections, PINNED_CHATS } = await import("../../components/sidebar/sessions/sections.ts");
const { groupState } = await import("../../components/sidebar/sessions/state-dot.tsx");

const now = Date.now() / 1000;
const table = Object.fromEntries([
  { id: "wait", status: "needs_input" }, { id: "fail", status: "failed", unread: true },
  { id: "seen", status: "failed" }, { id: "new", unread: true }, { id: "runnew", unread: true }, { id: "run" }, { id: "idle" }, { id: "old", status: "needs_input", archived: true },
].map((row) => [row.id, { title: row.id, created_at: now, updated_at: now, ...row }]));
const running = new Set(["run", "runnew"]);
const query = { groupBy: "flat", status: "active", source: "all", lastActivity: "all", sort: "recency", sortDirection: "desc",
  onlyIn: null, projectOf: () => "p", isRunning: (id) => running.has(id), today: now };
const ids = (over) => [...new ConversationView(listView({ ...query, ...over })).sync(table).groups.values()]
  .flatMap(({ rows }) => rows.map(({ id }) => id)).sort();

test("the list shows only what runs, needs the user or is unread, each chat in one of them", () => {
  assert.deepEqual(ids({ show: "running" }), ["run", "runnew"]);
  assert.deepEqual(ids({ show: "unread" }), ["new"]);
  assert.deepEqual(ids({ show: "attention" }), ["fail", "wait"]);
  assert.deepEqual(ids({ show: "all" }), ["fail", "idle", "new", "run", "runnew", "seen", "wait"]);
  assert.deepEqual([...conversationTotals(table).attention].sort(), ["fail", "wait"]);
});

test("by state there is a section for each state, the most urgent first", () => {
  const content = new ConversationView(listView({ ...query, groupBy: "state" })).sync(table);
  const sections = listSections(content, { ...query, groupBy: "state", locale: "en",
    labels: { waiting: "Waiting", failed: "Failed", working: "Running", completed: "Done" } });
  assert.deepEqual(sections.map(({ label, rows }) => [label, rows.map(({ id }) => id).sort()]),
    [["Waiting", ["wait"]], ["Failed", ["fail"]], ["Running", ["run", "runnew"]], ["Done", ["idle", "new", "seen"]]]);
});

test("by project, a chat pinned by itself is in the Pinned list and not in its project", () => {
  const pinned = { ...table, idle: { ...table.idle, pinned: true } };
  const groups = new ConversationView(listView({ ...query, groupBy: "project" })).sync(pinned).groups;
  assert.deepEqual([...groups.keys()].sort(), [PINNED_CHATS, "p"]);
  assert.deepEqual(groups.get(PINNED_CHATS).rows.map(({ id }) => id), ["idle"]);
  assert.ok(!groups.get("p").rows.some(({ id }) => id === "idle"));
});

test("a group's mark is its most urgent state", () => {
  const pick = (...names) => groupState(names.map((id) => table[id]), running);
  assert.equal(pick("run", "fail", "wait"), "needs_input");
  assert.equal(pick("run", "fail"), "failed");
  assert.equal(pick("run", "idle"), "working");
  assert.equal(pick("idle"), undefined);
});
