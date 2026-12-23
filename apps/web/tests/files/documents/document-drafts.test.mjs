// How often a file being edited reaches the browser's store: when typing
// pauses, and at once when the editor or the page is left.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
installDom();
const { DocumentController } = await import("../../../lib/files/document/document-controller.ts");

const OLD = "a".repeat(64), NEW = "b".repeat(64);
const settle = async () => { for (let i = 0; i < 50; i += 1) await Promise.resolve(); await new Promise((done) => setImmediate(done)); };

class Store {
  puts = []; deletes = 0; version = 0;
  async get() { return null; }
  async put(record) { this.puts.push(await record.latestDraft.text()); this.version += 1; return this.version; }
  async delete() { this.deletes += 1; }
}

async function editing(path, fetchImpl) {
  const store = new Store();
  const sent = [];
  const controller = new DocumentController({
    projectId: "p", path, draftStore: store,
    fetchImpl: fetchImpl ?? (async (_url, init) => {
      sent.push(await init.body.text());
      return new Response(JSON.stringify({ ok: true, status: "committed", revision: NEW }));
    }),
  });
  await controller.hydrate({ bytes: "", revision: OLD });
  return { controller, store, sent };
}

test("fifty letters in two seconds are at most eight writes, and a pause is one", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { controller, store, sent } = await editing("typing.txt");
  for (let n = 1; n <= 50; n += 1) {
    controller.update("x".repeat(n));
    await settle();
    t.mock.timers.tick(40);
  }
  await settle();
  t.mock.timers.tick(300);
  await settle();
  assert.equal(sent.at(-1), "x".repeat(50));
  assert.ok(store.puts.length + store.deletes <= 8, `${store.puts.length} puts, ${store.deletes} deletes`);

  store.puts.length = 0;
  for (const text of ["a", "ab", "abc"]) controller.update(text);
  await settle();
  assert.deepEqual(store.puts, []);
  t.mock.timers.tick(300);
  await settle();
  assert.deepEqual(store.puts, ["abc"]);
  await controller.close();
});

test("leaving the editor or the page stores the draft at once", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { controller, store } = await editing("leaving.txt");
  const release = controller.subscribe(() => {});
  controller.update("one");
  release();
  await settle();
  assert.deepEqual(store.puts, ["one"]);
  controller.update("two");
  window.dispatchEvent(new window.Event("pagehide"));
  await settle();
  assert.deepEqual(store.puts, ["one", "two"]);
  Object.defineProperty(document, "hidden", { value: true, configurable: true });
  controller.update("three");
  document.dispatchEvent(new window.Event("visibilitychange"));
  await settle();
  delete document.hidden;
  assert.deepEqual(store.puts, ["one", "two", "three"]);
  await controller.close();
  assert.equal(controller.currentDraft(), null);
});

test("text typed just before the page goes is there on the next page, once", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const gone = await editing("gone.txt");
  // The page ends before the store has answered.
  gone.store.put = () => new Promise(() => {});
  gone.controller.subscribe(() => {});
  gone.controller.update("typed");
  window.dispatchEvent(new window.Event("pagehide"));
  await settle();
  const next = await editing("gone.txt");
  await settle();
  assert.equal(await next.controller.currentDraft().text(), "typed");
  assert.deepEqual(next.store.puts, ["typed"]);
  await next.controller.close();
  const later = await editing("gone.txt");
  assert.equal(later.controller.currentDraft(), null);
});

test("a draft another window stored is not replaced by the text left here", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const gone = await editing("two.txt");
  gone.store.put = () => new Promise(() => {});
  gone.controller.update("mine");
  window.dispatchEvent(new window.Event("pagehide"));
  await settle();
  const store = new Store();
  store.get = async () => ({ latestDraft: new Blob(["theirs"]), baselineRevision: OLD, editorId: "other", generation: 1, storageVersion: 1 });
  const next = new DocumentController({ projectId: "p", path: "two.txt", draftStore: store, fetchImpl: async () => new Response("{}") });
  await next.hydrate({ bytes: "", revision: OLD });
  assert.equal(await next.currentDraft().text(), "theirs");
  assert.equal(Object.keys(localStorage).filter((key) => key.includes("two.txt")).length, 0);
});

test("a draft typed while a save is unanswered is stored at the pause", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let answer;
  const answered = new Promise((done) => { answer = done; });
  const { controller, store } = await editing("slow.txt", async () => {
    await answered;
    return new Response(JSON.stringify({ ok: true, status: "committed", revision: NEW }));
  });
  controller.update("first");
  t.mock.timers.tick(300);
  await settle();
  controller.update("second");
  t.mock.timers.tick(300);
  await settle();
  assert.equal(store.puts.at(-1), "second");
  answer();
  await controller.close();
});

test("a draft typed just before a save fails is stored at the pause", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let lose;
  const lost = new Promise((_, fail) => { lose = fail; });
  const { controller, store } = await editing("offline.txt", () => lost);
  controller.subscribe(() => {});
  controller.update("first");
  t.mock.timers.tick(300);
  await settle();
  controller.update("second");
  lose(new Error("offline"));
  await settle();
  assert.equal(controller.getState().status, "error");
  t.mock.timers.tick(300);
  await settle();
  assert.equal(store.puts.at(-1), "second");
});

test("a draft too large to store can be shortened and saved", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { controller, store, sent } = await editing("large.txt");
  const put = store.put.bind(store);
  store.put = async (record) => {
    if (record.latestDraft.size + (record.pending?.bytes.size ?? 0) > 8) throw new Error("full");
    return put(record);
  };
  controller.update("far too long");
  t.mock.timers.tick(300);
  await settle();
  assert.equal(controller.getState().status, "error");
  controller.update("ok");
  t.mock.timers.tick(300);
  await settle();
  assert.deepEqual(sent, ["ok"]);
  await controller.close();
});
