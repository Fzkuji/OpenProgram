import assert from "node:assert/strict";
import test from "node:test";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";
import { fakeDatabase } from "./_fake-indexeddb.mjs";

const root = new URL("../../../", import.meta.url);
registerHooks({ resolve(specifier, context, nextResolve) {
  const base = specifier.startsWith("@/") ? new URL(specifier.slice(2), root)
    : specifier.startsWith(".") ? new URL(specifier, context.parentURL) : null;
  if (base) for (const suffix of [".ts", ".tsx", "/index.ts"]) {
    const url = `${base.href}${suffix}`;
    if (existsSync(fileURLToPath(url))) return { url, shortCircuit: true };
  }
  return nextResolve(specifier, context);
} });

const { DocumentController } = await import("../../../lib/files/document/document-controller.ts");
const {
  discardFileDraftsBeforeClose,
  flushFileDocumentsBeforeClose,
  hasDocumentDraftsForPath,
  renameWithoutDrafts,
} = await import("../../../lib/files/drafts/file-drafts.ts");

const revision = "a".repeat(64);
const store = () => ({
  values: new Map(),
  async get(key) { return structuredClone(this.values.get(key) ?? null); },
  async put(record) {
    const old = this.values.get(record.key);
    assert.equal(record.storageVersion, old?.storageVersion ?? 0);
    const version = (old?.storageVersion ?? 0) + 1;
    this.values.set(record.key, structuredClone({ ...record, storageVersion: version }));
    return version;
  },
  async delete(key, expectedVersion) {
    assert.equal(expectedVersion, this.values.get(key)?.storageVersion ?? 0);
    this.values.delete(key);
  },
});

test("lifecycle guards include an in-memory Blob draft", async () => {
  const records = store();
  const controller = new DocumentController({ projectId: "p", path: "notes.bin", draftStore: records });
  await controller.hydrate({ bytes: new Blob(["disk"]), revision });
  controller.update(new Blob(["unsaved"], { type: "application/octet-stream" }));

  assert.equal(await hasDocumentDraftsForPath("p", "notes.bin"), true);
  await controller.discard();
  await controller.close();
});

test("rename is blocked while a controller draft is dirty", async () => {
  const controller = new DocumentController({ projectId: "p", path: "old.bin", draftStore: store() });
  await controller.hydrate({ bytes: "disk", revision });
  controller.update(new Blob(["unsaved"]));
  let serverCalls = 0;
  for (const [from, to] of [["old.bin", "new.bin"], ["other.bin", "old.bin"]]) {
    const result = await renameWithoutDrafts("p", from, to, async () => {
      serverCalls++;
      return { status: "ready" };
    });
    assert.equal(result.ok, false);
    assert.match(result.message, /unsaved changes/);
  }
  assert.equal(serverCalls, 0);
  await controller.discard();
  await controller.close();
});

test("closing without saving discards the controller Blob and its durable record", async () => {
  const records = store();
  const controller = new DocumentController({ projectId: "p", path: "remove.bin", draftStore: records,
    fetchImpl: async () => new Response(JSON.stringify({ ok: true, status: "committed", revision: "b".repeat(64) })) });
  records.values.set("project:p:remove.bin", {
    key: "project:p:remove.bin", projectId: "p", path: "remove.bin", baselineRevision: revision,
    latestDraft: new Blob(["unsaved"]), generation: 1, editorId: "editor", updatedAt: 1, storageVersion: 1,
  });
  await controller.hydrate({ bytes: "disk", revision });
  assert.equal(await controller.currentDraft().text(), "unsaved");
  assert.equal(records.values.size, 1);
  assert.equal(await discardFileDraftsBeforeClose([{ projectId: "p", path: "remove.bin" }]), true);
  assert.equal(records.values.size, 0);
  assert.equal(await hasDocumentDraftsForPath("p", "remove.bin"), false);
  await controller.close();
});

test("rename disables old-path updates until the renamed document is reopened", async () => {
  const records = store();
  const calls = [];
  const fetchImpl = async (url) => {
    calls.push(url);
    return new Response(JSON.stringify({ ok:true, status:"committed", revision:"b".repeat(64) }));
  };
  const original = new DocumentController({projectId:"rename",path:"old.txt",draftStore:records,fetchImpl});
  await original.hydrate({bytes:"disk",revision});
  let release, started;
  const held = new Promise(resolve => release=resolve), entered = new Promise(resolve => started=resolve);
  const renaming = renameWithoutDrafts("rename","old.txt","new.txt",async()=>{
    started(); await held; return {status:"ready"};
  });
  await entered;
  assert.equal(original.getState().renaming,true);
  original.update("input while disabled");
  assert.equal(original.currentDraft(),null);
  release(); assert.equal((await renaming).ok,true);
  assert.equal(original.getState().status,"closed");
  assert.equal(records.values.size,0);
  const renamed = new DocumentController({projectId:"rename",path:"new.txt",draftStore:records,fetchImpl});
  await renamed.hydrate({bytes:"disk",revision});
  renamed.update("edit after rename"); await renamed.flush();
  assert.equal(calls.length,1); assert.match(calls[0],/path=new.txt/);
  await renamed.close();
});

test("a rename the server did not carry out keeps the document open and says why", async () => {
  const controller = new DocumentController({ projectId: "p", path: "old.txt", draftStore: store() });
  await controller.hydrate({ bytes: "disk", revision });
  for (const [answer, message] of [
    [async () => ({ status: "error", error: "denied" }), /denied/],
    [async () => ({ status: "recovery_required" }), /needs recovery/],
    [async () => { throw new Error("timeout"); }, /could not be completed/],
  ]) {
    const result = await renameWithoutDrafts("p", "old.txt", "new.txt", answer);
    assert.equal(result.ok, false);
    assert.match(result.message, message);
    assert.equal(controller.getState().renaming, false);
  }
  await controller.close();
});

test("a draft whose document was never opened is asked about, saved or dropped", async () => {
  const draft = (path) => ({ key: `project:p:${path}`, projectId: "p", path, latestDraft: new Blob(["typed"], { type: "text/plain" }),
    baselineRevision: revision, generation: 1, editorId: "editor", updatedAt: 1, storageVersion: 1 });
  const drafts = [draft("dir/drop.txt"), draft("dir/save.txt")];
  const database = globalThis.indexedDB = fakeDatabase({ drafts: [], document_drafts: drafts,
    document_draft_metadata: drafts.map(({ key, projectId, path }) => ({ key, projectId, path, bytes: 5, storageVersion: 1 })) });
  const saved = [], fetched = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (init?.method !== "PUT") return new Response("disk", { headers: { "x-document-revision": revision, "x-document-encoding": "utf-8" } });
    saved.push([new URLSearchParams(url.split("?")[1]).get("path"), await init.body.text()]);
    return Response.json({ ok: true, status: "committed", revision: "b".repeat(64) });
  };
  try {
    assert.equal(await hasDocumentDraftsForPath("p", "dir"), true);
    assert.equal((await renameWithoutDrafts("p", "dir", "moved", async () => assert.fail("not asked"))).ok, false);
    assert.equal(await discardFileDraftsBeforeClose([{ projectId: "p", path: "dir/drop.txt" }]), true);
    assert.equal(await flushFileDocumentsBeforeClose([{ projectId: "p", path: "dir/drop.txt" }, { projectId: "p", path: "dir/save.txt" }]), true);
    assert.deepEqual(saved, [["dir/save.txt", "typed"]]);
    assert.equal(database.stores.document_drafts.size, 0);
    assert.equal(await hasDocumentDraftsForPath("p", "dir"), false);
  } finally {
    globalThis.fetch = fetched;
    delete globalThis.indexedDB;
  }
});
