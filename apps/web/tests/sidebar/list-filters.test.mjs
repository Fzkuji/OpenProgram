import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";
installLoader({});
const { ConversationView, conversationTotals } = await import("../../lib/session-store/conversation-views.ts");
const {
  listView,
  listSections,
  PINNED_CHATS,
  pinnedProjectKey,
  isPinnedProjectKey,
  projectIdFromGroupKey,
} = await import("../../components/sidebar/sessions/sections.ts");
const { groupCounts, groupState } = await import("../../components/sidebar/sessions/state-dot.tsx");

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
  const sections = listSections(content, { ...query, groupBy: "state", text: (en) => en,
    labels: { waiting: "Waiting", failed: "Failed", working: "Running", completed: "Done" } });
  assert.deepEqual(sections.map(({ label, rows }) => [label, rows.map(({ id }) => id).sort()]),
    [["Waiting", ["wait"]], ["Failed", ["fail"]], ["Running", ["run", "runnew"]], ["Done", ["idle", "new", "seen"]]]);
});

test("by project, a pinned chat carries its project card in Pinned and stays inside whole-pinned projects", () => {
  const pinned = { ...table, idle: { ...table.idle, pinned: true } };

  // Unpinned project: individually pinned chat gets its own project-scoped group in Pinned.
  const partialGroups = new ConversationView(listView({ ...query, groupBy: "project" })).sync(pinned).groups;
  const pinnedKey = pinnedProjectKey("p");
  assert.equal(isPinnedProjectKey(pinnedKey), true);
  assert.equal(projectIdFromGroupKey(pinnedKey), "p");
  assert.equal(projectIdFromGroupKey("p"), "p");
  assert.deepEqual([...partialGroups.keys()].sort(), [pinnedKey, "p"]);
  assert.deepEqual(partialGroups.get(pinnedKey).rows.map(({ id }) => id), ["idle"]);
  assert.ok(!partialGroups.get("p").rows.some(({ id }) => id === "idle"));

  // Whole-pinned project: pinning the whole project = pinning all its sessions,
  // so individually pinned chats stay inside that project's single group (sorted first).
  const wholeGroups = new ConversationView(listView({
    ...query,
    groupBy: "project",
    isPinnedProject: (id) => id === "p",
  })).sync(pinned).groups;
  assert.deepEqual([...wholeGroups.keys()], ["p"]);
  assert.equal(wholeGroups.get("p").rows[0].id, "idle");

  // Fallback when project is unknown (e.g. before projects load): still preserved in PINNED_CHATS.
  const unknownGroups = new ConversationView(listView({
    ...query,
    groupBy: "project",
    projectOf: () => null,
  })).sync(pinned).groups;
  assert.deepEqual(unknownGroups.get(PINNED_CHATS).rows.map(({ id }) => id), ["idle"]);
});

test("a group's mark is its most urgent state", () => {
  const pick = (...names) => groupState(names.map((id) => table[id]), running);
  assert.equal(pick("run", "fail", "wait"), "needs_input");
  assert.equal(pick("run", "fail"), "failed");
  assert.equal(pick("run", "idle"), "working");
  assert.equal(pick("idle"), undefined);
});

test("groupCounts counts running and needs_input chats in one pass", () => {
  const count = (...names) => groupCounts(names.map((id) => table[id]), running);
  assert.deepEqual(count("run", "runnew", "wait", "fail", "new", "idle", "old"), { running: 2, attention: 1 });
  assert.deepEqual(count("fail", "new", "idle"), { running: 0, attention: 0 });
  assert.deepEqual(groupCounts([table.wait], new Set(["wait"])), { running: 0, attention: 1 });
});
