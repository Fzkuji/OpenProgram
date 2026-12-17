/** An open page changes over to a new Web export when nobody loses anything by it. */
import assert from "node:assert/strict";
import { mock, test } from "node:test";

import { JSDOM } from "jsdom";

let copy = 0;

/** A fresh page that loaded build "a", with the clock in the test's hands. */
async function page(body = "") {
  const window = new JSDOM(`<body>${body}</body>`, { url: "http://127.0.0.1/" }).window;
  const seen = { reloads: 0, visibility: "visible", window, document: window.document };
  Object.defineProperty(window.document, "visibilityState", { get: () => seen.visibility });
  for (const name of ["document", "HTMLElement", "HTMLTextAreaElement", "HTMLInputElement", "HTMLScriptElement", "HTMLLinkElement"]) {
    globalThis[name] = name === "document" ? window.document : window[name];
  }
  globalThis.PromiseRejectionEvent = class extends window.Event {
    constructor(type, { reason }) { super(type); this.reason = reason; }
  };
  globalThis.window = {
    addEventListener: window.addEventListener.bind(window),
    setInterval: (...args) => setInterval(...args),
    location: { reload: () => { seen.reloads += 1; } },
  };
  const module = await import(`../../lib/net/ws/frontend-reload.ts?copy=${copy += 1}`);
  module.noteFrontendBuild("a");
  return { ...module, seen };
}

test.beforeEach(() => mock.timers.enable({ apis: ["setInterval", "Date"], now: 1_000_000 }));
test.afterEach(() => mock.timers.reset());

test("the same build never reloads the page", async () => {
  const { noteFrontendBuild, seen } = await page();
  noteFrontendBuild("a");
  mock.timers.tick(3_600_000);
  assert.equal(seen.reloads, 0);
});

test("a page in use changes over once it was left alone", async () => {
  const { noteFrontendBuild, CALM_MS, seen } = await page();
  noteFrontendBuild("b");
  mock.timers.tick(CALM_MS - 4_000);
  seen.document.body.dispatchEvent(new seen.window.Event("keydown", { bubbles: true }));
  mock.timers.tick(CALM_MS - 4_000);
  assert.equal(seen.reloads, 0);
  mock.timers.tick(6_000);
  assert.ok(seen.reloads > 0);
});

test("a hidden page changes over at once", async () => {
  const { noteFrontendBuild, seen } = await page();
  noteFrontendBuild("b");
  assert.equal(seen.reloads, 0);
  seen.visibility = "hidden";
  seen.document.dispatchEvent(new seen.window.Event("visibilitychange"));
  assert.equal(seen.reloads, 1);
});

test("typed text holds it, also when hidden and for hours", async () => {
  const { noteFrontendBuild, seen } = await page("<textarea></textarea>");
  const area = seen.document.querySelector("textarea");
  area.value = "half a question";
  seen.visibility = "hidden";
  noteFrontendBuild("b");
  mock.timers.tick(7_200_000);
  assert.equal(seen.reloads, 0);
  area.value = "";
  mock.timers.tick(2_000);
  assert.equal(seen.reloads, 1);
});

test("an earlier part of a conversation stays open for as long as it may be read", async () => {
  const { noteFrontendBuild, CALM_MS, PLACE_KEPT_MS, seen } = await page('<div id="chatArea"></div>');
  const area = seen.document.getElementById("chatArea");
  Object.defineProperty(area, "scrollHeight", { value: 9_000 });
  Object.defineProperty(area, "clientHeight", { value: 800 });
  area.scrollTop = 100;
  noteFrontendBuild("b");
  mock.timers.tick(CALM_MS * 2);
  assert.equal(seen.reloads, 0);
  mock.timers.tick(PLACE_KEPT_MS);
  assert.ok(seen.reloads > 0);
});

test("a page whose own files are gone changes over at once", async () => {
  const { noteFrontendBuild, seen } = await page();
  noteFrontendBuild("b");
  seen.window.dispatchEvent(new globalThis.PromiseRejectionEvent("unhandledrejection", { reason: new Error("something else") }));
  assert.equal(seen.reloads, 0);
  const reason = Object.assign(new Error("Loading chunk 7 failed"), { name: "ChunkLoadError" });
  seen.window.dispatchEvent(new globalThis.PromiseRejectionEvent("unhandledrejection", { reason }));
  assert.equal(seen.reloads, 1);
});
