/**
 * Tab storage stays small and is not rewritten for nothing: an oversized
 * favicon data URL is left out of the stored payload (the tab keeps it in
 * memory), an unchanged payload is not written again, and a key another
 * writer removed is written back. The commits of one moment are written once.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader();

const storage = new Map();
let writes = 0;
const windowListeners = {};
globalThis.window = { addEventListener(type, listener) { windowListeners[type] = listener; }, dispatchEvent() {}, openprogramDesktop: { isDesktop: true, windowId: "size-test" } };
globalThis.localStorage = {
  getItem: (key) => storage.get(key) ?? null,
  setItem: (key, value) => { writes += 1; storage.set(key, String(value)); },
  removeItem: (key) => storage.delete(key),
};

const { flushCenterTabsPersist, persistCenterTabsPayload, scheduleCenterTabsPersist } = await import("../../lib/tabs/center-tabs-persistence.ts");
const { MAX_PERSISTED_FAVICON_LENGTH } = await import("../../lib/tabs/browser/bookmarks.ts");

const KEY = "centerTabs:size-test";
const small = "data:image/png;base64,AQID";
const huge = `data:image/png;base64,${"A".repeat(MAX_PERSISTED_FAVICON_LENGTH)}`;
const state = (faviconUrl) => ({
  tabs: [
    { id: "w:1", kind: "web", title: "Small", url: "https://a.test/", faviconUrl: small },
    { id: "w:2", kind: "web", title: "Huge", url: "https://b.test/", faviconUrl },
  ],
  activeId: "w:1",
  groups: [],
  splitWebTabId: null,
  splitRatio: 0.5,
});

test("oversized favicons stay out of storage; small ones are kept", () => {
  assert.equal(persistCenterTabsPayload(state(huge)), true);
  const stored = JSON.parse(storage.get(KEY));
  assert.equal(stored.tabs[0].faviconUrl, small);
  assert.equal("faviconUrl" in stored.tabs[1], false);
  assert.ok(storage.get(KEY).length < 1024);
});

test("an unchanged payload is not written again; a removed key is restored", () => {
  storage.clear();
  writes = 0;
  persistCenterTabsPayload(state(small));
  persistCenterTabsPayload(state(small));
  assert.equal(writes, 1, "the second identical commit skips setItem");
  storage.delete(KEY);
  persistCenterTabsPayload(state(small));
  assert.equal(writes, 2);
  assert.ok(storage.get(KEY));
});

test("a storage failure reports false and the next commit writes again", () => {
  const setItem = globalThis.localStorage.setItem;
  globalThis.localStorage.setItem = () => { throw new Error("quota"); };
  assert.equal(persistCenterTabsPayload({ ...state(small), activeId: "w:2" }), false);
  globalThis.localStorage.setItem = setItem;
  writes = 0;
  assert.equal(persistCenterTabsPayload({ ...state(small), activeId: "w:2" }), true);
  assert.equal(writes, 1);
  assert.equal(JSON.parse(storage.get(KEY)).activeId, "w:2");
});

test("the commits of a moment are written once, after them or as the page is hidden", async () => {
  storage.clear();
  writes = 0;
  scheduleCenterTabsPersist({ ...state(small), activeId: "w:1" });
  scheduleCenterTabsPersist({ ...state(small), activeId: "w:2" });
  assert.equal(writes, 0);
  await new Promise((resolve) => setTimeout(resolve, 350));
  assert.equal(writes, 1);
  assert.equal(JSON.parse(storage.get(KEY)).activeId, "w:2");

  scheduleCenterTabsPersist({ ...state(small), activeId: "w:1" });
  windowListeners.pagehide();
  assert.equal(writes, 2, "closing the page writes what is pending");
  assert.equal(JSON.parse(storage.get(KEY)).activeId, "w:1");

  scheduleCenterTabsPersist({ ...state(small), activeId: "w:2" });
  persistCenterTabsPayload({ ...state(small), activeId: "w:1" });
  flushCenterTabsPersist();
  await new Promise((resolve) => setTimeout(resolve, 350));
  assert.equal(JSON.parse(storage.get(KEY)).activeId, "w:1", "a direct write replaces the older pending one");
});
