/**
 * Send queue: messages on their way to the Worker.
 *
 * Drives the real send-chat-message, send-queue and frame modules over a fake
 * socket: what a row is sent as, when it leaves, and which rows stay. The
 * composer and a closing connection are in send-connection.test.mjs, the
 * messages the Worker keeps in queued-messages.test.mjs.
 *
 * OPENPROGRAM_TEST_CANCEL_FRAME: tests/component/webui/execution/
 * test_execution_cancellation.py runs this file to capture the exact cancel
 * frame Stop sends, then feeds it to the server.
 */
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { after, beforeEach, describe, test } from "node:test";

import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });
globalThis.WebSocket = { OPEN: 1 };

const sent = [];
const { setSocket } = await import("../../../lib/net/ws/socket.ts");
const { executionStops, sendStops } = await import("../../../lib/chat/run/stop-records.ts");
const openSocket = () => setSocket({ readyState: 1, send: (payload) => sent.push(JSON.parse(payload)) });

// Importing send-chat-message registers the real chat sender with the
// queue, the same wiring the app relies on.
await import("../../../components/chat/composer/submit/send-chat-message.ts");
const {
  useSendQueue, enqueueMessage, reconcileAfterSessionLoad, forgetQueuedSends, settleDelivered,
} = await import("../../../lib/chat/send/send-queue.ts");
const { parseQueues, storableQueues } = await import("../../../lib/chat/send/queue-storage.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { stopSession } = await import("../../../components/chat/composer/submit/use-chat-submit.ts");
const { handleRunningTaskClear, restoreForegroundExecutionTask } = await import("../../../lib/net/ws/frames/runs.ts");
const { chatFrames, wsHandleChatAck } = await import("../../../lib/net/ws/frames/chat.ts");
const { forgetWorkerCapabilities, noteWorkerCapabilities } = await import("../../../lib/net/ws/worker-capabilities.ts");

const A = "sess_a";
const B = "sess_b";
const C = "sess_c";
const draft = (text) => ({ text, thinking: "medium", webSearchEnabled: false, background: false });
const store = useSessionStore.getState();
const queue = (sid) => useSendQueue.getState().queues[sid] ?? [];
const chats = (sid) => sent.filter((frame) => frame.action === "chat" && (!sid || frame.session_id === sid));
const texts = (sid) => chats(sid).map((frame) => frame.text);
const select = (sid, active_branch_id) => store.setComposerSettings({ active_branch_id }, sid);
const settle = async () => {
  for (let i = 0; i < 3; i++) await new Promise((resolve) => setTimeout(resolve, 0));
};
const announce = (...capabilities) => { forgetWorkerCapabilities(); noteWorkerCapabilities({ capabilities }); };
/** The Worker keeps the message of `frame`. */
const kept = (frame) => chatFrames.chat_waiting({ type: "chat_waiting", data: {
  session_id: frame.session_id, client_request_id: frame.client_request_id,
  message: { id: `w_${frame.client_request_id}`, client_request_id: frame.client_request_id, text: frame.text, state: "waiting" },
} });
const refuse = (frame, code, extra) => chatFrames.chat_response({ type: "chat_response", data: { type: "error",
  session_id: frame.session_id, code, content: "refused",
  client_request_id: frame.client_request_id, msg_id: "refused-" + frame.client_request_id, ...extra } });

const testSessions = new Set([A, B, C]);
const clean = () => {
  forgetQueuedSends([...testSessions]);
  for (const sid of testSessions) {
    store.setRunningTaskFor(sid, null);
    delete sendStops[sid];
  }
  for (const id of Object.keys(executionStops)) delete executionStops[id];
  sent.length = 0;
};
beforeEach(() => { clean(); openSocket(); announce("waiting_messages", "repeat_send"); });
after(() => { clean(); setSocket(null); });

describe("sending", () => {
  test("a message goes at once, also during a run: one at a time, in order, each under its own stored id", async () => {
    select(A, "main");
    store.setRunningTaskFor(A, { session_id: A, msg_id: "m", execution_id: "e", branch_id: "main" });
    enqueueMessage(A, { ...draft("first"), docs: [{ id: "d", filename: "a.txt", ext: "txt", mediaType: "text/plain", sizeBytes: 3, dataB64: "QUFB" }] });
    enqueueMessage(A, draft("second"));
    const [frame] = chats(A);
    assert.equal(chats(A).length, 1, "the second waits for the answer to the first");
    const [first, second] = queue(A).map((row) => row.request);
    assert.equal(first.outcome, "unanswered");
    assert.deepEqual([frame.wait, frame.now, frame.client_request_id, frame.expected_branch_id], [true, undefined, first.requestId, "main"]);
    assert.equal(frame.attachments[0].data, "QUFB");
    for (const field of ["tools", "tools_profile"]) assert.equal(Object.hasOwn(frame, field), false, "the Agent decides the tools");
    kept(frame);
    await settle();
    assert.deepEqual(texts(A).slice(1), ["second"]);
    assert.equal(chats(A)[1].client_request_id, second.requestId);
    kept(chats(A)[1]);
    await settle();
    assert.deepEqual(queue(A), []);
    assert.equal(useSessionStore.getState().runningTasks[A].execution_id, "e", "the turn that runs is untouched");
  });

  test("conversations do not wait for each other", () => {
    enqueueMessage(A, draft("for-a"));
    enqueueMessage(B, draft("for-b"));
    assert.deepEqual([texts(A), texts(B)], [["for-a"], ["for-b"]]);
  });

  test("a message for another branch than the shown one goes there, without a bubble", async () => {
    select(C, "shown");
    enqueueMessage(C, { ...draft("elsewhere"), branchId: "other" });
    await settle();
    assert.equal(chats(C)[0].expected_branch_id, "other");
    assert.equal(chats(C)[0].permission_mode, "inherit");
    assert.deepEqual(useSessionStore.getState().messageOrder[C] ?? [], []);
    assert.equal(useSessionStore.getState().runningTasks[C], undefined);
  });

  test("nothing goes while there is no connection or the Worker is not known", () => {
    setSocket({ readyState: 0, send: () => assert.fail("closed socket wrote") });
    enqueueMessage(A, draft("later"));
    assert.deepEqual([queue(A)[0].sending, queue(A)[0].request.outcome], [false, "unsent"]);
    openSocket();
    forgetWorkerCapabilities();
    useSendQueue.getState().drain(A);
    assert.deepEqual(chats(A), []);
    announce("waiting_messages");
    assert.deepEqual(texts(A), ["later"]);
  });

  test("a refused message stays with its reason, the next one goes, and Try again is a new request", async () => {
    enqueueMessage(A, draft("refused"));
    enqueueMessage(A, draft("next"));
    refuse(chats(A)[0], "waiting_full");
    await settle();
    assert.deepEqual(texts(A), ["refused", "next"]);
    const [row] = queue(A);
    assert.deepEqual([row.text, row.deliveryError, row.deliveryReason, row.sending], ["refused", true, "waiting_full", false]);
    kept(chats(A)[1]);
    useSendQueue.getState().retryDraft(A, row.id);
    assert.equal(texts(A).at(-1), "refused");
    assert.notEqual(chats(A).at(-1).client_request_id, chats(A)[0].client_request_id);
  });

  test("a message the transcript has leaves the queue; one being edited is another message", () => {
    setSocket(null);
    const ids = ["one", "two"].map((text) => enqueueMessage(A, draft(text)));
    useSendQueue.getState().beginEdit(A, ids[1]);
    for (const row of queue(A)) settleDelivered(A, row.request.requestId);
    assert.deepEqual(queue(A).map((row) => row.text), ["two"]);
  });

  test("a message whose attachments cannot be read is not put in the queue", () => {
    assert.equal(enqueueMessage(A, draft("caption with image"), 1), null);
    assert.deepEqual(queue(A), []);
  });
});

describe("a Worker that keeps no messages", () => {
  test("run_active keeps the row, which goes under its id when that run ends", async () => {
    announce("repeat_send");
    enqueueMessage(A, draft("raced"));
    enqueueMessage(A, draft("after it"));
    const [frame] = chats(A);
    refuse(frame, "run_active", { retry_query: "raced", display: "chat" });
    await settle();
    assert.equal(chats(A).length, 1);
    assert.deepEqual(queue(A).map((row) => [row.text, Boolean(row.busy), Boolean(row.deliveryError)]), [["raced", true, false], ["after it", false, false]]);
    reconcileAfterSessionLoad(A, true, { msg_id: "other", execution_id: "other-exec" });
    useSendQueue.getState().drain(A);
    assert.equal(chats(A).length, 1);
    handleRunningTaskClear(A, { msg_id: "other", execution_id: "other-exec" });
    await settle();
    assert.deepEqual(texts(A), ["raced", "raced"]);
    assert.equal(chats(A)[1].client_request_id, frame.client_request_id);
    wsHandleChatAck({ session_id: A, client_request_id: frame.client_request_id, msg_id: "m1", execution_id: "e1" });
    await settle();
    assert.equal(chats(A).length, 2, "the next one waits for this turn to end");
    assert.deepEqual(queue(A).map((row) => row.text), ["after it"]);
  });
});

describe("rows an earlier version stored", () => {
  const stored = (extra) => ({ id: "old-" + (extra.text ?? "row"), queuedAt: 1, ...draft("old"), branchId: "main", ...extra });
  const hand = (...rows) => {
    select(A, "main");
    useSendQueue.setState({ queues: parseQueues({ [A]: rows.map(stored) }) });
    useSendQueue.getState().drain(A);
  };
  const steered = (text) => ({ text, steerCommand: { command_id: "steer-" + text, execution_id: "e" } });
  /** Answers of `/withdraw`, by command. */
  const withdrawals = (t, answers) => {
    const original = globalThis.fetch;
    const asked = [];
    t.after(() => { globalThis.fetch = original; });
    globalThis.fetch = async (url) => {
      const id = /command\/([^/]+)\/withdraw/.exec(String(url))?.[1];
      if (!id) return new Response(null, { status: 204 });
      asked.push(id);
      const answer = answers[id];
      return answer ? Response.json({ withdrawn: false, ...answer, command: { command_id: id, status: "rejected", ...answer.command } })
        : Response.json({ error: "not_found" }, { status: 404 });
    };
    return asked;
  };

  test("a row without a request id gets one that is stored before it goes; a row that needs the person does not go", () => {
    hand({ text: "plain" }, { text: "refused", deliveryError: true }, { text: "no branch", branchId: undefined });
    const [row] = queue(A);
    assert.ok(row.request.requestId);
    assert.equal(storableQueues({ [A]: [row] })[A][0].request.requestId, row.request.requestId);
    assert.deepEqual(chats(A).map((frame) => [frame.text, frame.client_request_id]), [["plain", row.request.requestId]]);
    kept(chats(A)[0]);
    assert.deepEqual(queue(A).map((r) => r.text), ["refused", "no branch"]);
    assert.equal(chats(A).length, 1);
  });

  test("a message an earlier version gave to a running turn: delivered goes, withdrawn is sent, unknown waits", async (t) => {
    const asked = withdrawals(t, {
      "steer-delivered": { command: { status: "applied" } },
      "steer-returned": { withdrawn: true },
    });
    announce("repeat_send");
    hand(steered("delivered"), steered("returned"), steered("unknown"));
    await settle();
    assert.deepEqual([asked, chats(A)], [[], []], "nothing is handed over to a Worker that keeps no messages");
    announce("waiting_messages", "repeat_send");
    await settle();
    await settle();
    assert.deepEqual(asked.sort(), ["steer-delivered", "steer-returned", "steer-unknown"]);
    assert.deepEqual(texts(A), ["returned"]);
    kept(chats(A)[0]);
    assert.deepEqual(queue(A).map((row) => [row.text, row.deliveryError]), [["unknown", true]]);
  });
});

test("after a branch switch the load hands over the selected branch's turn", () => {
  store.setRunningTaskFor(A, { session_id: A, msg_id: "on_a", execution_id: "exec_a", status_version: 3 });
  reconcileAfterSessionLoad(A, true, { msg_id: "on_b", execution_id: "exec_b", status_version: 5 });
  const task = useSessionStore.getState().runningTasks[A];
  assert.equal(task?.execution_id, "exec_b");
  assert.equal(task?.status_version, 5);
  store.setRunningTaskFor(A, null);
});

test("Stop sends one exact cancel, frees the composer, and leaves the queue alone", () => {
  setSocket(null);
  enqueueMessage(A, draft("waits"));
  store.setRunningTaskFor(A, { session_id: A, msg_id: "m", execution_id: "m_reply", status_version: 7 });
  const frames = [];
  stopSession(A, (payload) => { frames.push(payload); return true; });
  assert.deepEqual(frames.map((f) => [f.action, f.execution_id, f.expected_version, typeof f.command_id]),
    [["execution.cancel", "m_reply", 7, "string"]]);
  assert.equal(useSessionStore.getState().runningTasks[A], undefined);
  assert.deepEqual(queue(A).map((row) => [row.text, Boolean(row.deliveryError)]), [["waits", false]]);
});

describe("durable continuation", () => {
  test("a resumed execution projects foreground controls without a chat_ack, and Stop cancels it exactly", () => {
    store.setRunningTaskFor(A, null);
    useSendQueue.setState({ queues: {} });
    const resumedTask = {
      session_id: A, msg_id: "resumed-user", execution_id: "resumed-execution",
      status_version: 11, status: "running", func_name: "agent",
    };
    restoreForegroundExecutionTask(resumedTask);
    assert.equal(useSessionStore.getState().runningTasks[A]?.execution_id, "resumed-execution");
    restoreForegroundExecutionTask(null, { ...resumedTask, status: "paused" });
    assert.equal(useSessionStore.getState().runningTasks[A], undefined, "a paused continuation releases its controls");

    resumedTask.status_version = 12;
    restoreForegroundExecutionTask(resumedTask);
    const resumedCancel = [];
    stopSession(A, (frame) => { resumedCancel.push(frame); return true; });
    assert.equal(resumedCancel[0].execution_id, "resumed-execution");
    assert.equal(resumedCancel[0].expected_version, 12);
    restoreForegroundExecutionTask(resumedTask);
    assert.equal(useSessionStore.getState().runningTasks[A], undefined, "a pending cancel cannot be revived by a late projection");

    store.setRunningTaskFor(A, { session_id: A, msg_id: "new-user", execution_id: "new-owner" });
    restoreForegroundExecutionTask(resumedTask);
    restoreForegroundExecutionTask(null, { ...resumedTask, status: "paused" });
    assert.equal(useSessionStore.getState().runningTasks[A].execution_id, "new-owner", "another foreground owner is kept");
    store.setRunningTaskFor(A, null);
  });
});

// Cross-language acceptance: the Python test submits this exact frontend envelope.
test("writes the Stop cancel frame for the Python cancellation test", { skip: !process.env.OPENPROGRAM_TEST_CANCEL_FRAME }, () => {
  const target = JSON.parse(process.env.OPENPROGRAM_TEST_CANCEL_TARGET);
  testSessions.add(target.session_id);
  store.setRunningTaskFor(target.session_id, target);
  stopSession(target.session_id, (frame) => {
    writeFileSync(process.env.OPENPROGRAM_TEST_CANCEL_FRAME, JSON.stringify(frame));
    return true;
  });
});

test("Stop cannot cancel an old execution during checkout", () => {
  const sid = "branch-checkout-stop";
  testSessions.add(sid);
  store.setComposerSettings({ active_branch_id: "A" }, sid);
  const previous = { session_id: sid, msg_id: "old", execution_id: "old-A", branch_id: "A", status_version: 3 };
  store.setRunningTaskFor(sid, previous);
  store.setComposerSettings({ active_branch_id: "B", branchSettingsPending: true }, sid);
  const commands = [];
  stopSession(sid, frame => { commands.push(frame); return true; });
  assert.deepEqual(commands, []);
  assert.deepEqual(useSessionStore.getState().runningTasks[sid], previous);
});

test("Stop is allowed when the first execution arrives before the selected branch", () => {
  const sid = "local_new-first-stop";
  testSessions.add(sid);
  store.setRunningTaskFor(sid, {
    session_id: sid, msg_id: "first", execution_id: "first-execution", branch_id: "first-branch", status_version: 3,
  }, "never");
  const commands = [];
  stopSession(sid, frame => { commands.push(frame); return true; });
  assert.deepEqual(commands.map(f => [f.execution_id, f.expected_version]), [["first-execution", 3]]);
});
