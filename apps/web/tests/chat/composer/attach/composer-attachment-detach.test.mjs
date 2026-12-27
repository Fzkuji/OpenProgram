/**
 * The real useComposerAttachments hook, rendered with React: a submitted
 * file leaves the composer when the socket accepts the frame (the backend
 * ACK can trail it by seconds), and a rejection puts it back in place.
 * IndexedDB, the session store and the desktop bridge are test doubles.
 */
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { parseHTML } from "linkedom";

const webRoot = new URL("../../../../", import.meta.url);
const host = globalThis.__attachDetach = { saved: [], stored: { images: [], docs: [] }, activeChatKey: "A" };
const mocks = {
  "@/lib/session-store": `const host = globalThis.__attachDetach;
    export const useSessionStore = (select) => select({ activeChatKey: host.activeChatKey });`,
  "@/lib/desktop/desktop-bridge": "export const desktopBridge = () => globalThis.__attachDetach.bridge ?? null;",
  "./attach-idb": `const host = globalThis.__attachDetach;
    export const markAttachmentOwnerClosed = () => {};
    export const attachmentOwnerIsClosed = () => false;
    export const onAttachmentOwnerClosed = () => () => {};
    export const loadAttachments = async () => host.stored;
    export const saveAttachments = async (key, data) => { host.saved.push([key, data]); };
    export const deleteAttachments = async () => {};`,
};
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (Object.hasOwn(mocks, specifier)) {
      return { url: "data:text/javascript," + encodeURIComponent(mocks[specifier]), shortCircuit: true };
    }
    const base = specifier.startsWith("@/")
      ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier)
        ? new URL(specifier, context.parentURL).href : null;
    if (base) {
      for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        const url = base + suffix;
        if (existsSync(fileURLToPath(url))) return { url, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const parsed = parseHTML('<!doctype html><html><body><div id="root"></div></body></html>');
globalThis.window = parsed.window;
globalThis.document = parsed.document;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const revoked = [];
globalThis.URL.revokeObjectURL = (url) => { revoked.push(url); };

const { useComposerAttachments } = await import(
  "../../../../components/chat/composer/attach/use-composer-attachments.ts"
);

function doc(id, order) {
  return { id, filename: `${id}.pdf`, ext: "pdf", content: null, dataB64: null,
    mediaType: "application/pdf", sizeBytes: 10, order };
}
function image(id, order) {
  return { id, previewUrl: `blob:${id}`, sizeBytes: 10, order,
    attachment: { type: "image", data: "aaa", media_type: "image/png", filename: `${id}.png` } };
}

async function mount(stored, ownsPane = false) {
  host.stored = stored;
  host.saved = [];
  revoked.length = 0;
  let hook;
  function Probe() { hook = useComposerAttachments(undefined, undefined, ownsPane); return null; }
  const root = createRoot(document.getElementById("root"));
  await act(async () => { root.render(createElement(Probe)); });
  await act(async () => { await Promise.resolve(); });
  return { get: () => hook, unmount: () => act(async () => root.unmount()) };
}

test("a submitted file leaves the composer on send and its preview is freed on ACK", async () => {
  const view = await mount({ images: [image("shot", 0)], docs: [doc("statement", 1)] });
  assert.deepEqual(view.get().pendingDocs.map((d) => d.id), ["statement"]);
  let submitted;
  await act(async () => {
    submitted = view.get().detachForSubmit("A", { imageIds: ["shot"], docIds: ["statement"] });
  });
  assert.deepEqual(view.get().pendingDocs, []);
  assert.deepEqual(view.get().pendingImages, []);
  assert.deepEqual(revoked, [], "the preview stays alive until the backend decides");
  await act(async () => { submitted.release(); submitted.restore(); });
  assert.deepEqual(revoked, ["blob:shot"]);
  assert.deepEqual(view.get().pendingImages, [], "a settled send cannot come back");
  await view.unmount();
});

test("a rejected send puts its files back beside files added since", async () => {
  const view = await mount({ images: [], docs: [doc("first", 0), doc("kept", 1)] });
  let submitted;
  await act(async () => {
    submitted = view.get().detachForSubmit("A", { imageIds: [], docIds: ["first"] });
  });
  assert.deepEqual(view.get().pendingDocs.map((d) => d.id), ["kept"]);
  await act(async () => { submitted.restore(); });
  assert.deepEqual(view.get().pendingDocs.map((d) => d.id).sort(), ["first", "kept"]);
  assert.equal(view.get().pendingDocs.find((d) => d.id === "first").order, 0);
  assert.deepEqual(host.saved.at(-1)[1].docs.map((d) => d.id).sort(), ["first", "kept"]);
  assert.deepEqual(revoked, []);
  await view.unmount();
});

test("attachmentIds reads what the composer holds now, without a render", async () => {
  const view = await mount({ images: [image("shot", 0)], docs: [doc("statement", 1)] });
  const { attachmentIds, detachForSubmit } = view.get();
  assert.deepEqual(attachmentIds("A"), ["shot", "statement"]);
  assert.equal(attachmentIds("B"), null, "B's stored files were never read");
  await act(async () => {
    const submitted = detachForSubmit("A", { imageIds: ["shot"], docIds: [] });
    assert.deepEqual(attachmentIds("A"), ["statement"]);
    submitted.restore();
    assert.deepEqual(attachmentIds("A").sort(), ["shot", "statement"]);
  });
  await view.unmount();
});

test("the stored copy keeps a sent file until the send is settled, and another composer does not show it", async () => {
  const ids = (data) => data.docs.map((d) => d.id).sort();
  const view = await mount({ images: [], docs: [doc("sent", 0), doc("kept", 1)] });
  let submitted;
  await act(async () => { submitted = view.get().detachForSubmit("A", { imageIds: [], docIds: ["sent"] }); });
  assert.deepEqual(ids(host.saved.at(-1)[1]), ["kept", "sent"]);
  await view.unmount();

  const other = await mount({ images: [], docs: [doc("sent", 0), doc("kept", 1)] });
  assert.deepEqual(other.get().pendingDocs.map((d) => d.id), ["kept"]);
  host.stored = { images: [], docs: [doc("sent", 0), doc("kept", 1), doc("new", 2)] };
  await act(async () => { submitted.release(); await Promise.resolve(); });
  assert.deepEqual(ids(host.saved.at(-1)[1]), ["kept", "new"], "files stored since stay");
  await other.unmount();
});

test("Live Control keeps unsaved files and applies removals to the same pane without a disk reload", async () => {
  let receive;
  const sent = [];
  const previous = { ...image("local", 0), previewUrl: null };
  host.bridge = { windowId: "live-control-bar", liveControl: {
    onHandoffFiles: (handler) => { receive = handler; return () => { receive = null; }; },
    takeHandoffFiles: async () => ({ draftKey: "A", files: { images: [previous], docs: [doc("private", 1)] } }),
    syncDraft: (payload) => sent.push(payload),
  } };
  const view = await mount({ images: [], docs: [] }, true);
  try {
    assert.equal(view.get().pendingImages[0]?.id, "local");
    assert.ok(view.get().pendingImages[0].previewUrl);
    assert.equal(view.get().pendingDocs[0].id, "private");
    assert.equal(host.saved.length, 0, "reading a private snapshot must not persist it");
    await act(async () => view.get().removeImage("local"));
    assert.deepEqual(sent.at(-1)?.files.images, []);
    assert.equal(sent.at(-1)?.draftKey, "A");
    await act(async () => receive({ draftKey: "other", files: { images: [], docs: [] } }));
    assert.equal(view.get().pendingDocs.length, 1);
    await act(async () => receive({ draftKey: "A", files: { images: [], docs: [] } }));
    assert.equal(view.get().pendingDocs.length, 0);
    assert.equal(sent.length, 1, "receiving a snapshot must not echo it");
  } finally {
    await view.unmount();
    delete host.bridge;
  }
  assert.equal(receive, null);
});

test("a late file read updates its placeholder without undoing floating additions or removals", async () => {
  const { filesForHandoff } = await import("../../../../components/chat/composer/attach/attachment-session-cache.ts");
  const a = image("A", 0);
  const b = { ...doc("B", 1), loading: true };
  const first = filesForHandoff([a], [b]);
  assert.equal(first?.images[0].id, "A");
  assert.equal(first.images[0].previewUrl, null);
  let receive;
  const sent = [];
  host.bridge = { windowId: "live-control-bar", liveControl: {
    onHandoffFiles: (handler) => { receive = handler; return () => { receive = null; }; },
    takeHandoffFiles: async () => ({ draftKey: "A", files: first }),
    syncDraft: (payload) => sent.push(payload),
  } };
  const view = await mount({ images: [], docs: [] }, true);
  try {
    await act(async () => view.get().addImagesForOwner("A", [image("C", 2)]));
    assert.deepEqual(sent.at(-1)?.files.images.map((row) => row.id), ["A", "C"]);
    const completed = { draftKey: "A", pendingOnly: true, files: { images: [], docs: [doc("B", 1)] } };
    await act(async () => receive(completed));
    assert.deepEqual(view.get().pendingImages.map((row) => row.id), ["A", "C"]);
    assert.equal(view.get().pendingDocs[0].filename, "B.pdf");
    assert.ok(!view.get().pendingDocs[0].loading);
    await act(async () => view.get().removeDoc("B"));
    await act(async () => receive(completed));
    assert.deepEqual(view.get().pendingDocs, []);
  } finally {
    await view.unmount();
    delete host.bridge;
  }
});

test("a file still being read by the closing bar never blocks the original composer", async () => {
  let receive, end;
  host.bridge = { windowId: "main", liveControl: {
    onHandoffFiles: (fn) => { receive = fn; return () => { receive = null; }; },
    onFloatingExited: (fn) => { end = fn; return () => { end = null; }; },
  } };
  const source = { ...doc("source", 0), loading: true };
  const view = await mount({ images: [], docs: [source] }, true);
  try {
    const deliver = (loading) => receive({
      draftKey: "A", files: { images: [{ ...image("bar", 1), loading }], docs: [source] },
    });
    await act(async () => deliver(true));
    assert.equal(view.get().pendingImages.length, 0);
    assert.equal(view.get().pendingDocs[0]?.id, "source");
    await act(async () => deliver(false));
    await act(async () => end());
    assert.equal(view.get().pendingImages[0]?.id, "bar");
    assert.equal(view.get().imageError, null, "the read finished during the return");
    await act(async () => receive({ draftKey: "A", files: {
      images: [image("bar", 1)], docs: [source, { ...doc("lost", 2), loading: true }],
    } }));
    await act(async () => end());
    assert.deepEqual(view.get().pendingDocs.map((row) => row.id), ["source"]);
    assert.match(view.get().imageError, /loading|读取|读完/);
  } finally {
    await view.unmount();
    delete host.bridge;
  }
  assert.equal(end, null);
});
