/**
 * Rows a reload restored wait for their session's run state: until then an
 * interrupted turn may still be continued, which a sent message would replace.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });
localStorage.setItem("openprogram.send-queue.v2", JSON.stringify({ gone: { A: [
  { id: "unowned", text: "older draft", queuedAt: 0, thinking: "medium", webSearchEnabled: false, background: false },
  { id: "q1", text: "typed before the reload", branchId: "first", queuedAt: 1, thinking: "medium", webSearchEnabled: false, background: false,
    request: { requestId: "saved-id", branchId: null, outcome: "unsent" } },
] } }));
Object.defineProperty(navigator, "locks", { configurable: true, value: {
  request: async (_name, callback) => callback({}),
  query: async () => ({ held: [] }),
} });

const { useSendQueue, registerChatSender, reconcileAfterSessionLoad } = await import("../../../lib/chat/send/send-queue.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

test("a restored row is sent once its session is known to be idle and decided", async () => {
  const sent = [];
  registerChatSender((args) => { sent.push(args); return true; });
  useSessionStore.getState().setComposerSettings({ active_branch_id: "first" }, "A");
  for (let i = 0; i < 50 && !useSendQueue.getState().queues.A; i++) await settle();
  // What reading its files back does when they arrive.
  useSendQueue.getState().drain("A");
  assert.deepEqual(sent, []);
  reconcileAfterSessionLoad("A", false, null, true, true);
  await settle();
  assert.deepEqual(sent, []);
  reconcileAfterSessionLoad("A", false, null);
  await settle();
  assert.deepEqual(sent.map((send) => send.text), ["typed before the reload"]);
  assert.deepEqual(sent.map((send) => [send.branchId, send.request.requestId]), [["first", "saved-id"]]);
  assert.deepEqual(useSendQueue.getState().queues.A.map((row) => [row.id, row.branchId]), [["unowned", undefined]]);
});
