/**
 * A message queued in a conversation that the page has not read yet: its
 * branch is unknown then, and the first read names it.
 */
import assert from "node:assert/strict";
import test, { beforeEach } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });
const {
  useSendQueue, enqueueMessage, registerChatSender, reconcileAfterSessionLoad,
} = await import("../../../lib/chat/send/send-queue.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { branchSettingsPatch } = await import("../../../lib/session-store/branch-settings.ts");

const { forgetWorkerCapabilities, noteWorkerCapabilities } = await import("../../../lib/net/ws/worker-capabilities.ts");
const announce = () => noteWorkerCapabilities({ capabilities: ["waiting_messages", "repeat_send"] });

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const draft = (text) => ({ text, thinking: "medium", webSearchEnabled: false, background: false });
const settings = (sid) => useSessionStore.getState().composerSettingsBySession[sid] ?? {};
/** What a session load does with the branch it names. */
const load = (sid, branch) => {
  useSessionStore.getState().setComposerSettings(branchSettingsPatch(settings(sid), branch, {}), sid);
  reconcileAfterSessionLoad(sid, false, null);
};
const branches = (sid) => (useSendQueue.getState().queues[sid] ?? []).map((row) => row.branchId);

const sent = [];
registerChatSender((args) => { sent.push([args.sessionId, args.text, args.branchId]); return true; });
beforeEach(forgetWorkerCapabilities);

test("a message queued before the first read is sent to the branch the read names", async () => {
  enqueueMessage("unread", draft("typed at once"));
  assert.deepEqual(branches("unread"), [null]);
  load("unread", "br-1");
  announce();
  await settle();
  assert.deepEqual(sent.splice(0), [["unread", "typed at once", "br-1"]]);
});

test("a switch made before the first read leaves the message to the user", async () => {
  enqueueMessage("switched", draft("for the branch shown before"));
  useSessionStore.getState().setComposerSettings({ active_branch_id: "br-2", branchSettingsPending: true }, "switched");
  load("switched", "br-2");
  announce();
  await settle();
  assert.deepEqual(sent.splice(0), []);
  assert.deepEqual(branches("switched"), [null]);
});

test("a message queued on one branch goes there when another one is shown", async () => {
  load("known", "br-1");
  enqueueMessage("known", draft("for br-1"));
  load("known", "br-2");
  announce();
  await settle();
  assert.deepEqual(sent.splice(0), [["known", "for br-1", "br-1"]]);
});
