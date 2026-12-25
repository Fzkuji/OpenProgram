import assert from "node:assert/strict";
import { createHash } from "node:crypto";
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

const sha256 = (value) => createHash("sha256").update(value).digest("hex");
const earlier = (path, draft, extra = {}) => ({ key: `p:${path}`, projectId: "p", path, draft, baselineContent: "disk",
  baselineMtime: 1, save_status: "persisted", bytes: draft.length, updatedAt: 1, ...extra });
const stored = (path, text) => ({ key: `project:p:${path}`, projectId: "p", path, latestDraft: new Blob([text], { type: "text/plain" }),
  baselineRevision: sha256("disk"), generation: 3, editorId: "editor", updatedAt: 2, storageVersion: 4 });
const metadata = ({ key, projectId, path, latestDraft, storageVersion }) => ({ key, projectId, path, bytes: latestDraft.size, storageVersion });

/** The modules of a page that starts with this database. */
let page = 0;
async function start(database) {
  globalThis.indexedDB = database;
  const { IndexedDbDocumentDraftStore } = await import(`../../../lib/files/drafts/file-draft-store.ts?page=${page += 1}`);
  const { DocumentController } = await import("../../../lib/files/document/document-controller.ts");
  const store = new IndexedDbDocumentDraftStore();
  return { store, document: (path, fetchImpl = async () => new Response("disk", { headers: {
    "x-document-revision": sha256("disk"), "x-document-encoding": "utf-8" } })) =>
    new DocumentController({ projectId: "p", path, draftStore: store, fetchImpl, debounceMs: 60000, maxDebounceMs: 60000 }) };
}

test("a draft of the earlier text editor is the unsaved change of its document, also beside many others", async () => {
  const others = Array.from({ length: 32 }, (_, index) => stored(`other-${index}.txt`, "x"));
  const database = fakeDatabase({ document_drafts: others, document_draft_metadata: others.map(metadata), project_index: [],
    drafts: [earlier("a.txt", "typed 改"), earlier("dir/b.txt", "b", { baselineRevision: "b".repeat(64) })] });
  const { store, document } = await start(database);
  const sent = [];
  const controller = document("a.txt", async (_url, init) => {
    if (init?.method !== "PUT") return new Response("disk", { headers: { "x-document-revision": sha256("disk"), "x-document-encoding": "utf-8" } });
    sent.push([await init.body.text(), init.headers["x-baseline-revision"], init.headers["x-document-text"]]);
    return Response.json({ ok: true, status: "committed", revision: sha256("typed") });
  });
  await controller.load();
  assert.equal(await controller.currentDraft().text(), "typed 改");
  assert.equal(controller.getState().status, "dirty");
  assert.deepEqual([database.stores.drafts.size, database.stores.project_index.size], [0, 0]);
  assert.deepEqual((await store.list("p", "dir")).map((entry) => entry.path), ["dir/b.txt"]);
  assert.equal((await store.get("project:p:dir/b.txt")).baselineRevision, "b".repeat(64));
  assert.equal(await store.put({ ...stored("new.txt", "n"), storageVersion: 0 }), 1, "their number has no limit");

  await controller.flush();
  assert.deepEqual(sent, [["typed 改", sha256("disk"), "true"]]);
  assert.equal(await store.get("project:p:a.txt"), null);
  const again = await start(database);
  assert.equal(await again.store.get("project:p:a.txt"), null, "a saved draft does not come back");
});

test("a document that has a draft keeps it", async () => {
  const later = stored("a.txt", "typed later");
  const database = fakeDatabase({ document_drafts: [later], document_draft_metadata: [metadata(later)],
    project_index: [], drafts: [earlier("a.txt", "typed")] });
  const { store } = await start(database);
  const kept = await store.get("project:p:a.txt");
  assert.deepEqual([await kept.latestDraft.text(), kept.storageVersion], ["typed later", 4]);
  assert.equal(database.stores.drafts.size, 0);
});

test("a move that fails leaves every draft for the next start", async () => {
  const database = fakeDatabase({ document_drafts: [], document_draft_metadata: [], project_index: [], drafts: [earlier("a.txt", "typed")] });
  database.db.failing = true;
  assert.equal(await (await start(database)).store.get("project:p:a.txt"), null);
  assert.deepEqual([...database.stores.drafts.keys()], ["p:a.txt"]);
  database.db.failing = false;
  assert.equal(await (await (await start(database)).store.get("project:p:a.txt")).latestDraft.text(), "typed");
});
