// Closing the tab of a private chat ends it, unless another window shows it;
// the server is told what is open on every connection, so that a chat goes on
// after a restart.
import assert from "node:assert/strict";
import test, { mock } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";

const store = (name) => [
  "const listeners = new Set();",
  `const state = (globalThis.${name} = { value: {} });`,
  "const use = (pick) => pick(state.value);",
  "use.getState = () => state.value;",
  "use.subscribe = (fn) => { listeners.add(fn); return () => listeners.delete(fn); };",
  "state.set = (next) => { const before = state.value; state.value = { ...before, ...next }; for (const fn of listeners) fn(state.value, before); };",
];
installLoader({ stubs: {
  "@/lib/i18n": STUBS.i18n,
  "@/lib/net/ws/socket": "export const getSocket = () => globalThis.__socket;",
  "@/lib/net/ws/ws-request": "export const wsRequest = (...args) => globalThis.__request(...args);",
  "@/lib/session-store": [...store("__session"), "export const useSessionStore = use;"].join("\n"),
  "@/lib/tabs/center-tabs-store": [...store("__tabs"), "export const useCenterTabs = use;"].join("\n"),
  "@/lib/tabs/center-tabs-persistence": "export const centerTabsStorageKey = () => 'centerTabs:w1';",
  "@/lib/tabs/navigation/session-history": "export const sessionHistory = () => ({ entries: [] });",
} });

const storage = new Map();
globalThis.window ??= { addEventListener() {}, dispatchEvent() {} };
globalThis.WebSocket ??= { OPEN: 1 };
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => { storage.set(key, String(value)); },
  removeItem: (key) => { storage.delete(key); }, key: (index) => [...storage.keys()][index] ?? null,
  get length() { return storage.size; },
} });

const { isPrivateChat, setPrivateChat } = await import("../../lib/chat/private-chats.ts");
const { watchPrivateChats } = await import("../../lib/chat/private-chat-end.ts");
const tab = (sessionId) => ({ kind: "session", id: sessionId, sessionId });

test("what is open is told, and only a chat no window shows is ended", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  const told = [];
  const asked = [];
  let answer = "open";
  globalThis.__socket = { readyState: 1, send: (frame) => told.push(JSON.parse(frame)) };
  globalThis.__request = async (action, payload) => { asked.push([action, payload]); return { status: answer }; };
  globalThis.__session.set({ wsStatus: "closed" });
  globalThis.__tabs.set({ tabs: [tab("a"), tab("p")] });
  setPrivateChat("p", true);
  const stop = watchPrivateChats();
  assert.deepEqual(told, [{ action: "private_chats_open", session_ids: ["p"] }]);
  // The server restarted: the new connection hears it again.
  globalThis.__session.set({ wsStatus: "open" });
  assert.equal(told.length, 2);

  const close = async () => {
    globalThis.__tabs.set({ tabs: [tab("a")] });
    mock.timers.tick(5000);
    await new Promise((resolve) => setImmediate(resolve));
  };
  await close();
  assert.deepEqual(told.at(-1).session_ids, []);
  assert.deepEqual(asked, [["delete_session", { session_id: "p", unless_open: true }]]);
  assert.equal(isPrivateChat("p"), true, "another window still shows it");

  answer = "deleted";
  globalThis.__tabs.set({ tabs: [tab("a"), tab("p")] });
  await close();
  assert.equal(asked.length, 2);
  assert.equal(isPrivateChat("p"), false);
  stop();
  mock.timers.reset();
});

test("the phone lists the open private chats that have a message", async () => {
  const { openPrivateChats } = await import("../../lib/chat/private-chat-end.ts");
  const tabs = [tab("a"), tab("p"), { ...tab("new"), draft: true }, tab("q"), { kind: "web", id: "w" }];
  assert.deepEqual(openPrivateChats(tabs, new Set(["p", "q", "new", "closed"])), ["q", "p"]);
});
