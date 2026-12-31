/**
 * Queued rows with files survive a reload: the bytes go to the composer's
 * IndexedDB store (an in-memory double here), localStorage keeps only the
 * row, and a restored row sends with its files or waits for a retry.
 */
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      const base = new URL(`../../../../${specifier.slice(2)}`, import.meta.url).href;
      const file = `${base}.ts`;
      const url = existsSync(fileURLToPath(file)) ? file : `${base}/index.ts`;
      return { url, shortCircuit: true };
    }
    if (specifier.startsWith(".") && !/\.[a-z]+$/.test(specifier)) {
      const base = new URL(specifier, context.parentURL).href;
      const file = `${base}.ts`;
      const url = existsSync(fileURLToPath(file)) ? file : `${base}/index.ts`;
      return { url, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };

const idb = new Map();
const backend = {
  async save(id, data) { idb.set(id, structuredClone(data)); },
  async load(id) { return idb.has(id) ? structuredClone(idb.get(id)) : null; },
  async remove(id) { idb.delete(id); },
};
const { setQueuedAttachmentBackend, syncQueuedAttachments } = await import("../../../../lib/chat/send/queued-attachment-store.ts");
setQueuedAttachmentBackend(backend);
const { noteWorkerCapabilities } = await import("../../../../lib/net/ws/worker-capabilities.ts");
noteWorkerCapabilities({ capabilities: ["waiting_messages", "repeat_send"] });
const { useSendQueue, registerChatSender, restorePendingAttachments, forgetQueuedSends } = await import("../../../../lib/chat/send/send-queue.ts");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");

const image = {
  id: "img", sizeBytes: 3, previewUrl: "blob:x",
  attachment: { type: "image", data: "AAA=", media_type: "image/png", filename: "a.png" },
};
const doc = { id: "doc", filename: "notes.txt", ext: "txt", dataB64: "bm90ZXM=", sizeBytes: 5 };
const settings = { thinking: "medium", webSearchEnabled: false, background: false };
const flush = () => syncQueuedAttachments({}, {});

test("enqueue stores the files, removal drops them, a restored row keeps them", async () => {
  useSessionStore.getState().setRunningTaskFor("S", { session_id: "S", msg_id: "busy" });
  const id = useSendQueue.getState().enqueue("S", { ...settings, text: "see files", images: [image], docs: [doc] });
  await flush();
  assert.equal(idb.get(id).images[0].attachment.data, "AAA=");
  assert.equal(idb.get(id).docs[0].dataB64, "bm90ZXM=");

  // A failed send pops the row and puts it back: its files must remain.
  const row = useSendQueue.getState().queues.S[0];
  useSendQueue.getState().remove("S", id);
  useSendQueue.setState(s => ({ queues: { ...s.queues, S: [row] } }));
  await flush();
  assert.ok(idb.has(id));

  useSendQueue.getState().removeDraft("S", id);
  await flush();
  assert.equal(idb.has(id), false);
  useSessionStore.getState().setRunningTaskFor("S", null);
});

test("a restored row waits for its files and then sends them", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  useSessionStore.getState().setComposerSettings({ active_branch_id: "restored" }, "R");
  idb.set("q-restored", { images: [{ ...image, previewUrl: null }], docs: [doc] });
  useSendQueue.setState(s => ({ queues: { ...s.queues, R: [
    { id: "q-restored", branchId: "restored", text: "with files", queuedAt: 1, ...settings, attachmentsPending: true,
      request: { requestId: "r1", branchId: null, outcome: "unsent" } },
  ] } }));
  useSendQueue.getState().drain("R");
  assert.equal(sent.length, 0, "never sends without its files");
  assert.equal(useSendQueue.getState().beginEdit("R", "q-restored"), false);

  await restorePendingAttachments("R");
  assert.equal(sent.length, 1);
  assert.equal(sent[0].branchId, "restored");
  assert.equal(sent[0].attachments.length, 2, "image and document bytes travel inline");
  assert.equal(sent[0].attachments[0].data, "AAA=");
  await flush();
  assert.equal(idb.has("q-restored"), true, "kept until the server has the message");
  sent[0].onAck();
  await flush();
  assert.equal(idb.has("q-restored"), false);
});

test("a send without an answer puts the row back with its files; a deleted conversation drops them", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  const id = useSendQueue.getState().enqueue("D", { ...settings, text: "see files", docs: [doc] });
  useSendQueue.getState().drain("D");
  await flush();
  assert.ok(idb.has(id));
  sent[0].onReject({});
  await flush();
  assert.ok(idb.has(id), "the row is back in the queue");
  useSendQueue.getState().retryDraft("D", id);
  assert.equal(sent.length, 2);
  forgetQueuedSends(["D"]);
  await flush();
  assert.equal(idb.has(id), false);
});

test("a restored row whose files are gone keeps its text and waits for a retry", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  useSendQueue.setState(s => ({ queues: { ...s.queues, G: [
    { id: "q-gone", text: "lost files", queuedAt: 1, ...settings, attachmentsPending: true,
      request: { requestId: "r2", branchId: null, outcome: "unsent" } },
  ] } }));
  await restorePendingAttachments("G");
  assert.equal(sent.length, 0);
  const [row] = useSendQueue.getState().queues.G;
  assert.equal(row.deliveryError, true);
  assert.equal(row.attachmentsPending, false);
});

const { storableQueues, parseQueues } = await import("../../../../lib/chat/send/queue-storage.ts");
const afterRestore = () => new Promise(resolve => setImmediate(resolve));

function restoreRow(sessionId, text, docs = [doc]) {
  const id = "q-" + sessionId;
  const row = { ...settings, id, text, branchId: "original", queuedAt: 1, docs, images: [image] };
  const restored = parseQueues(JSON.parse(JSON.stringify(storableQueues({ [sessionId]: [row] }))));
  useSessionStore.getState().setComposerSettings({ active_branch_id: "original" }, sessionId);
  useSendQueue.setState(s => ({ queues: { ...s.queues, ...restored } }));
  return id;
}

for (const caption of ["read both", ""]) {
  test("missing files cannot be retried as " + (caption ? "a caption" : "an empty message"), async () => {
    const session = caption ? "caption" : "only-files";
    const sent = [];
    registerChatSender(args => { sent.push(args); return true; });
    const id = restoreRow(session, caption);
    await restorePendingAttachments(session);
    const queue = useSendQueue.getState();
    queue.retryDraft(session, id);
    await afterRestore();
    assert.deepEqual(sent.map(item => item.text), []);
    assert.ok(queue.beginEdit(session, id));
    assert.equal(queue.updateDraft(session, id, { text: "edited without files" }), false);
    queue.endEdit(session, id);
    queue.drain(session);
    assert.equal(sent.length, 0);
    queue.clearDrafts(session);
    assert.equal(useSendQueue.getState().queues[session], undefined);
    await flush();
  });
}

test("a failed read retains the files and their reference, even after another window takes over", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  const id = restoreRow("later", "read both");
  idb.set(id, { docs: [doc], images: [image] });
  setQueuedAttachmentBackend({ ...backend, async load() { throw Error("temporarily blocked"); } });
  try {
    await restorePendingAttachments("later");
    await flush();
    assert.ok(idb.has(id), "a failed read must not delete the IndexedDB record");
    const saved = storableQueues({ later: useSendQueue.getState().queues.later });
    assert.equal(saved.later[0].attachmentsStored, true);
    const next = parseQueues(JSON.parse(JSON.stringify(saved)));
    useSendQueue.setState(s => ({ queues: { ...s.queues, ...next } }));
  } finally {
    setQueuedAttachmentBackend(backend);
  }
  await restorePendingAttachments("later");
  assert.equal(sent.length, 0, "a previously failed row needs review");
  useSendQueue.getState().retryDraft("later", id);
  await afterRestore();
  assert.deepEqual(sent.map(item => item.attachments.map(file => file.data)), [["AAA=", "bm90ZXM="]]);
  sent[0].onAck();
  await flush();
  assert.equal(idb.has(id), false);
});

test("partial and stale attachment reads never release the row, but a complete retry does", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  const id = restoreRow("partial", "read both");
  idb.set(id, { images: [], docs: [doc] });
  await restorePendingAttachments("partial");
  assert.equal(sent.length, 0);
  idb.set(id, { images: [image], docs: [{ ...doc, id: "previous-edit" }] });
  useSendQueue.getState().retryDraft("partial", id);
  await afterRestore();
  assert.equal(sent.length, 0);
  idb.set(id, { images: [image], docs: [doc] });
  useSendQueue.getState().retryDraft("partial", id);
  useSendQueue.getState().retryDraft("partial", id);
  await afterRestore();
  assert.deepEqual(sent.map(item => item.attachments.map(file => file.filename)), [["a.png", "notes.txt"]]);
  sent[0].onAck();
  await flush();
});

test("an edit can replace unreadable files, while cancellation preserves the original reference", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  const id = restoreRow("replace", "replace both");
  await restorePendingAttachments("replace");
  const queue = useSendQueue.getState();
  assert.ok(queue.beginEdit("replace", id));
  queue.endEdit("replace", id);
  queue.drain("replace");
  assert.equal(sent.length, 0);
  assert.equal(storableQueues(useSendQueue.getState().queues).replace[0].attachmentsStored, true);
  assert.ok(queue.beginEdit("replace", id));
  assert.equal(queue.updateDraft("replace", id, { text: "changed", docs: [{ ...doc, dataB64: null }] }), false);
  const replacement = { ...doc, id: "replacement", dataB64: "eA==" };
  assert.ok(queue.updateDraft("replace", id, { text: "changed", docs: [replacement] }));
  await flush();
  assert.equal(idb.get(id).docs[0].id, replacement.id);
  queue.drain("replace");
  assert.deepEqual(sent.map(item => item.attachments.map(file => file.data)), [["eA=="]]);
  sent[0].onAck();
  await flush();
});

test("files returning after a branch switch go to the branch the message was written for", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  const id = restoreRow("switch", "stay here");
  await restorePendingAttachments("switch");
  idb.set(id, { images: [image], docs: [doc] });
  useSendQueue.getState().retryDraft("switch", id);
  useSessionStore.getState().setComposerSettings({ active_branch_id: "other" }, "switch");
  await afterRestore();
  assert.deepEqual(sent.map(item => item.branchId), ["original"]);
  sent[0].onAck();
  await flush();
  assert.equal(idb.has(id), false);
});

test("a late attachment read cannot restore a cleared queue or block a later message", async () => {
  const sent = [];
  registerChatSender(args => { sent.push(args); return true; });
  const id = restoreRow("clear", "with files");
  const queue = useSendQueue.getState();
  queue.enqueue("clear", { ...settings, text: "next" });
  await restorePendingAttachments("clear");
  assert.deepEqual(sent.map(item => item.text), ["next"]);
  sent[0].onAck();
  idb.set(id, { images: [image], docs: [doc] });
  let finish;
  setQueuedAttachmentBackend({ ...backend, async load() { return new Promise(resolve => { finish = resolve; }); } });
  try {
    queue.retryDraft("clear", id);
    await afterRestore();
    queue.clearDrafts("clear");
    assert.equal(useSendQueue.getState().queues["clear"], undefined);
    finish({ images: [image], docs: [doc] });
    await afterRestore();
    await flush();
    assert.equal(useSendQueue.getState().queues.clear, undefined);
    assert.equal(idb.has(id), false);
    assert.deepEqual(sent.map(item => item.text), ["next"]);
  } finally {
    setQueuedAttachmentBackend(backend);
  }
});
