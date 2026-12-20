// Opening a conversation acts on the click itself: one this client already
// holds becomes current at once (drawn from its rows, no read here); any other
// is asked for.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";

const state = globalThis.__preload = { sent: [], pages: {}, order: {}, current: null, made: [], conversations: {}, status: {}, listeners: new Set() };
installLoader({ stubs: {
  "@/lib/chat/history/session-history": "export const holdsHistoryWindow=p=>!!p; export const useSessionHistory={getState:()=>({pages:globalThis.__preload.pages})};",
  "@/lib/runtime-bridge/session/session-load": "export const requestSessionLoad=p=>{globalThis.__preload.sent.push(p);globalThis.__preload.status[p.session_id]='loading';return true;};",
  "@/lib/machines/store": "export const LOCAL_ID='local';",
  "@/lib/session-store": "export const useSessionStore={subscribe:f=>{globalThis.__preload.listeners.add(f);return ()=>globalThis.__preload.listeners.delete(f);},getState:()=>({conversations:globalThis.__preload.conversations,transcriptReadStatus:globalThis.__preload.status,messageOrder:globalThis.__preload.order,currentSessionId:globalThis.__preload.current,setCurrentConv:id=>{globalThis.__preload.made.push(id);globalThis.__preload.current=id;}})};",
  "@/lib/tabs/center-tabs-store": "export const isDraftSession=id=>id.startsWith('draft');",
} });
const { preloadSession, readAheadOfOpening, sessionHeld } = await import("../../lib/tabs/navigation/preload-session.ts");

beforeEach(() => Object.assign(state, { sent: [], pages: {}, order: {}, current: null, made: [], conversations: {}, status: {} }));

test("a conversation not held yet is read on the click", () => {
  preloadSession("s1");
  assert.deepEqual(state.sent, [{ action: "load_session", session_id: "s1" }]);
});

test("a held conversation becomes current on the click and is not read here", () => {
  state.pages.s1 = {};
  state.order.s1 = ["m1"];
  assert.equal(sessionHeld("s1"), true);
  preloadSession("s1");
  assert.deepEqual(state.made, ["s1"]);
  assert.equal(state.current, "s1");
  assert.deepEqual(state.sent, []);
});

test("the one on screen and a draft are left alone", () => {
  state.current = "s2";
  preloadSession("s2");
  preloadSession("draft-1");
  preloadSession("");
  assert.deepEqual(state.sent, []);
  assert.deepEqual(state.made, []);
});

test("a window without rows is not held", () => {
  state.pages.s1 = {};
  assert.equal(sessionHeld("s1"), false);
  preloadSession("s1");
  assert.equal(state.sent.length, 1);
  assert.deepEqual(state.made, []);
});

const { isReadAhead } = await import("../../lib/runtime-bridge/session/read-ahead.ts");
const asked = () => state.sent.map((request) => request.session_id);
const answered = (id) => {
  state.status[id] = "ready";
  for (const listener of [...state.listeners]) listener({ transcriptReadStatus: state.status });
};

test("a conversation of another computer is read while the pointer rests on it, one at a time", () => {
  state.conversations = { a: { machine_id: "omen" }, b: { machine_id: "omen" }, c: { machine_id: "omen" }, here: {}, local: { machine_id: "local" } };
  readAheadOfOpening("here");
  readAheadOfOpening("local");
  assert.deepEqual(asked(), []);
  readAheadOfOpening("a");
  readAheadOfOpening("b");
  readAheadOfOpening("c");
  assert.deepEqual(asked(), ["a"]);
  answered("a");
  assert.deepEqual(asked(), ["a", "c"], "of those passed over, the last");
  answered("c");
  assert.deepEqual(asked(), ["a", "c"]);
  assert.equal(state.listeners.size, 0);
});

test("a conversation read ahead counts as any other once it is opened", () => {
  state.conversations = { a: { machine_id: "omen" } };
  readAheadOfOpening("a");
  assert.equal(isReadAhead("a"), true);
  preloadSession("a");
  assert.equal(isReadAhead("a"), false);
  answered("a");
});

test("the one on screen and a held one are not read ahead", () => {
  state.conversations = { a: { machine_id: "omen" }, b: { machine_id: "omen" } };
  state.current = "a";
  state.pages.b = {};
  state.order.b = ["m1"];
  readAheadOfOpening("a");
  readAheadOfOpening("b");
  assert.deepEqual(asked(), []);
});
