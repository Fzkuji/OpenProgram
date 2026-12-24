// Making an unsent chat private removes what the browser stored of its draft;
// the composer keeps the files and the pasted text and takes more of both.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const KEY = "local_draft";
const state = globalThis.draftState = { activeChatKey: KEY, messageOrder: {}, composerDrafts: {} };
installLoader({ stubs: {
  "@/lib/i18n": STUBS.i18n,
  "@/components/chat/top-bar/menus/harness-menu": "export const useHarness = () => ({});",
  "@/lib/chat/send/session-draft-persistence": "export const updateSessionDraftState = () => {};",
  "@/lib/session-store": `const read = (pick) => pick(globalThis.draftState);
    export const useSessionStore = Object.assign(read, { getState: () => globalThis.draftState });`,
  "@/lib/session-store/conversation-summary": "export const privateChatTitle = () => 'Private chat';",
  "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ renameSessionTab() {} }) };",
  "@/lib/desktop/desktop-bridge": "export const desktopBridge = () => null;",
  "../../top-bar/bound-chat": `export const useBoundChat = () => ({ sessionId: null, chatKey: "${KEY}" });`,
} });
installDom();

/** The one object store of the composer. */
const stored = new Map();
const later = (run) => queueMicrotask(run);
window.indexedDB = { open() {
  const request = {};
  const transaction = () => {
    const tx = { objectStore: () => ({
      put: (value, key) => { stored.set(key, structuredClone(value)); },
      delete: (key) => { stored.delete(key); },
      get: (key) => { const read = {}; later(() => { read.result = stored.get(key); read.onsuccess(); }); return read; },
    }) };
    setTimeout(() => tx.oncomplete?.(), 0);
    return tx;
  };
  later(() => { request.result = { transaction, close() {}, objectStoreNames: { contains: () => true } }; request.onsuccess(); });
  return request;
} };

const { createElement: h } = await import("react");
const { usePrivateChat } = await import("../../../components/chat/composer/state/use-private-chat.ts");
const { useComposerAttachments } = await import("../../../components/chat/composer/attach/use-composer-attachments.ts");
const { pasteStore, placeholderToken } = await import("../../../components/chat/composer/paste/paste-store.ts");

const doc = (id) => ({ id, filename: `${id}.pdf`, ext: "pdf", content: null, dataB64: "eA==", mediaType: "application/pdf", sizeBytes: 1, order: 0 });
const image = (id) => ({ id, previewUrl: null, sizeBytes: 1, order: 0, attachment: { type: "image", data: "eA==", media_type: "image/png", filename: `${id}.png` } });
const settle = () => new Promise((done) => setTimeout(done, 20));

test("the files and pasted text of a draft stay in the composer, not in the browser's storage", async () => {
  stored.set(KEY, { images: [image("before")], docs: [doc("paper")] });
  const pasted = "secret line\n".repeat(300);
  const entry = pasteStore.add(pasted);
  const other = pasteStore.add("another chat\n".repeat(300));
  state.composerDrafts = { [KEY]: `look ${placeholderToken(entry)}`, other: placeholderToken(other) };
  assert.match(localStorage.getItem("composerPasteStore:main"), /secret line/);

  let files, chat;
  function Composer() { files = useComposerAttachments(); chat = usePrivateChat(); return null; }
  const view = await render(h(Composer));
  await view.act(settle);
  assert.deepEqual(files.pendingImages.map((i) => i.id), ["before"]);

  await view.act(async () => { chat.toggle(); await settle(); });
  assert.equal(chat.on, true);
  assert.deepEqual([files.pendingImages.map((i) => i.id), files.pendingDocs.map((d) => d.id)], [["before"], ["paper"]]);
  assert.equal(stored.has(KEY), false);
  assert.doesNotMatch(localStorage.getItem("composerPasteStore:main"), /secret line/);
  assert.match(localStorage.getItem("composerPasteStore:main"), /another chat/);
  assert.equal(pasteStore.get(entry.id).content, pasted, "it is still sent");

  await view.act(async () => { files.addImagesForOwner(KEY, [image("after")]); await settle(); });
  assert.deepEqual(files.pendingImages.map((i) => i.id), ["before", "after"], "a private chat takes files");
  assert.equal(stored.has(KEY), false);

  await view.act(async () => { chat.toggle(); await settle(); });
  assert.match(localStorage.getItem("composerPasteStore:main"), /secret line/, "its draft is stored again, so the text is too");
  await view.act(async () => { files.addImagesForOwner(KEY, [image("last")]); await settle(); });
  assert.deepEqual(stored.get(KEY).images.map((i) => i.id), ["before", "after", "last"]);
  await view.unmount();
});
