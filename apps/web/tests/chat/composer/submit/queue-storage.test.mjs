/**
 * Queue persistence: rows survive a reload or restart through localStorage,
 * and a starting window takes only the rows of windows whose lock is free.
 * Web Locks and both storages are in-memory doubles.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

const store = new Map();
globalThis.localStorage = {
  getItem: key => store.get(key) ?? null,
  setItem: (key, value) => store.set(key, String(value)),
  removeItem: key => store.delete(key),
};
const tab = new Map();
globalThis.sessionStorage = {
  getItem: key => tab.get(key) ?? null,
  setItem: (key, value) => tab.set(key, String(value)),
  removeItem: key => tab.delete(key),
};
const held = new Set(["openprogram.send-queue.window:live"]);
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { locks: {
  async request(name, callback) {
    held.add(name);
    const result = callback({ name });
    if (name.startsWith("openprogram.send-queue.window:")) return result;
    try { return await result; } finally { held.delete(name); }
  },
  async query() { return { held: [...held].map(name => ({ name })) }; },
} } });

const { saveQueues, parseQueues, adoptOrphanedQueues } = await import("../../../../lib/chat/send/queue-storage.ts");
const KEY = "openprogram.send-queue.v2";
const row = (id, text, extra = {}) => ({ id, text, queuedAt: 1, thinking: "medium", webSearchEnabled: false, background: false, ...extra });
const command = { type: "execution.command", action: "execution.steer", command_id: "c", execution_id: "e",
  expected_version: 7, payload: { message: "steer" } };

test("a window saves its rows under its own entry, never attachment bytes", async () => {
  await adoptOrphanedQueues();
  saveQueues({ A: [row("q1", "plain"), row("q2", "file", { docs: [{ dataB64: "secret" }] })] });
  const saved = JSON.parse(store.get(KEY));
  const [own] = Object.values(saved);
  assert.deepEqual(own.A.map(r => r.id), ["q1", "q2"]);
  assert.equal(own.A[0].attachmentsStored, undefined);
  assert.equal(own.A[1].attachmentsStored, true);
  assert.equal(JSON.stringify(saved).includes("secret"), false);
  // Read back, a row with files waits for them instead of sending bare.
  const parsed = parseQueues(own);
  assert.equal(parsed.A[1].attachmentsPending, true);
  assert.equal("attachmentsStored" in parsed.A[1], false);
  assert.equal(parsed.A[0].attachmentsPending, undefined);
  saveQueues({});
  assert.equal(store.has(KEY), false);
});

test("a starting window adopts the rows of gone windows only, once", async () => {
  store.set(KEY, JSON.stringify({
    gone: { A: [row("g1", "typed before the restart")], B: [row("g2", "steer", { steerCommand: command })] },
    live: { A: [row("l1", "another open window")] },
  }));
  tab.set("openprogram.pending-steers.v1", JSON.stringify({ C: [row("t1", "held", { steerError: "cancelled" })] }));
  const adopted = await adoptOrphanedQueues();
  assert.deepEqual(adopted.A.map(r => r.text), ["typed before the restart"]);
  assert.deepEqual(adopted.B[0].steerCommand, { command_id: "c", execution_id: "e" }, "asked about before it is sent");
  assert.equal(adopted.B[0].deliveryError, false);
  assert.deepEqual([adopted.C[0].deliveryError, adopted.C[0].deliveryReason], [true, "stopped"]);
  const saved = JSON.parse(store.get(KEY));
  assert.equal(saved.gone, undefined);
  assert.deepEqual(saved.live.A.map(r => r.id), ["l1"]);
  assert.equal(tab.has("openprogram.pending-steers.v1"), false);
  assert.deepEqual(await adoptOrphanedQueues(), {});
});

test("invalid rows and blocked storage are ignored", async () => {
  assert.deepEqual(parseQueues("not rows"), {});
  assert.deepEqual(parseQueues({ A: [row("x", "t", { steerCommand: { ...command, command_id: "" } })] }), {});
  const previous = globalThis.localStorage;
  globalThis.localStorage = { getItem() { throw Error("blocked"); }, setItem() { throw Error("blocked"); }, removeItem() { throw Error("blocked"); } };
  try {
    assert.doesNotThrow(() => saveQueues({ A: [row("q", "t")] }));
    assert.deepEqual(await adoptOrphanedQueues(), {});
  } finally { globalThis.localStorage = previous; }
});

test("a pending attachment receipt survives a reload without writing the file into local storage", () => {
  const steerCommand = { ...command, payload: {
    message: "[attachment: notes.txt (txt, 1 KB)]\n\nsee notes",
    attachments: [{ type: "document", filename: "notes.txt", data: "private-bytes" }],
  } };
  saveQueues({ A: [row("file-steer", "see notes", {
    docs: [{ filename: "notes.txt", dataB64: "private-bytes" }], steerCommand,
  })] });
  const serialized = store.get(KEY);
  const own = Object.values(JSON.parse(serialized)).find(queues => queues.A?.[0]?.id === "file-steer");
  const restored = parseQueues(own).A?.[0];
  assert.equal(restored?.steerCommand?.command_id, "c");
  assert.equal(restored?.steerCommand?.execution_id, "e");
  assert.equal(restored?.attachmentsPending, true);
  assert.equal(restored?.text, "see notes");
  assert.equal("payload" in restored.steerCommand, false);
  assert.equal(serialized.includes("private-bytes"), false);
  saveQueues({});
});

test("reload retains the delivery outcome without changing the original request", () => {
  for (const reason of ["request_conflict", "unconfirmed"]) {
    saveQueues({ A: [row("failed", "text", {
      branchId: "A", deliveryError: true, deliveryReason: reason, request: {
        requestId: "original", branchId: "A", outcome: reason === "unconfirmed" ? "unanswered" : "refused",
      },
    })] });
    const own = Object.values(JSON.parse(store.get(KEY))).find(q => q.A?.[0]?.id === "failed");
    const [restored] = parseQueues(own).A;
    assert.equal(restored.deliveryError, true);
    assert.equal(restored.deliveryReason, reason);
    assert.equal(restored.request.requestId, "original");
    assert.equal(restored.request.branchId, "A");
    assert.equal(restored.branchId, "A");
    assert.equal(restored.request.outcome, reason === "unconfirmed" ? "unanswered" : "refused");
    saveQueues({});
  }
});

test("an unanswered request cannot be restored to a different branch", () => {
  const request = { requestId: "r2", branchId: "original", outcome: "unanswered" };
  const parsed = parseQueues({ A: [
    row("q1", "changed", { request, branchId: "wrong" }),
    row("q2", "missing", { request }),
    row("q3", "same", { request, branchId: "original" }),
    row("q4", "malformed", { request: { requestId: null }, branchId: "wrong" }),
  ] });
  assert.deepEqual(parsed.A.map(r => r.branchId), [undefined, undefined, "original", undefined]);
  assert.deepEqual(parsed.A.slice(0, 3).map(r => r.request), [request, request, request]);
});

test("a queued message keeps its request id across a reload; a malformed one is replaced and waits for the person", () => {
  const request = { requestId: "r1", branchId: null, outcome: "unanswered" };
  const parsed = parseQueues({ A: [row("q1", "came back", { request }), row("q2", "bad", { request: { requestId: 3 } }),
    row("q3", "bad too", { request: { ...request, outcome: "lost" } })] });
  assert.deepEqual(parsed.A[0].request, request);
  for (const bad of parsed.A.slice(1)) {
    assert.ok(bad.request.requestId);
    assert.deepEqual([bad.request.outcome, bad.deliveryError], ["unsent", true]);
  }
});

test("taking over a failed file read preserves its attachment IDs through a second reload", async () => {
  const blocked = row("files", "see files", {
    branchId: "original", deliveryError: true, attachmentsStored: true, storedAttachmentIds: ["img", "doc"],
  });
  store.set(KEY, JSON.stringify({ gone: { A: [blocked] }, live: { B: [row("busy", "another window")] } }));
  const adopted = await adoptOrphanedQueues();
  assert.equal(adopted.A[0].attachmentsPending, true);
  assert.equal(adopted.A[0].deliveryError, true);
  const [own] = Object.values(JSON.parse(store.get(KEY))).filter(queues => queues.A);
  const reloaded = parseQueues(own);
  assert.deepEqual(reloaded.A[0].storedAttachmentIds, ["img", "doc"]);
  assert.equal(reloaded.A[0].branchId, "original");
  assert.deepEqual(await adoptOrphanedQueues(), {});
  assert.equal(JSON.parse(store.get(KEY)).live.B[0].id, "busy");
  saveQueues({});
});
