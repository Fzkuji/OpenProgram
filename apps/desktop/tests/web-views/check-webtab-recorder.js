// A demonstration in the App's browser, shell side: whose steps are taken, the
// addresses, tabs and pictures it adds, and how all of it is posted. What a
// page reports is checked in a DOM: apps/web/tests/desktop/webtab-recorder-page.test.mjs.
"use strict";
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { createWebTabRecorder } = require("../../main/web-views/webtab-recorder");

const settleAll = () => new Promise((resolve) => setTimeout(resolve, 120));

class Contents extends EventEmitter {
  constructor(url, title) {
    super();
    this.url = url;
    this.title = title;
    this.ipc = new EventEmitter();
    this.told = [];
  }
  isDestroyed() { return false; }
  getURL() { return this.url; }
  getTitle() { return this.title; }
  send(_channel, state) {
    this.told.push(state);
    if (state === "settle") {
      setImmediate(() => { this.report({ type: "fill", value: "late" }); this.report({ type: "settled" }); });
    }
  }
  report(event) { this.ipc.emit("webtab:recorded", {}, event); }
  async capturePage() {
    return { isEmpty: () => false, getSize: () => ({ width: 2000, height: 1000 }), resize: () => ({ toJPEG: () => Buffer.from("small") }) };
  }
}

async function checkShell() {
  let focused = true;
  const owner = { win: { isFocused: () => focused } };
  const tab = (url, title, visible) => ({ nativeVisible: visible, navigation: null, view: { webContents: new Contents(url, title) } });
  const shop = tab("https://shop.example/", "Shop", true);
  const agents = tab("https://agent.example/", "Agent", false);
  const posts = [];
  let refuse = 0;
  let clock = 1000;
  const recorder = createWebTabRecorder({
    views: () => [agents, shop], ownerOf: () => owner, now: () => clock, setTimeout: (run, ms) => setTimeout(run, ms / 100), clearTimeout,
    postJson: async (route, body) => {
      if (refuse) { refuse -= 1; return null; }
      posts.push([route, body]);
      return { ok: true };
    },
  });
  const events = () => posts.splice(0).flatMap(([, body]) => body.events);

  recorder.start("abc123");
  await settleAll();
  assert.equal(posts[0][0], "/api/recordings/abc123/steps");
  assert.deepEqual(events(), [{ type: "page", url: "https://shop.example/", title: "Shop" }], "it begins on the page that is shown");

  agents.view.webContents.report({ type: "click" });
  shop.view.webContents.report({ type: "click", element: { name: "Orders" } });
  await settleAll();
  assert.equal(posts[0][1].image, Buffer.from("small").toString("base64"), "a click brings a picture");
  assert.deepEqual(events(), [{ type: "click", element: { name: "Orders" } }], "an agent's tab is not recorded");
  shop.view.webContents.report({ type: "click", hide: true });
  clock += 5000;
  shop.view.webContents.report({ type: "click", hide: true });
  await settleAll();
  assert.ok(posts.every(([, body]) => !("image" in body)), "no picture of a page that shows a secret");
  assert.deepEqual(events(), [{ type: "click" }, { type: "click" }]);

  shop.view.webContents.url = "https://shop.example/orders";
  shop.view.webContents.emit("did-navigate");
  shop.view.webContents.title = "Orders";
  shop.view.webContents.emit("page-title-updated");
  shop.navigation = {};
  shop.view.webContents.url = "https://other.example/";
  shop.view.webContents.emit("did-navigate");
  shop.view.webContents.report({ type: "key", keys: "Escape" });
  await settleAll();
  assert.deepEqual(events().map((event) => [event.type, event.url]), [
    ["landed", "https://shop.example/orders"], ["page", "https://other.example/"], ["key", undefined],
  ], "a link leads somewhere, the address bar opens it");
  assert.equal(shop.view.webContents.told.filter((state) => state === "on").length, 3, "every new page is told");

  const popup = tab("https://shop.example/help", "Help", true);
  recorder.viewCreated(popup);
  popup.view.webContents.report({ type: "click" });
  refuse = 2;
  await settleAll();
  assert.deepEqual(events().map((event) => event.type), ["tab", "click"], "a post that failed is sent again");

  focused = false;
  await recorder.flush();
  assert.deepEqual(events(), [{ type: "fill", value: "late" }], "what was typed last is posted before the recording stops");
  recorder.stop();
  assert.equal(recorder.recording(), null);
  assert.equal(popup.view.webContents.told.at(-1), "off");
  assert.equal(shop.view.webContents.listenerCount("did-navigate") + shop.view.webContents.ipc.listenerCount("webtab:recorded"), 0);
  shop.view.webContents.report({ type: "click" });
  await settleAll();
  assert.deepEqual(events(), []);

  // The dialog that starts a recording covers the page: its first step says where the task begins.
  focused = true;
  shop.nativeVisible = false;
  recorder.start("aaa111");
  shop.nativeVisible = true;
  clock += 5000;
  shop.view.webContents.report({ type: "click", element: { name: "One" } });
  shop.view.webContents.report({ type: "click", element: { name: "Two" } });
  await settleAll();
  assert.deepEqual(posts.map(([, body]) => [body.events.map((event) => event.element?.name ?? event.type), "image" in body]),
    [[["page"], false], [["One"], true], [["Two"], false]], "a picture goes with the click it was taken at");
  posts.length = 0;
  recorder.stop();

  // A recording that is over takes nothing: its steps are not sent for ever.
  focused = true;
  recorder.start("def456");
  refuse = 1000;
  await settleAll();
  assert.equal(refuse, 995);
  recorder.stop();
}

(async () => {
  await checkShell();
  console.log("webtab recorder: whose steps, addresses, posting OK");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
