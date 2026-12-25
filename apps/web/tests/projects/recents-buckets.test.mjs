// Recency bucketing shared by the sidebar Recents list and the /chats page:
// both bucket by last activity on calendar days, never by creation time.
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader({
  replace: {
    "/lib/chat/transcript/message-attachments.ts": "export const parseAttachments = (text) => ({ text, attachments: [] });",
    "/lib/runtime-bridge/session/session-load.ts": "export const sendRuntimeCommand = () => true;",
  },
});

const { activityTs, bucketKey } = await import("../../components/sidebar/sessions/helpers.ts");
const { listSections, listView } = await import("../../components/sidebar/sessions/sections.ts");
const { ConversationView } = await import("../../lib/session-store/conversation-views.ts");
const tableOf = (rows) => Object.fromEntries(rows.map((row) => [row.id, row]));

const at = (y, m, d, h = 12) => Math.floor(new Date(y, m - 1, d, h).getTime() / 1000);

describe("bucketKey", () => {
  const now = at(2026, 7, 31, 10);

  test("the same calendar day is today", () => {
    assert.equal(bucketKey(at(2026, 7, 31, 1), now), "today");
  });

  test("yesterday evening is not today even though it is under 24 hours ago", () => {
    assert.equal(bucketKey(at(2026, 7, 30, 20), now), "past7");
    assert.equal(bucketKey(at(2026, 7, 25), now), "past7");
  });

  test("past seven days, chats bucket by month in the current year and by year before it", () => {
    assert.equal(bucketKey(at(2026, 7, 10), now), "m-2026-6");
    assert.equal(bucketKey(at(2026, 5, 1), now), "m-2026-4");
    assert.equal(bucketKey(at(2025, 11, 20), now), "y-2025");
  });

  test("an old conversation that was active today buckets as today", () => {
    const conversation = { created_at: at(2026, 1, 1), updated_at: at(2026, 7, 31, 9) };
    assert.equal(bucketKey(activityTs(conversation), now), "today");
  });
});

describe("activityTs", () => {
  test("prefers updated_at and falls back to created_at, then 0", () => {
    assert.equal(activityTs({ created_at: 5, updated_at: 9 }), 9);
    assert.equal(activityTs({ created_at: 111 }), 111);
    assert.equal(activityTs({}), 0);
  });
});

describe("the list's sections", () => {
  const today = new Date(2026, 8, 6).getTime() / 1000;
  const now = today + 12 * 3600;
  const items = [
    { id: "old", created_at: now - 20 * 86400 },
    { id: "today", created_at: now },
    { id: "pin", created_at: now, pinned: true },
  ];
  const labels = { pinned: "Pinned", today: "Today", past7: "Last 7 days", recents: "Recents", working: "Working", completed: "Completed" };
  const query = {
    groupBy: "none", status: "active", source: "all", lastActivity: "all", sort: "recency", sortDirection: "desc",
    onlyIn: null, projectOf: () => null, isRunning: () => false, today,
  };
  const sections = (rows, changes = {}) => {
    const q = { ...query, ...changes };
    const view = new ConversationView(listView(q));
    return listSections(view.sync(tableOf(rows)), { ...q, text: (en) => en, labels });
  };
  const shape = (rows, changes) => sections(rows, changes).map((s) => [s.label, s.rows.map((c) => c.id)]);
  const ids = (rows, changes) => sections(rows, changes).flatMap((s) => s.rows.map((c) => c.id));

  test("pinned conversations come first and date groups follow the sort direction", () => {
    assert.deepEqual(shape(items, { sortDirection: "asc" }), [["Pinned", ["pin"]], ["August", ["old"]], ["Today", ["today"]]]);
    assert.deepEqual(shape(items), [["Pinned", ["pin"]], ["Today", ["today"]], ["August", ["old"]]]);
  });

  test("by state: what runs, then the rest", () => {
    assert.deepEqual(shape(items, { groupBy: "state", isRunning: (id) => id === "old" }), [["Working", ["old"]], ["Completed", ["pin", "today"]]]);
    assert.deepEqual(shape(items, { groupBy: "flat" }), [["Recents", ["pin", "today", "old"]]]);
  });

  test("status, source and last activity leave conversations out", () => {
    const at = Date.now() / 1000;
    const rows = [
      { id: "plain", updated_at: at - 60 },
      { id: "codex", harness: "codex", updated_at: at - 120 },
      { id: "telegram", channel: "telegram", updated_at: at - 3 * 86400 },
      { id: "archived", archived: true, updated_at: at - 10 },
    ];
    const flat = { groupBy: "flat" };
    assert.deepEqual(ids(rows, flat), ["plain", "codex", "telegram"]);
    assert.deepEqual(ids(rows, { ...flat, status: "archived" }), ["archived"]);
    assert.deepEqual(ids(rows, { ...flat, status: "all" }), ["archived", "plain", "codex", "telegram"]);
    assert.deepEqual(ids(rows, { ...flat, source: "openprogram" }), ["plain"]);
    assert.deepEqual(ids(rows, { ...flat, source: "external" }), ["codex"]);
    assert.deepEqual(ids(rows, { ...flat, source: "channel" }), ["telegram"]);
    assert.deepEqual(ids(rows, { ...flat, lastActivity: "1d" }), ["plain", "codex"]);
    assert.deepEqual(ids(rows, { ...flat, onlyIn: (row) => row.id !== "plain" }), ["codex", "telegram"]);
  });

  test("title and creation sort, and a chat dragged to a place in its project", () => {
    const rows = [
      { id: "x", title: "Beta", created_at: 1, updated_at: 30 },
      { id: "y", title: "Alpha", created_at: 3, updated_at: 20 },
      { id: "z", title: "Gamma", created_at: 2, updated_at: 10 },
    ];
    assert.deepEqual(ids(rows, { groupBy: "flat", sort: "title", sortDirection: "asc" }), ["y", "x", "z"]);
    assert.deepEqual(ids(rows, { groupBy: "flat", sort: "created" }), ["y", "z", "x"]);
    const placed = rows.map((row) => row.id === "z" ? { ...row, sort_at: 25, sort_since: 10 } : row);
    const inProject = (list) => {
      const view = new ConversationView(listView({ ...query, groupBy: "project", projectOf: () => "p" }));
      return view.sync(tableOf(list)).groups.get("p").rows.map((row) => row.id);
    };
    assert.deepEqual(inProject(placed), ["x", "z", "y"]);
    assert.deepEqual(inProject(placed.map((row) => row.id === "z" ? { ...row, updated_at: 11 } : row)), ["x", "y", "z"],
      "its own next activity ends the placement");
  });
});
