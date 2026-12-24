import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";

globalThis.previewTabs = { drafts: new Set(), listeners: new Set(), conversations: {}, requests: [] };
installLoader({
  replace: {
    "/lib/net/fetch-client.ts": "export class HttpError extends Error { constructor(message, status, code, body) { super(message); Object.assign(this, { status, code, body }); } } export const jsonFetch = async (url, init) => { globalThis.previewTabs.requests.push([init?.method, url]); return {}; };",
    "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => null;",
    "/lib/session-store/index.ts": "export const useSessionStore = { getState: () => ({ conversations: globalThis.previewTabs.conversations }) };",
    "/lib/tabs/center-tabs-store.ts": `const tabs = globalThis.previewTabs;
      export const isDraftSession = (key) => tabs.drafts.has(key);
      export const useCenterTabs = { subscribe: (listener) => { tabs.listeners.add(listener); return () => tabs.listeners.delete(listener); } };`,
  },
});
const kept = new Map();
globalThis.sessionStorage = { getItem: (key) => kept.get(key) ?? null, setItem: (key, value) => kept.set(key, value), removeItem: (key) => kept.delete(key) };
const { followKeptDrafts, previewErrorText, stopWithDraft } = await import("../../../../lib/execution/web-preview.ts");
const tabs = globalThis.previewTabs;
const changed = () => { for (const listener of [...tabs.listeners]) listener(); };

test("a preview of an unsent chat stops with its tab and goes on once the chat is sent", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  tabs.drafts = new Set(["closed", "sent"]);
  stopWithDraft("closed");
  stopWithDraft("closed");
  stopWithDraft("sent");
  assert.equal(tabs.listeners.size, 2, "one chat is followed once");
  changed();
  t.mock.timers.tick(10_000);
  assert.deepEqual(tabs.requests, [], "both chats are still open");

  tabs.drafts.clear();
  tabs.conversations = { sent: {} };
  changed();
  assert.deepEqual(tabs.requests, [], "a sent message gets time to become a conversation");
  t.mock.timers.tick(10_000);
  assert.deepEqual(tabs.requests, [["DELETE", "/api/session/closed/web-preview?unsent=true"]]);
  assert.equal(tabs.listeners.size, 0);
});

test("a server whose start is answered after its unsent chat was closed is stopped", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  Object.assign(tabs, { requests: [], conversations: { sent: {} }, drafts: new Set(["open"]) });
  for (const key of ["gone", "sent", "open"]) stopWithDraft(key, true);
  t.mock.timers.tick(10_000);
  assert.deepEqual(tabs.requests, [["DELETE", "/api/session/gone/web-preview?unsent=true"]]);
  tabs.drafts.clear();
  tabs.conversations.open = {};
  changed();
  t.mock.timers.tick(10_000);
  assert.equal(tabs.requests.length, 1);
});

test("after the page is loaded again an unsent chat is still followed", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  tabs.requests = [];
  tabs.conversations = {};
  assert.equal(kept.size, 0, "nothing is left of the chats before");
  tabs.drafts = new Set(["other"]);
  stopWithDraft("other");
  assert.equal(kept.get("op.previewDrafts"), '["other"]');
  tabs.drafts.clear();
  changed();
  t.mock.timers.tick(10_000);
  assert.equal(kept.size, 0);

  // What the page before left, while the tabs of the new page are still being read.
  tabs.requests = [];
  kept.set("op.previewDrafts", '["reloaded"]');
  followKeptDrafts();
  changed();
  tabs.drafts = new Set(["reloaded"]);
  t.mock.timers.tick(10_000);
  assert.deepEqual(tabs.requests, [], "its tab came back");
  tabs.drafts.clear();
  changed();
  t.mock.timers.tick(10_000);
  assert.deepEqual(tabs.requests, [["DELETE", "/api/session/reloaded/web-preview?unsent=true"]]);
});

test("the reason a preview did not start is said in the language of the interface", async () => {
  const { HttpError } = await import("../../../../lib/net/fetch-client.ts");
  const busy = new HttpError("Port 4000 is in use by another program.", 409, "port_taken", '{"detail":"4000"}');
  assert.equal(previewErrorText(busy, (en) => en), "Port 4000 is in use by another program.");
  assert.match(previewErrorText(busy, (_en, zh) => zh), /端口 4000 已被其他程序占用/);
  assert.match(previewErrorText(new HttpError("not_found", 404), (en) => en), /no longer in the project/);
  assert.equal(previewErrorText(new Error("offline"), (_en, zh) => zh), "offline");
});
