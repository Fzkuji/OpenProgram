/**
 * Quick Entry prompts for a chat whose composer holds a draft, over the real
 * inbox, submit hook, queue, sender and store. The socket, the slash registry
 * and the attachment hook are test doubles.
 */
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({ transpileTs: true });
installDom({ pathname: "/chat" });
globalThis.WebSocket = { OPEN: 1 };
globalThis.fetch = window.fetch = async () => new Response("{}", { status: 200 });

const { createElement } = await import("react");
const { setSocket } = await import("../../../../lib/net/ws/socket.ts");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");
const { useSendQueue, forgetQueuedSends } = await import("../../../../lib/chat/send/send-queue.ts");
const { settleSendsOnDisconnect } = await import("../../../../lib/net/ws/unacked-sends.ts");
const { noteWorkerCapabilities } = await import("../../../../lib/net/ws/worker-capabilities.ts");
noteWorkerCapabilities({ capabilities: ["waiting_messages", "repeat_send"] });
const { queueComposerPrompt } = await import("../../../../lib/chat/composer-inbox.ts");
const { useChatSubmit } = await import("../../../../components/chat/composer/submit/use-chat-submit.ts");
const { useQuickPrompts } = await import("../../../../components/chat/composer/submit/use-quick-prompts.ts");

const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 5)); };
const store = () => useSessionStore.getState();
const queue = () => useSendQueue.getState().queues[sid] ?? [];
const draft = () => store().composerDrafts[sid] ?? "";
const doc = { id: "d1", filename: "a.txt", ext: "txt", sizeBytes: 3, content: "abc", dataB64: "YWJj", order: 0 };
let sid, count = 0, sent, view, detached, options, blocked, slashRun;

function Composer() {
  const input = useSessionStore((s) => s.composerDrafts[sid] ?? "");
  const isRunning = useSessionStore((s) => Boolean(s.runningTasks[sid]));
  const { submit } = useChatSubmit({
    bound: sid, input, activeChatKey: sid, currentSessionId: sid, isRunning,
    noEnabledModels: false, promptNeedModel() {}, send: () => true,
    setComposerInputFor: store().setComposerInputFor, setHistoryIndex() { detached.push("history"); },
    slash: { close() {}, runCommand: (text, submitter) => slashRun(text, submitter) },
    pendingImages: [], pendingDocs: [doc],
    clearAttachmentsAfterSubmit: () => { detached.push("clear"); },
    thinking: "medium", webSearchEnabled: false, fastEnabled: false, fastSupported: false,
    dispatchFunction: () => false, ...options,
  });
  useQuickPrompts({ activeChatKey: sid, owner: sid, blocked, submit, textareaRef: { current: null } });
  return null;
}
const act = (run) => view.act(async () => { await run(); await settle(); });
const prompt = (text, autoSend = true) => act(() => queueComposerPrompt(sid, { text, autoSend }));
const rerender = async () => { await view.rerender(createElement(Composer, { tick: count += 1 })); await view.act(settle); };

beforeEach(async () => {
  sid = `q${count += 1}`;
  sent = []; detached = []; options = {}; blocked = false; slashRun = () => null;
  setSocket({ readyState: 1, send: (wire) => sent.push(JSON.parse(wire)) });
  store().setComposerInputFor(sid, "half written");
  view = await render(createElement(Composer));
});
afterEach(async () => { await view.unmount(); forgetQueuedSends([sid]); store().removeConversation(sid); });

test("prompts go out in order with their own text; the draft and its files stay", async () => {
  queueComposerPrompt(sid, { text: "first", autoSend: true });
  await prompt("second");
  assert.deepEqual(sent.filter((frame) => frame.action === "chat").map((frame) => [frame.text, frame.attachments]), [["first", undefined]]);
  assert.deepEqual(queue().map((row) => [row.text, row.docs?.length ?? 0]), [["first", 0], ["second", 0]], "the second waits for the answer to the first");
  assert.equal(draft(), "half written");
  assert.deepEqual(detached, []);
});

test("a prompt whose connection closed waits in the queue under its id, beside the draft", async () => {
  await prompt("first");
  await act(() => settleSendsOnDisconnect());
  assert.equal(draft(), "half written");
  assert.deepEqual(queue().map((row) => [row.text, row.deliveryError, row.request]),
    [["first", true, { requestId: sent[0].client_request_id, branchId: null, outcome: "unanswered" }]]);
});

test("a prompt that is not sent joins the draft instead of replacing it", async () => {
  await prompt("added", false);
  assert.equal(draft(), "half written\n\nadded");
  options = { noEnabledModels: true };
  await rerender();
  await prompt("no model");
  assert.equal(draft(), "half written\n\nadded\n\nno model");
  assert.deepEqual(sent, []);
});

test("blanks alone in the composer are replaced, whoever adds to it", async () => {
  const { addToDraft } = await import("../../../../lib/chat/add-to-draft.ts");
  store().setComposerInputFor(sid, " \n");
  await prompt("from Quick Entry", false);
  assert.equal(draft(), "from Quick Entry");
  store().setComposerInputFor(sid, " \n");
  addToDraft(sid, "from the Git menu");
  assert.equal(draft(), "from the Git menu");
  addToDraft(sid, "below");
  assert.equal(draft(), "from the Git menu\n\nbelow");
});

test("behind a function form prompts wait and then go", async () => {
  blocked = true;
  await rerender();
  await prompt("later");
  assert.deepEqual(sent, []);
  blocked = false;
  await rerender();
  assert.deepEqual(sent.map((frame) => frame.text), ["later"]);
});

test("a command in a prompt leaves the draft, also when its result fills the composer later", async () => {
  slashRun = (text, { setInput }) => {
    if (text !== "/template") return "failed";
    void Promise.resolve().then(() => setInput("rendered", true));
    return "ran";
  };
  await prompt("/template");
  assert.equal(draft(), "half written\n\nrendered");
  await prompt("/busy");
  assert.equal(draft(), "half written\n\nrendered\n\n/busy");
  assert.deepEqual(sent, []);
});
