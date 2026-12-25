/** The Knowledge page against a Worker that answers from memory: from the empty state to a collection with
 *  sources, an update that runs, a problem, a search and the removal that can be undone. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";
import { button, settle, typeInto, UI_STUBS } from "../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    ...UI_STUBS,
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/ws/changes": "export const useChanged = (topic, run) => { globalThis.__changed = run; };",
    "@/lib/format-utils/toast": "export const showToast = (message, options) => (globalThis.__toasts ??= []).push({ message, ...options });",
    "@/components/ui/confirm-dialog": "export const confirmAction = async (request) => { (globalThis.__asked ??= []).push(request); return true; };",
    "@/components/ui/folder-picker": "export const useFolderPicker = () => ({ pickFolder: async () => '/docs', folderPickerDialog: null });",
    "@/components/ui/dialog": [
      "import { createElement as h } from 'react';",
      "export const Dialog = ({ open, children }) => open ? h('div', { role: 'dialog' }, children) : null;",
      "const part = (tag) => ({ children }) => h(tag, null, children);",
      "export const DialogContent = part('div'), DialogHeader = part('div'), DialogFooter = part('div'), DialogTitle = part('h2'), DialogDescription = part('p');",
    ].join("\n"),
    "@/components/ui/tabs": UI_STUBS["/components/ui/tabs.tsx"],
    "@/components/ui/switch": UI_STUBS["/components/ui/switch.tsx"],
    "@/components/ui/checkbox": UI_STUBS["/components/ui/checkbox.tsx"],
    "@/lib/agents/agents-query": "export const useAgents = () => ({ data: [{ id: 'main', name: 'Assistant' }] });",
    "@/lib/knowledge/use-project-names": "export const useProjectNames = () => [{ id: 'p1', name: 'Pumps' }];",
    "@/lib/desktop/bridge/bridge-api": "export const desktopBridge = () => null;",
    "@/components/settings/sections/schema-settings": "export const SchemaSettings = () => null;",
    "./open-place": "export const openPlace = (...args) => (globalThis.__opened ??= []).push(args);",
  },
});
installDom({ pathname: "/knowledge" });
window.history.replaceState = (_state, _title, url) => { globalThis.__address = url; };
const { createElement } = await import("react");

const calls = [];
const state = { collections: [], removed: [], unreadable: [], kept_days: 30 };
const view = (changes) => ({
  id: "c1", name: "Manuals", description: "", everywhere: true, projects: [], agents: [], status: "empty", running: null, error: null,
  documents: 0, not_read: 0, size: 0, checked_at: 0, sources: [], ...changes,
});
const source = (changes) => ({ id: "s1", kind: "folder", target: "/docs", title: "docs", state: "ready", reason: "", reason_zh: "", checked_at: 1, left_out: 0,
  documents: 2, not_read: 0, size: 10, kept: false, ...changes });
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
globalThis.fetch = async (url, init = {}) => {
  const method = init.method ?? "GET", path = String(url);
  calls.push([method, path, typeof init.body === "string" ? JSON.parse(init.body) : undefined]);
  if (path.includes("/files?")) return path.endsWith("big.txt") ? reply({ error: "x", code: "too_large" }, 413) : reply(state.collections[0]);
  if (path === "/api/knowledge" && method === "GET") return reply(state);
  if (path === "/api/knowledge" && method === "POST") {
    if (JSON.parse(init.body).name === "Taken") return reply({ error: "taken", code: "name_taken" }, 409);
    state.collections = [view({ name: JSON.parse(init.body).name })];
    return reply(state.collections[0]);
  }
  if (path === "/api/knowledge/c1/sources") {
    state.collections = [view({ status: "updating", running: { phase: "reading", done: 1, total: 4, file: "b.pdf" }, sources: [source({ state: "waiting" })] })];
    return reply(state.collections[0]);
  }
  if (path === "/api/knowledge/c1" && method === "DELETE") {
    state.removed = [{ id: "c1", name: "Manuals", removed_at: 1, sources: 1 }]; state.collections = [];
    return reply({ removed: state.removed[0] });
  }
  if (path === "/api/knowledge/c1/restore") { state.collections = [view({ status: "ready" })]; state.removed = []; return reply(state.collections[0]); }
  if (path.startsWith("/api/knowledge/c1/documents?")) {
    const problems = path.includes("problems=true");
    return reply({ total: 1, documents: [problems
      ? { id: 2, source: "s1", path: "/docs/scan.pdf", title: "scan.pdf", state: "damaged", reason: "it holds no text", reason_zh: "没有文字内容", size: 3, passages: 0 }
      : { id: 1, source: "s1", path: "/docs/a.pdf", title: "a.pdf", state: "ready", reason: "", reason_zh: "", size: 3, passages: 1 }] });
  }
  if (path === "/api/knowledge/c1/notes/n1" && method === "GET") return globalThis.__note ? reply(globalThis.__note) : reply({ error: "x", code: "source_not_found" }, 404);
  if (path === "/api/knowledge/c1/notes/n1" && method === "PUT") {
    if (!globalThis.__note) return reply({ error: "x", code: "source_not_found" }, 404);
    return JSON.parse(init.body).version === globalThis.__note.version ? reply(state.collections[0]) : reply({ error: "x", code: "note_changed" }, 409);
  }
  if (path === "/api/knowledge/c1/notes" && method === "POST") return reply({ ...state.collections[0], source: "n2" });
  if (path.startsWith("/api/knowledge/search?")) return reply({ hits: [{ collection: "c1", collection_name: "Manuals", kind: "folder", source: "s1",
    path: "/docs/a.pdf", title: "a.pdf", place: { page: 12 }, heading: "", content: "Close the valve first.", state: "same" }] });
  return reply({}, 404);
};

const { KnowledgePage } = await import("../../components/knowledge/knowledge-page.tsx");
const page = await render(createElement(KnowledgePage, { query: "" }));
const has = (words) => page.container.textContent.includes(words);
const submit = () => page.act(() => page.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
const wait = (ms) => page.act(() => new Promise((done) => setTimeout(done, ms)));

test("nothing yet: the page says what a collection is and makes one", async () => {
  await settle(page);
  assert.ok(has("Give your conversations something to look up"));
  await page.act(() => button(page.container, "New collection").click());
  await typeInto(page, page.container.querySelector("#collection-name"), "Taken");
  await submit();
  await settle(page);
  assert.ok(page.container.querySelector("#collection-failure").textContent.includes("already a collection"), "the refusal stands in the dialog, which stays open");
  await typeInto(page, page.container.querySelector("#collection-name"), "Manuals");
  await submit();
  await settle(page);
  assert.equal(page.container.querySelector("h2").textContent, "Manuals", "the new collection opens");
});

test("a folder is added, its update shows how far it is and can be stopped", async () => {
  await page.act(() => button(page.container, "Folder").click());
  await settle(page);
  assert.deepEqual(calls.find(([method, path]) => method === "POST" && path.endsWith("/sources"))[2], { targets: ["/docs"] });
  assert.ok(has("Reading 2 of 4") && has("b.pdf"));
  assert.equal(page.container.querySelector('[role="progressbar"]').getAttribute("aria-valuenow"), "25");
  await page.act(() => button(page.container, "Stop").click());
  assert.ok(calls.some(([method, path]) => method === "DELETE" && path === "/api/knowledge/c1/update"));
});

test("what could not be read is listed with its reason, and a search opens the page of its passage", async () => {
  state.collections = [view({ status: "attention", documents: 2, not_read: 1, checked_at: 5, sources: [source({ not_read: 1 })] })];
  await page.act(() => globalThis.__changed());
  await wait(30);
  assert.ok(has("a.pdf"));
  await page.act(() => page.container.querySelector('[data-value="problems"]').click());
  await wait(30);
  assert.ok(has("It holds no text"));
  await page.act(() => page.container.querySelector('[data-value="search"]').click());
  await typeInto(page, page.container.querySelector('input[aria-label="Search the collection"]'), "valve");
  await wait(260);
  assert.ok(has("Close the valve first.") && has("page 12"));
  await page.act(() => page.container.querySelector('button[aria-label="Open /docs/a.pdf"]').click());
  assert.deepEqual(globalThis.__opened.at(-1), ["/docs/a.pdf", { page: 12 }]);
});

test("a file sent under a name that is there is replaced only when the person says so, and a refused one keeps no other out", async () => {
  state.collections = [view({ status: "ready", sources: [source({ id: "f1", kind: "file", title: "a.txt", target: "/kept/a.txt", kept: true })] })];
  await page.act(() => globalThis.__changed());
  const chooser = page.container.querySelector('input[type="file"]');
  const choose = async (...names) => {
    Object.defineProperty(chooser, "files", { configurable: true, value: names.map((name) => new File(["x"], name)) });
    Object.defineProperty(chooser, "value", { configurable: true, writable: true, value: "" });
    await page.act(() => chooser.dispatchEvent(new window.Event("change", { bubbles: true })));
    await settle(page);
  };
  globalThis.__asked = [];
  calls.length = 0;
  await choose("a.txt", "big.txt", "c.txt");
  assert.deepEqual(globalThis.__asked.map((one) => one.title), ['Replace "a.txt"?']);
  assert.deepEqual(calls.filter(([, path]) => path.includes("/files?")).map(([, path]) => path.split("name=")[1]), ["a.txt", "big.txt", "c.txt"]);
  assert.ok(has("big.txt: The file is larger than 200 MB."));
  assert.equal(globalThis.__address, "/knowledge?collection=c1", "the address names the open collection");
});

const noteText = () => page.container.querySelector("#note-text");
const save = () => page.act(() => noteText().closest("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
const openNote = async (note) => {
  globalThis.__note = note;
  state.collections = [view({ status: "ready", updated_at: 1, sources: [source({ id: "n1", kind: "note", title: "Lift", target: "", kept: true })] })];
  await page.act(() => globalThis.__changed());
  await settle(page);
  await page.act(() => page.container.querySelector('button[aria-label="Edit Lift"]').click());
  await settle(page);
  calls.length = 0;
};
const sent = () => calls.filter(([method, path]) => method !== "GET" && path.includes("/notes")).map(([method, , body]) => [method, body.text, body.version]);

test("a note changed in another window is not replaced: the person sees both texts and chooses", async () => {
  await openNote({ id: "n1", title: "Lift", text: "old", version: "v1" });
  await typeInto(page, noteText(), "mine");
  globalThis.__note = { id: "n1", title: "Lift", text: "theirs", version: "v2" };
  await save();
  await settle(page);
  assert.ok(has("changed elsewhere while you edited it"));
  assert.deepEqual([noteText().value, page.container.querySelector("#note-other").value], ["mine", "theirs"]);
  await page.act(() => button(page.container, "Go on with this text").click());
  assert.equal(noteText().value, "theirs");
  await page.act(() => button(page.container, "Back to my text").click());
  assert.equal(noteText().value, "mine", "the text left for the other one comes back");
  await save();
  await settle(page);
  assert.deepEqual(sent(), [["PUT", "mine", "v1"], ["PUT", "mine", "v2"]], "it was made from the text now shown");
  assert.equal(noteText(), null);
});

test("both texts are kept, or this one replaces the other", async () => {
  for (const [press, last] of [["Keep both", ["POST", "mine", undefined]], ["Replace it with mine", ["PUT", "mine", "v2"]]]) {
    await openNote({ id: "n1", title: "Lift", text: "old", version: "v1" });
    await typeInto(page, noteText(), "mine");
    globalThis.__note = { id: "n1", title: "Lift", text: "theirs", version: "v2" };
    // Seen as it happens, before anything is saved.
    state.collections = [{ ...state.collections[0], updated_at: 2 }];
    await page.act(() => globalThis.__changed());
    await settle(page);
    assert.ok(has("changed elsewhere while you edited it"));
    if (press === "Keep both") await save(); else await page.act(() => button(page.container, press).click());
    await settle(page);
    assert.deepEqual(sent(), [last]);
  }
});

test("a note nobody edited here shows the new text, and one that was removed is saved as a new one", async () => {
  await openNote({ id: "n1", title: "Lift", text: "old", version: "v1" });
  globalThis.__note = { id: "n1", title: "Lift", text: "theirs", version: "v2" };
  state.collections = [{ ...state.collections[0], updated_at: 2 }];
  await page.act(() => globalThis.__changed());
  await settle(page);
  assert.equal(noteText().value, "theirs");
  await typeInto(page, noteText(), "mine");
  globalThis.__note = null;
  await save();
  await settle(page);
  assert.ok(has("removed elsewhere while you edited it") && noteText().value === "mine");
  await save();
  await settle(page);
  assert.deepEqual(sent().at(-1), ["POST", "mine", undefined]);
});

test("a text whose collection is removed elsewhere is offered by the App", async () => {
  const { useReplyNote, closeReplyNote } = await import("../../lib/knowledge/note-from-reply.ts");
  await openNote({ id: "n1", title: "Lift", text: "old", version: "v1" });
  await typeInto(page, noteText(), "mine");
  const [kept] = state.collections;
  state.collections = [];
  await page.act(() => globalThis.__changed());
  await settle(page);
  assert.deepEqual(useReplyNote.getState(), { text: "mine", title: "Lift" });
  closeReplyNote();
  state.collections = [kept];
  await page.act(() => globalThis.__changed());
  await settle(page);
});

test("a removed collection is offered back", async () => {
  await page.act(() => [...page.container.querySelectorAll("button")].filter((item) => item.textContent.trim() === "Remove").at(-1).click());
  await settle(page);
  assert.ok(has("Give your conversations") && has("Removed"));
  assert.equal(globalThis.__toasts.at(-1).action.label, "Undo");
  await page.act(() => page.container.querySelector('button[aria-label="Restore Manuals"]').click());
  await settle(page);
  assert.deepEqual([state.collections.length, state.removed.length], [1, 0]);
});
