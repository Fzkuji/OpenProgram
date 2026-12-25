// A private chat leaves only its id in the browser's storage, is counted and
// shown by no list, and ends when no tab holds it.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
installLoader({ stubs: { "@/lib/i18n": STUBS.i18n } });

const storage = new Map();
globalThis.window ??= { addEventListener() {}, dispatchEvent() {} };
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key) => storage.get(key) ?? null,
  setItem: (key, value) => { storage.set(key, String(value)); },
  removeItem: (key) => { storage.delete(key); },
  key: (index) => [...storage.keys()][index] ?? null,
  get length() { return storage.size; },
} });

const { isPrivateChat, privateChats, setPrivateChat, subscribePrivateChats, withoutPrivateChats } =
  await import("../../lib/chat/private-chats.ts");
const { conversationRows, writeConversations } = await import("../../lib/session-store/conversation-table.ts");
const { ConversationView, conversationTotals } = await import("../../lib/session-store/conversation-views.ts");
const { conversationSummary } = await import("../../lib/session-store/conversation-summary.ts");

test("the ids are stored, and one that ends leaves the storage", () => {
  let told = 0;
  const stop = subscribePrivateChats(() => { told += 1; });
  setPrivateChat("p", true);
  setPrivateChat("p", true);
  assert.equal(told, 1);
  assert.equal(isPrivateChat("p"), true);
  assert.equal(storage.get("openprogram.private-chats"), '["p"]');
  assert.equal(privateChats(), privateChats(), "one set until it changes");
  assert.deepEqual(withoutPrivateChats({ p: "secret", a: "draft" }), { a: "draft" });
  setPrivateChat("p", false);
  assert.equal(storage.has("openprogram.private-chats"), false);
  const entries = { a: 1 };
  assert.equal(withoutPrivateChats(entries), entries);
  stop();
});

test("no view, total or row list has a private chat", () => {
  const table = {};
  writeConversations(table, [{ id: "a", title: "A", updated_at: 1 }, { id: "p", title: "P", updated_at: 2, private: true, unread: true }]);
  const view = new ConversationView({
    fields: ["updated_at"], groupOf: () => "main", compare: (a, b) => (b.updated_at || 0) - (a.updated_at || 0),
  });
  view.sync(table);
  assert.deepEqual((view.content.groups.get("main")?.rows ?? []).map((row) => row.id), ["a"]);
  assert.equal(conversationTotals(table).count, 1);
  assert.deepEqual(conversationRows(table).map((row) => row.id), ["a"]);
  writeConversations(table, [], ["p"]);
  assert.equal(conversationTotals(table).count, 1);
});

test("its summary has a fixed name and no preview", () => {
  const row = conversationSummary({ id: "p", title: "what it says", preview: "what it says", private: true });
  assert.deepEqual([row.title, row.preview, row.private], ["Private chat", null, true]);
});
