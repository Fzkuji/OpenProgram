// The conversation table keeps a log of what changed, and its views take in
// those changes one by one: a view brought up to date reads only what changed,
// and equals one made from scratch.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";
installLoader({});

const { LOG_LIMIT, conversationChanges, tableVersion, writeConversations } = await import("../../lib/session-store/conversation-table.ts");
const { ConversationView, conversationTotals, recentConversations } = await import("../../lib/session-store/conversation-views.ts");

const byTime = {
  fields: ["title", "updated_at", "pinned", "archived", "group", "sort_at"],
  groupOf: (row) => row.archived ? null : row.group || "main",
  compare: (a, b) => Number(!!b.pinned) - Number(!!a.pinned) || (b.updated_at || 0) - (a.updated_at || 0),
  marked: (row) => !!row.pinned,
};
const filled = (...rows) => {
  const table = {};
  writeConversations(table, rows);
  return table;
};
const ids = (view, key = "main") => (view.content.groups.get(key)?.rows ?? []).map((row) => row.id);
const row = (id, updated_at, more = {}) => ({ id, title: id, updated_at, ...more });

test("the table keeps its object, replaces rows whole and logs each change", () => {
  const table = filled(row("a", 1), row("b", 2));
  const before = tableVersion(table);
  const a = table.a;
  assert.deepEqual(writeConversations(table, [{ ...a }]), { changed: false, membership: false }, "the same row again is no change");
  assert.equal(table.a, a);
  assert.deepEqual(writeConversations(table, [row("a", 3)]), { changed: true, membership: false });
  assert.deepEqual(writeConversations(table, [row("c", 4)], ["b", "gone"]), { changed: true, membership: true });
  assert.deepEqual(Object.keys(table).sort(), ["a", "c"]);
  assert.deepEqual(conversationChanges(table, before).map(({ id, before: was, after }) => [id, was?.updated_at, after?.updated_at]).sort(),
    [["a", 1, 3], ["b", 2, undefined], ["c", undefined, 4]]);
  assert.deepEqual(conversationChanges(table, tableVersion(table)), []);
  for (let index = 0; index <= LOG_LIMIT * 2; index++) writeConversations(table, [row("a", 10 + index)]);
  assert.equal(conversationChanges(table, before), null, "further back than the log goes: read it all");
});

test("a change moves one row and leaves the other groups as they are", () => {
  const table = filled(row("a", 5), row("b", 4), row("c", 3), row("x", 9, { group: "other" }));
  let placed = 0;
  const view = new ConversationView({ ...byTime, groupOf: (r) => { placed += 1; return byTime.groupOf(r); } });
  const before = view.sync(table);
  assert.deepEqual(ids(view), ["a", "b", "c"]);
  const other = view.content.groups.get("other");
  placed = 0;
  writeConversations(table, [row("c", 6)]);
  assert.notEqual(view.sync(table), before);
  assert.deepEqual(ids(view), ["c", "a", "b"]);
  assert.equal(view.content.groups.get("other"), other);
  assert.equal(placed, 1, "only the changed row is read");
  const settled = view.sync(table);
  writeConversations(table, [{ ...table.a, preview: "not one of the view's fields" }]);
  assert.equal(view.sync(table), settled);
  assert.equal(view.indexIn(view.content.groups.get("main").rows, "b"), 2);
  assert.equal(view.indexIn(view.content.groups.get("main").rows, "x"), -1);
});

test("any run of changes leaves a view equal to one made from scratch", () => {
  let seed = 7;
  const random = (n) => (seed = (seed * 1103515245 + 12345) % 2147483648) % n;
  const table = {};
  const live = new ConversationView(byTime);
  for (let step = 0; step < 600; step++) {
    const id = `c${random(40)}`;
    if (random(6) === 0) writeConversations(table, [], [id]);
    else writeConversations(table, [row(id, random(20), { pinned: random(5) === 0, archived: random(7) === 0, group: random(3) ? "" : "g" })]);
    if (random(3)) continue;
    live.sync(table);
    const fresh = new ConversationView(byTime);
    fresh.sync(table);
    assert.equal(live.content.size, fresh.content.size);
    assert.deepEqual([...live.content.groups.keys()].sort(), [...fresh.content.groups.keys()].sort());
    for (const [key, group] of live.content.groups) {
      const times = (rows) => rows.map((r) => `${!!r.pinned}:${r.updated_at}`);
      assert.deepEqual(times(group.rows), times(fresh.content.groups.get(key).rows));
      assert.deepEqual(new Set(group.rows), new Set(fresh.content.groups.get(key).rows));
      assert.deepEqual(group.marked, group.rows.filter((r) => r.pinned));
    }
  }
});

test("held, rows keep their places as activity re-sorts them; released, they sort again", () => {
  const table = filled(row("a", 5), row("b", 4), row("c", 3));
  const view = new ConversationView(byTime);
  view.sync(table);
  view.hold(true);
  writeConversations(table, [row("c", 9)]);
  view.sync(table);
  assert.deepEqual(ids(view), ["a", "b", "c"]);
  assert.equal(view.content.groups.get("main").rows[2].updated_at, 9, "the row itself is the new one");
  writeConversations(table, [row("n", 8)], ["b"]);
  view.sync(table);
  assert.deepEqual(ids(view), ["n", "a", "c"], "a new conversation takes its sorted place and a gone one is dropped");
  writeConversations(table, [row("a", 5, { pinned: true })]);
  view.sync(table);
  assert.deepEqual(ids(view), ["a", "n", "c"], "what the user pins moves at once");
  let told = 0;
  view.subscribe(() => { told += 1; });
  view.hold(false);
  assert.equal(told, 1, "whoever shows it is told: no change of the table says so");
  assert.deepEqual(ids(view), ["a", "c", "n"]);
});

test("a view starts over when its time is up", () => {
  const table = filled(row("a", 100), row("b", 50));
  let now = 110;
  const view = new ConversationView({ ...byTime, groupOf: (r) => r.updated_at + 100 < now ? null : "main", until: (r) => r.updated_at + 100 });
  view.sync(table, now);
  assert.deepEqual(ids(view), ["a", "b"]);
  now = 151;
  view.sync(table, now);
  assert.deepEqual(ids(view), ["a"]);
});

test("touch places the rows again whose state outside the table changed", () => {
  const table = filled(row("a", 2), row("b", 1));
  const running = new Set();
  const view = new ConversationView({ ...byTime, groupOf: (r) => running.has(r.id) ? "running" : "main" });
  view.sync(table);
  running.add("b");
  view.touch(["b", "unknown"]);
  assert.deepEqual([ids(view), ids(view, "running")], [["a"], ["b"]]);
});

test("totals and the recent list follow the table and keep what did not change", () => {
  const table = filled(row("a", 1, { unread: true, group: "Work" }), row("b", 3, { archived: true, unread: true }), row("c", 2, { status: "needs_input" }));
  const first = conversationTotals(table);
  assert.deepEqual([first.count, first.archived, first.needsInput, [...first.unread], first.groups], [3, 1, 1, ["a"], ["Work"]]);
  assert.deepEqual(recentConversations(table).map((r) => r.id), ["c", "a"]);
  writeConversations(table, [{ ...table.a, title: "renamed" }, { ...table.c, status: "", group: "Home" }]);
  const second = conversationTotals(table);
  assert.equal(second.unread, first.unread, "the same set while nobody's unread changed");
  assert.deepEqual([second.needsInput, second.groups], [0, ["Home", "Work"]]);
  writeConversations(table, [{ ...table.a, unread: false, group: "" }]);
  const third = conversationTotals(table);
  assert.deepEqual([third.unread.size, third.groups], [0, ["Home"]]);
  assert.equal(conversationTotals(filled()).count, 0);
});

test("the totals name the computers that have chats, and only those", () => {
  const table = filled(row("a", 1), row("b", 2, { machine_id: "omen" }), row("c", 3, { machine_id: "omen" }), row("d", 4, { machine_id: "old", archived: true }));
  const first = conversationTotals(table).machines;
  assert.deepEqual([...first].sort(), ["local", "omen"]);
  writeConversations(table, [{ ...table.b, archived: true }]);
  assert.equal(conversationTotals(table).machines, first, "the same set while each computer keeps a chat");
  writeConversations(table, [{ ...table.c, archived: true }, { ...table.d, archived: false }]);
  assert.deepEqual([...conversationTotals(table).machines].sort(), ["local", "old"]);
});
