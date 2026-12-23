import assert from "node:assert/strict";
import test from "node:test";


import {
  CHAT_HEIGHTS_STORAGE_KEY,
  RECYCLE_MIN_ROWS,
  bindHeightStorage,
  clearHeights,
  collectAlwaysLive,
  decideLiveRows,
  flushHeightPersist,
  forgetHeightMemory,
  getRowHeight,
  heightsFor,
  hostPaintsRows,
  noteChatWidth,
  placeAt,
  rowsToFill,
  setRowHeight,
  topOfPlace,
} from "../../../../lib/chat/history/message-window.ts";

function nodes(n) {
  return Array.from({ length: n }, (_, i) => ({ kind: "row", id: `m${i}` }));
}

function fill(chatKey, count, height) {
  for (let i = 0; i < count; i++) setRowHeight(chatKey, `m${i}`, height);
  return heightsFor(chatKey);
}

test("short lists stay fully mounted", () => {
  clearHeights();
  const heights = fill("short", 10, 80);
  const live = decideLiveRows({
    nodes: nodes(10),
    heights,
    scrollTop: 0,
    viewH: 200,
    always: new Set(),
    listLen: 10,
  });
  assert.equal(live, null);
  assert.ok(10 < RECYCLE_MIN_ROWS);
});

test("what is drawn follows the view, not the number of rows or whether they were measured", () => {
  const drawn = (n, heights) => decideLiveRows({
    nodes: nodes(n), heights, scrollTop: 100_000, viewH: 800, always: new Set(), listLen: n,
  }).size;
  clearHeights();
  const unmeasured = drawn(1_000, new Map());
  assert.equal(drawn(10_000, new Map()), unmeasured);
  // The view counts them as short ones (48 px), the overscan as average ones.
  assert.ok(unmeasured <= Math.ceil(800 / 48) + 2 * (1600 / 200 + 2), `${unmeasured} rows`);
  const measured = new Map(nodes(10_000).map((node) => [node.id, 100]));
  assert.equal(drawn(10_000, measured), drawn(2_000, measured));
});

test("rows not measured yet fill the view even when they turn out short", () => {
  for (const scrollTop of [Infinity, 4_000]) {
    const live = decideLiveRows({
      nodes: nodes(60), heights: new Map(), scrollTop, viewH: 480, overscan: 0, always: new Set(), listLen: 60, lead: 0,
    });
    assert.ok(live.size * 48 >= 480, `${live.size} rows of 48 px at ${scrollTop}`);
  }
});

test("a reader deep inside one tall row gets that row and its neighbours", () => {
  const heights = new Map(nodes(60).map((node) => [node.id, 100]));
  heights.set("m20", 50_000);
  const live = decideLiveRows({
    nodes: nodes(60), heights, scrollTop: 2_000 + 25_000, viewH: 800, always: new Set(), listLen: 60, lead: 0,
  });
  assert.deepEqual([...live], ["m20"]);
});

test("measured offscreen rows recycle; last and rail target stay live", () => {
  clearHeights();
  const n = 50;
  const heights = fill("win", n, 100);
  const last = `m${n - 1}`;
  const live = decideLiveRows({
    nodes: nodes(n),
    heights,
    scrollTop: 0,
    viewH: 200,
    always: new Set([last, "m40"]),
    listLen: n,
    overscan: 100,
    lead: 0,
  });
  assert.ok(live);
  assert.ok(live.has("m0"));
  assert.ok(live.has("m1"));
  assert.ok(live.has(last));
  assert.ok(live.has("m40"));
  assert.equal(live.has("m20"), false);
});

test("an opening paints the rows that fill the view, counted from the end", () => {
  clearHeights();
  const list = nodes(10);
  const heights = new Map([["m9", 300], ["m8", 300]]);
  // 300 + 300 measured, then rows never measured count as short ones (48).
  assert.equal(rowsToFill(list, heights, 700), 5);
  assert.equal(rowsToFill(list, heights, 600), 2);
  assert.equal(rowsToFill(list, heights, 100_000), 10);
  assert.equal(rowsToFill([], heights, 700), 0);
});

test("while a conversation opens only its last rows and the pinned ones paint", () => {
  clearHeights();
  const n = 60;
  const always = new Set(["m3"]);
  const live = decideLiveRows({
    nodes: nodes(n),
    heights: new Map(),
    scrollTop: Infinity,
    viewH: 800,
    always,
    listLen: n,
    tailRows: 5,
  });
  assert.deepEqual([...live].sort(), ["m3", "m55", "m56", "m57", "m58", "m59"].sort());
  // A short list, which the window mounts whole, opens the same way.
  const short = decideLiveRows({
    nodes: nodes(10),
    heights: new Map(),
    scrollTop: Infinity,
    viewH: 800,
    always: new Set(),
    listLen: 10,
    tailRows: 3,
  });
  assert.deepEqual([...short], ["m7", "m8", "m9"]);
  // Done opening, the window decides alone.
  const done = decideLiveRows({
    nodes: nodes(10),
    heights: new Map(),
    scrollTop: Infinity,
    viewH: 800,
    always: new Set(),
    listLen: 10,
    tailRows: Infinity,
  });
  assert.equal(done, null);
});

test("a view scrolled up mid-opening paints the rows it shows", () => {
  clearHeights();
  const n = 60;
  // Rows never measured stand at the estimate (200): with no lead, m10
  // spans 2000..2200, so a view at 2050 shows m10 and m11.
  const live = decideLiveRows({
    nodes: nodes(n),
    heights: new Map(),
    scrollTop: 2050,
    viewH: 300,
    always: new Set(),
    listLen: n,
    lead: 0,
    tailRows: 2,
  });
  // The last rows are far below it: they wait like any other off screen.
  assert.deepEqual([...live].sort(), ["m10", "m11"]);
});

test("a place holds while turns join or leave at either end", () => {
  const list = nodes(50);
  const heights = new Map(list.map((node, at) => [node.id, 100 + at]));
  const place = placeAt(list, heights, 1_234);
  assert.equal(topOfPlace(list, heights, place), 1_234);
  // The oldest rows go: the same row, as far into it, stands higher up.
  const gone = 100 + 101 + 102;
  assert.equal(topOfPlace(list.slice(3), heights, place), 1_234 - gone);
  assert.equal(topOfPlace([...list, { kind: "row", id: "new" }], heights, place), 1_234);
  assert.equal(topOfPlace([{ kind: "row", id: "older" }, ...list], heights, place), 1_234 + 200, "an unmeasured row stands at the estimate");
  assert.equal(topOfPlace(list.slice(40), heights, place), undefined, "its row is gone");
  assert.equal(topOfPlace(list, heights, null), Infinity, "the end is the end at any length");
});

test("height cache does not leak across chats", () => {
  clearHeights();
  setRowHeight("a", "m1", 40);
  setRowHeight("b", "m1", 90);
  assert.equal(getRowHeight("a", "m1"), 40);
  assert.equal(getRowHeight("b", "m1"), 90);
  assert.equal(heightsFor("c").get("m1"), undefined);
  clearHeights("a");
  assert.equal(getRowHeight("a", "m1"), undefined);
  assert.equal(getRowHeight("b", "m1"), 90);
});

test("first write is first; same height is same", () => {
  clearHeights();
  assert.equal(setRowHeight("t", "x", 12), "first");
  assert.equal(setRowHeight("t", "x", 12), "same");
  assert.equal(setRowHeight("t", "x", 18), "update");
});

test("hostPaintsRows matches on-screen singleton transcript", () => {
  assert.equal(hostPaintsRows(true, 0, false), true);
  assert.equal(hostPaintsRows(false, 0, false), false);
  assert.equal(hostPaintsRows(true, -1, false), false);
  assert.equal(hostPaintsRows(true, 0, true), false);
});

test("collectAlwaysLive pins last, streaming, compaction card, extras", () => {
  const byId = {
    m0: { status: "done" },
    m1: { status: "streaming" },
    card: { kind: "compaction", slot: "card" },
    tail: { status: "done" },
  };
  const live = collectAlwaysLive(
    ["m0", "m1", "card", "tail"],
    (id) => byId[id],
    ["rail"],
  );
  assert.ok(live.has("m1"));
  assert.ok(live.has("card"));
  assert.ok(live.has("tail"));
  assert.ok(live.has("rail"));
  assert.equal(live.has("m0"), false);
});

test("peer pane recycles with its own height bucket", () => {
  clearHeights();
  setRowHeight("sess-1", "m1", 40);
  setRowHeight("peer:s1", "m1", 90);
  assert.equal(getRowHeight("sess-1", "m1"), 40);
  assert.equal(getRowHeight("peer:s1", "m1"), 90);
  assert.equal(heightsFor("peer:s1").get("m1"), 90);
});

function memStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => {
      m.set(k, String(v));
    },
  };
}

test("height cache persists per chatKey and reloads after remount", () => {
  const store = memStorage();
  bindHeightStorage(store);
  clearHeights();
  setRowHeight("a", "m1", 40);
  setRowHeight("b", "m1", 90);
  noteChatWidth("a", 800);
  assert.deepEqual(JSON.parse(store.getItem(CHAT_HEIGHTS_STORAGE_KEY) || "{}"), {});
  flushHeightPersist();
  const blob = JSON.parse(store.getItem(CHAT_HEIGHTS_STORAGE_KEY));
  assert.equal(blob.a.h.m1, 40);
  assert.equal(blob.a.w, 800);
  assert.equal(blob.b.h.m1, 90);
  forgetHeightMemory();
  assert.equal(getRowHeight("a", "m1"), 40);
  assert.equal(getRowHeight("b", "m1"), 90);
  bindHeightStorage(null);
  clearHeights();
});

test("corrupt and non-numeric height cache is dropped", () => {
  const store = memStorage();
  bindHeightStorage(store);
  clearHeights();
  store.setItem(CHAT_HEIGHTS_STORAGE_KEY, "nope");
  forgetHeightMemory();
  assert.equal(heightsFor("a").size, 0);
  store.setItem(
    CHAT_HEIGHTS_STORAGE_KEY,
    JSON.stringify({ a: { h: { m1: "tall", m2: 20, m3: NaN, m4: -1 } } }),
  );
  forgetHeightMemory();
  assert.equal(getRowHeight("a", "m1"), undefined);
  assert.equal(getRowHeight("a", "m2"), 20);
  assert.equal(getRowHeight("a", "m3"), undefined);
  assert.equal(getRowHeight("a", "m4"), undefined);
  bindHeightStorage(null);
  clearHeights();
});

test("known container width change keeps heights as estimates", () => {
  const store = memStorage();
  bindHeightStorage(store);
  clearHeights();
  setRowHeight("keep", "m1", 40);
  setRowHeight("wide", "m1", 90);
  noteChatWidth("keep", 800);
  noteChatWidth("wide", 800);
  flushHeightPersist();
  forgetHeightMemory();
  assert.equal(noteChatWidth("wide", 1000), true);
  assert.equal(getRowHeight("wide", "m1"), 90);
  assert.equal(noteChatWidth("wide", 1000), false);
  assert.equal(getRowHeight("keep", "m1"), 40);
  bindHeightStorage(null);
  clearHeights();
});

test("unknown width does not drop persisted heights", () => {
  const store = memStorage();
  bindHeightStorage(store);
  clearHeights();
  setRowHeight("a", "m1", 40);
  flushHeightPersist();
  forgetHeightMemory();
  assert.equal(noteChatWidth("a", 0), false);
  assert.equal(getRowHeight("a", "m1"), 40);
  assert.equal(noteChatWidth("a", 800), false);
  assert.equal(getRowHeight("a", "m1"), 40);
  bindHeightStorage(null);
  clearHeights();
});

// ── The transcript around a compaction: the compaction row, the originals
// it covers (drawn like any row), event dividers and pending rows, rendered through
// the real MessageList. Loaded lazily so the pure tests above stay DOM-free.
async function loadTranscript() {
  const { installLoader } = await import("../../../_support/load.mjs");
  const { installDom, render } = await import("../../../_support/dom.mjs");
  installLoader();
  installDom({ pathname: "/chat", media: (query) => query.includes("prefers-reduced-motion: reduce") });
  const { createElement } = await import("react");
  const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
  const { MessageList: List } = await import("../../../../components/chat/messages/list/message-list.tsx");
  // The list asks useAgents whether this is an always-on conversation.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const MessageList = (props) => createElement(QueryClientProvider, { client }, createElement(List, props));
  const { useSessionStore } = await import("../../../../lib/session-store/index.ts");
  const { loadSessionData } = await import("../../../../lib/runtime-bridge/session/conversations.ts");
  const { runtimeState } = await import("../../../../lib/runtime-bridge/state.ts");
  return { createElement, render, MessageList, useSessionStore, loadSessionData, runtimeState };
}
const transcript = loadTranscript();

/** The kind the server sends with each row (transcript/rows.py). */
const kindOf = (row) => row.rowKind ?? (row.role !== "system" ? row.role
  : row.slot === "card" ? "compaction_card" : row.kind ? "system_event" : "system_text");
function seedTranscript(useSessionStore, given, extra = {}) {
  const rows = given.map((row) => ({ ...row, rowKind: kindOf(row) }));
  useSessionStore.setState({
    currentSessionId: "mw", activeChatKey: "mw", runningTasks: {},
    rowsByView: { mw: Object.fromEntries(rows.map((row) => [row.id, row])) },
    messageOrder: { mw: rows.map((row) => row.id) },
    ...extra,
  });
}
const T = 1_700_000_000;
const compactedRows = () => [
  { id: "u1", role: "user", content: "first question", timestamp: T, coveredBy: "card" },
  { id: "a1", role: "assistant", content: "first answer", status: "done", timestamp: T, coveredBy: "card" },
  { id: "card", role: "system", kind: "compaction", slot: "card", summarisedCount: 2,
    content: "Summary of the **early** talk", timestamp: T },
  { id: "u2", role: "user", content: "second question", timestamp: T },
  { id: "a2", role: "assistant", content: "second answer", status: "done", timestamp: T },
  { id: "u3", role: "user", content: "third question", timestamp: T },
  { id: "a3", role: "assistant", content: "third answer", status: "done", timestamp: T },
];

test("a compaction leaves its covered originals in place and keeps them on the rail", async () => {
  const { createElement, render, MessageList, useSessionStore } = await transcript;
  seedTranscript(useSessionStore, compactedRows());
  const view = await render(createElement(MessageList));
  const $ = (selector) => view.container.querySelector(selector);
  try {
    assert.equal($(".compaction-orig-fold"), null);
    assert.equal($(".covered-turn"), null);
    assert.ok($('.message.user[data-msg-id="u1"]'));
    assert.ok($('.message.assistant[data-msg-id="a1"]'));
    const ticks = () => [...view.container.querySelectorAll(".msg-rail-dash")].map((el) => el.getAttribute("aria-label"));
    assert.deepEqual(ticks(), ["first question", "second question", "third question"]);
    // Where the compaction ran: inert count text, then the summary toggle.
    const bar = $(".compaction-card-bar");
    assert.equal(bar.querySelector(".compaction-card-info").tagName, "SPAN");
    assert.match(bar.querySelector(".compaction-card-info").textContent, /^Compacted 2 earlier messages/);
  } finally { await view.unmount(); }
});

test("the compaction summary is closed until its toggle opens it, then shows in full", async () => {
  const { createElement, render, MessageList, useSessionStore } = await transcript;
  seedTranscript(useSessionStore, compactedRows());
  const view = await render(createElement(MessageList));
  const $ = (selector) => view.container.querySelector(selector);
  try {
    const toggle = $(".compaction-card-bar button.compaction-summary-toggle");
    assert.equal(toggle.textContent, "Show summary");
    assert.equal($(".compaction-card-md"), null);
    await view.act(() => toggle.click());
    assert.ok($(".message.compaction-card .compaction-card-md strong"));
    assert.equal(toggle.textContent, "Hide summary");
    assert.equal($(".compaction-card-more"), null);
    await view.act(() => toggle.click());
    assert.equal(toggle.getAttribute("aria-expanded"), "false");
    assert.equal($(".compaction-card-md"), null);
    assert.equal(toggle.textContent, "Show summary");
  } finally { await view.unmount(); }
});

test("a compacted conversation shows its compaction row and no divider where the compaction ran", async () => {
  const { createElement, render, MessageList, useSessionStore } = await transcript;
  seedTranscript(useSessionStore, compactedRows());
  const view = await render(createElement(MessageList));
  try {
    const row = view.container.querySelectorAll('.message.compaction-row[data-msg-id="card"]');
    assert.equal(row.length, 1);
    assert.ok(row[0].querySelector(".compaction-card-bar"));
    assert.equal(view.container.querySelector(".message.system-event"), null);
    assert.doesNotMatch(view.container.textContent, /Context compacted/);
  } finally { await view.unmount(); }
});

test("a system event is a centred divider with no timestamp column", async () => {
  const { createElement, render, MessageList, useSessionStore } = await transcript;
  seedTranscript(useSessionStore, [
    { id: "u1", role: "user", content: "first question", timestamp: T },
    { id: "ev", role: "system", rowKind: "system_event", kind: "compaction",
      content: "Context compaction failed", status: "done", timestamp: T },
  ]);
  const view = await render(createElement(MessageList));
  try {
    const divider = view.container.querySelector('.message.system-event[data-msg-id="ev"]');
    assert.match(divider.querySelector(".system-event-text").textContent, /^Context compaction failed/);
    assert.equal(divider.querySelectorAll(".system-event-rule").length, 2);
    assert.equal(divider.querySelector(".message-actions-footer"), null);
  } finally { await view.unmount(); }
});

test("a compaction failure splits its headline and expands error details on click", async () => {
  const { createElement, render, MessageList, useSessionStore } = await transcript;
  seedTranscript(useSessionStore, [
    { id: "u1", role: "user", content: "first question", timestamp: T },
    { id: "ev_err", role: "system", rowKind: "system_event", kind: "compaction",
      content: "Context compaction failed: rate limit exceeded", status: "error", timestamp: T },
  ]);
  const view = await render(createElement(MessageList));
  try {
    const divider = view.container.querySelector('.message.system-event[data-msg-id="ev_err"]');
    assert.equal(divider.getAttribute("data-tone"), "error");
    assert.equal(divider.querySelector(".system-event-text").textContent, "Context compaction failed");
    assert.equal(divider.querySelector(".compaction-error-detail"), null);
    const toggle = divider.querySelector("button.system-event-toggle");
    assert.equal(toggle.textContent, "Details");
    await view.act(() => toggle.click());
    assert.equal(divider.querySelector(".compaction-error-detail").textContent, "rate limit exceeded");
    assert.equal(toggle.textContent, "Hide details");
  } finally { await view.unmount(); }
});

test("transient system rows and the pending reply show a timestamp", async () => {
  const { createElement, render, MessageList, useSessionStore } = await transcript;
  seedTranscript(useSessionStore, [
    { id: "s1", role: "system", content: "/goal status: none", status: "done", timestamp: T },
    { id: "u9", role: "user", content: "go", timestamp: T },
  ], { runningTasks: { mw: { msg_id: "u9", started_at: T } } });
  const view = await render(createElement(MessageList));
  try {
    assert.ok(view.container.querySelector('.message.system[data-msg-id="s1"] .message-timestamp'));
    const pending = view.container.querySelector(".pending-standalone .pending-body");
    assert.ok(pending.querySelector(".message-timestamp"));
    // The empty reply's action row holds its place under it, unseen.
    assert.equal(view.container.querySelector(".pending-standalone .message-actions-footer").getAttribute("aria-hidden"), "true");
  } finally { await view.unmount(); }
});

test("no pending reply is shown once the last row is not the user's", async () => {
  const { createElement, render, MessageList, useSessionStore } = await transcript;
  seedTranscript(useSessionStore, [
    { id: "u9", role: "user", content: "go", timestamp: T },
    { id: "a9", role: "assistant", content: "", status: "streaming", timestamp: T },
  ], { runningTasks: { mw: { msg_id: "u9", started_at: T } } });
  const view = await render(createElement(MessageList));
  try {
    assert.equal(view.container.querySelector(".pending-standalone"), null);
  } finally { await view.unmount(); }
});



test("the first screen at the end reads the same heights regardless of older history", () => {
  const readsToOpen = n => {
    const reads = [];
    const heights = { get(id) { reads.push(id); return undefined; } };
    const live = decideLiveRows({
      nodes: nodes(n), heights, listLen: n,
      scrollTop: Infinity, viewH: 800, tailRows: 2, always: new Set(["m1"]),
    });
    assert.deepEqual([...live], ["m1", "m" + (n - 2), "m" + (n - 1)]);
    return reads.length;
  };
  assert.equal(readsToOpen(10_000), readsToOpen(100));
});
