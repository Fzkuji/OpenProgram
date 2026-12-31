/**
 * Module-boundary regressions: import the real submit, sender, queue,
 * pending-text and paste-store modules. React's callback adapter, Zustand's
 * storage adapter, session/UI ports and network are deterministic test doubles.
 * These tests do not render React or verify browser scrolling/ACK delivery.
 */
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { after, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { setImmediate as nextTurn } from "node:timers/promises";

const webRoot = new URL("../../../../", import.meta.url);
const host = globalThis.__submitReliability = { storeListeners: new Set() };
const mocks = {
  react: `export const useCallback = (callback) => callback;
    export const useEffect = () => {}; export const useLayoutEffect = () => {};
    export const useState = (value) => [typeof value === "function" ? value() : value, () => {}];`,
  zustand: `export function create(init) {
    let state;
    const get = () => state;
    const listeners = new Set();
    const set = (patch) => { const prev = state; state = { ...state, ...(typeof patch === 'function' ? patch(state) : patch) }; for (const l of listeners) l(state, prev); };
    const store = (select = value => value) => select(state);
    store.getState = get; store.setState = set; store.subscribe = l => (listeners.add(l), () => listeners.delete(l));
    state = init(set, get, store);
    return store;
  }`,
  "@/lib/session-store": `export const COMPOSER_NEW_KEY = "__new__"; export const useSessionStore = { getState: () => host.sessions,
    subscribe: (listener) => { host.storeListeners.add(listener); return () => host.storeListeners.delete(listener); } };
    export const selectViewRows = () => (state) => state.rowsById; export const selectRow = (_sid, id) => (state) => state.rowsById[id];`,
    "@/lib/net/ws/socket": "export const getSocket = () => host.socket;",
  "@/lib/execution/function-invocation": "export const parseFunctionInvocation = () => ({kind:'none'});",
  "@/lib/abilities/functions-store": "export const useFunctions = {getState: () => ({functions:[]})};",
  "@/lib/format-utils/toast": "export const showToast = (...args) => host.toasts.push(args);",
  "../attach/attachment-session-cache": "export const attachmentsBlockSend = () => null;",
  "../attach/mention/at-mention": "export const expandAtMentions = (text) => host.expandMentions(text);",
  "../modes/fn-form/session-target": "export const resolveFnFormSessionId = (current, active) => current ?? active;",
  "@/lib/chat/history/chat-scroll": `export const defaultScrollerKey = (sid, peer) => peer ? 'peer:' + sid : sid;
    export const noteTakeLatest = note => host.notes.push(note);`,
  "@/lib/prefs/appearance/theme-pref": "export const traceThemeEvent = () => {};",
  "@/lib/desktop/desktop-bridge": "export const surfaceOriginForChat = () => null;",
  "@/lib/runtime-bridge/actions/draft-channel-choice": "export const draftChannelChoiceHost = {}; export const draftChannelChoiceFor = () => null;",
  "@/lib/runtime-bridge/helpers": `export const setWelcomeVisible = value => {
    host.welcomeWrites.push(value); host.sessions.welcomeVisible = value;
  };`,
  "@/lib/chat/run/run-slot": `export const setRunning = value => {
    host.globalRunWrites.push(value);
    const sid = host.sessions.currentSessionId;
    if (sid && !host.sessions.runningTasks[sid]) {
      host.sessions.setRunningTaskFor(sid, {session_id:sid,msg_id:''});
    }
  };`,
  "@/lib/net/ws/chat-stream": `export const appendLocalUserTurn = (sid, id, text, display, timestamp, status) => {
    host.sessions.rowsById[id] = {id, role:'user', content:text, status};
    (host.sessions.messageOrder[sid] ??= []).push(id);
  };`,
  "@/lib/net/execution/execution-client": `export class ExecutionApiError extends Error {}
    export const getExecutionSnapshot = async (eid, signal, sid) => host.snapshot ? host.snapshot(eid, sid) : ({
      session_id:sid, execution_id:eid, status_version:7, status:'running', capabilities:{steer:true}
    });
    export const postExecutionCommand = async command => {
      host.commands.push(command); if (host.postCommand) return host.postCommand(command); return {command_id:command.command_id,status:'applied'};
    };
    export const withdrawExecutionCommand = async commandId => ({withdrawn:true, command:{command_id:commandId,status:'rejected',rejection_code:'withdrawn'}});`,
};
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (Object.hasOwn(mocks, specifier)) {
      return {
        url: "data:text/javascript," + encodeURIComponent(
          "const host = globalThis.__submitReliability;\n" + mocks[specifier],
        ),
        shortCircuit: true,
      };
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

globalThis.window = {};
globalThis.sessionStorage = undefined;
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.WebSocket = { OPEN: 1 };
const { executionStops, sendStops } = await import("../../../../lib/chat/run/stop-records.ts");
const { useChatSubmit, stopSession } = await import("../../../../components/chat/composer/submit/use-chat-submit.ts");
const { directSender } = await import("../../../_support/direct-send.mjs");
const sendChatMessage = await directSender();
const { noteWorkerCapabilities } = await import("../../../../lib/net/ws/worker-capabilities.ts");
const { useSendQueue, queueFor, reconcileAfterSessionLoad, recheckRunState, runStateMayHaveChanged } = await import("../../../../lib/chat/send/send-queue.ts");
const { pasteStore, placeholderToken } = await import("../../../../components/chat/composer/paste/paste-store.ts");
const pending = await import("../../../../lib/chat/send/pending-user-text.ts");

function focus(sid) {
  host.sessions.activeChatKey = sid;
  host.sessions.currentSessionId = sid?.startsWith("local_") ? null : sid;
}
function running(sid = "A", { provisional = false, replyId = "exec-A" } = {}) {
  const task = provisional
    ? { session_id: sid, msg_id: "" }
    : { session_id: sid, msg_id: "user-A", execution_id: "exec-A", status_version: 7 };
  host.sessions.runningTasks[sid] = task;
  host.sessions.rowsById[replyId] = { id: replyId, role: "assistant", status: "streaming", content: "partial" };
  host.sessions.messageOrder[sid] = [replyId];
  return task;
}
function composer(input, { runningMessageMode = "queue", ...overrides } = {}) {
  host.sessions.composerDrafts.A = input;
  const hook = useChatSubmit({
    bound: null, input, activeChatKey: "A", currentSessionId: "A", isRunning: true,
    noEnabledModels: false, promptNeedModel() {}, send: () => true,
    setComposerInputFor(owner, value) {
      host.draftWrites.push([owner, value]);
      host.sessions.composerDrafts[owner] = value;
      if (host.collectPastesOnClear && value === "") pasteStore.retainOnly(new Set());
    },
    setHistoryIndex() {}, slash: { runCommand: () => false, close() {} },
    pendingImages: [], pendingDocs: [], clearAttachmentsAfterSubmit() {},
    thinking: "medium", webSearchEnabled: false, fastEnabled: false, fastSupported: false,
    dispatchFunction: () => false,
    ...overrides,
  });
  // Enter steers, ⌘/Ctrl+Enter queues: the mode rides on each submit.
  return { ...hook, submit: () => hook.submit(runningMessageMode) };
}
function sendArgs(overrides = {}) {
  return { text: "hello", sessionId: "A", thinking: "medium", webSearchEnabled: false, ...overrides };
}

after(() => {
  for (const sid of ["A", "B", "local_new"]) {
    pending.clearPendingUserText(sid);
    pending.clearPendingFirstAck(sid);
  }
});
beforeEach(() => {
  noteWorkerCapabilities({ capabilities: ["waiting_messages", "repeat_send"] });
  for (const sid of ["A", "B", "local_new"]) {
    pending.clearPendingUserText(sid); pending.clearPendingFirstAck(sid);
  }
  pasteStore.retainOnly(new Set());
  useSendQueue.setState({ queues: {} });
  for (const id of Object.keys(executionStops)) delete executionStops[id];
  for (const id of Object.keys(sendStops)) delete sendStops[id];
  Object.assign(host, {
    snapshot: undefined, postCommand: undefined, frames: [], commands: [], notes: [], toasts: [], draftWrites: [], runWrites: [],
    globalRunWrites: [], welcomeWrites: [], collectPastesOnClear: false,
    expandMentions: async text => ({ text }),
  });
  host.sessions = {
    activeChatKey: "A", currentSessionId: "A", welcomeVisible: true,
    runningTasks: {}, rowsByView: {}, rowsById: {}, messageOrder: {}, composerDrafts: {}, pendingDecisions: [],
    pendingProjectsByChat: {}, composerSettingsBySession: {}, additionalWorkingDirsBySession: {},
    setRunningTaskFor(sid, task) {
      host.runWrites.push([sid, task]);
      if (task) this.runningTasks[sid] = task; else delete this.runningTasks[sid];
    },
    applyLocalChange(sid, change) { if (change.fields && this.rowsById[change.rowId]) Object.assign(this.rowsById[change.rowId], change.fields); },
  };
  host.socket = { readyState: 1, send: wire => host.frames.push(JSON.parse(wire)), addEventListener() {}, removeEventListener() {} };
});

/** The Worker took the message on its way. */
function taken(sid = "A") {
  pending.acknowledgePendingUserText(sid);
  pending.clearPendingUserText(sid);
  pending.clearPendingFirstAck(sid);
}

test("a message holds its full paste before the draft is cleaned up; Try again survives paste GC", async () => {
  running();
  const content = "  const result = '完整正文';\n".repeat(120);
  const entry = pasteStore.add(content);
  host.collectPastesOnClear = true;
  await composer(`explain\n${placeholderToken(entry)}`).submit();
  assert.equal(pasteStore.get(entry.id), undefined);
  assert.equal(host.frames[0].text, `explain\n${content}`);
  assert.deepEqual(host.notes, [{ reason: "send", sessionId: "A", scrollerKey: "A", turnSeed: `queue:${queueFor("A")[0].id}` }]);
  pending.rejectPendingUserText("A", { unanswered: true });
  useSendQueue.getState().retryDraft("A", queueFor("A")[0].id);
  assert.equal(host.frames[1].text, `explain\n${content}`);
});

test("Enter during a run gives the message to the running turn, the queue mode to the next one", async () => {
  running();
  const content = "x".repeat(5000);
  await composer(placeholderToken(pasteStore.add(content)), { runningMessageMode: "steer" }).submit();
  assert.deepEqual([host.frames[0].text, host.frames[0].wait, host.frames[0].now], [content, true, true]);
  assert.deepEqual(host.sessions.messageOrder.A, ["exec-A"], "no bubble before a turn has it");
  taken();
  await composer("later").submit();
  assert.deepEqual([host.frames[1].text, host.frames[1].wait, host.frames[1].now], ["later", true, undefined]);
  assert.equal(host.sessions.runningTasks.A.execution_id, "exec-A");
  assert.equal(host.commands.length, 0);
});

for (const mode of ["queue", "steer"]) {
  test(`${mode}: missing paste keeps draft and emits no follow request`, async () => {
    running();
    const token = placeholderToken(pasteStore.add("lost content"));
    pasteStore.retainOnly(new Set());
    await composer(token, { runningMessageMode: mode }).submit();
    await nextTurn();
    assert.equal(queueFor("A").length, 0);
    assert.equal(host.draftWrites.length, 0);
    assert.equal(host.notes.length, 0);
    assert.equal(host.frames.length, 0);
  });
}

test("a message with files that is not sent can be edited and goes with the edited files", async () => {
  host.socket.readyState = 3;
  const doc = { id: "doc", filename: "before.txt", ext: "txt", sizeBytes: 3,
    content: "old", dataB64: "b2xk", order: 0 };
  let cleared = false;
  await composer("caption", {pendingDocs: [doc], clearAttachmentsAfterSubmit() { cleared = true; }}).submit();
  const row = queueFor("A")[0];
  assert.ok(row, "attachment message must enter the queue");
  assert.equal(cleared, true);
  assert.equal(row.docs[0].dataB64, "b2xk");
  assert.equal(useSendQueue.getState().beginEdit("A", row.id), true);
  host.socket.readyState = 1;
  useSendQueue.getState().drain("A");
  assert.equal(host.frames.length, 0, "editing holds the head");
  assert.equal(useSendQueue.getState().updateDraft("A", row.id, {text:"edited", images:[],
    docs:[{...doc, filename:"after.txt", content:"new", dataB64:"bmV3"}]}), true);
  useSendQueue.getState().drain("A");
  assert.match(host.frames[0].text, /edited/);
  assert.match(host.frames[0].text, /after.txt/);
  assert.doesNotMatch(host.frames[0].text, /before.txt/);
  assert.equal(host.frames[0].attachments[0].data, "bmV3");
});

test("a refused message with files stays with them and goes again only when asked", async () => {
  await composer("", {pendingDocs:[{id:"d",filename:"file.txt",ext:"txt",sizeBytes:3,dataB64:"YWJj",content:"abc"}]}).submit();
  pending.rejectPendingUserText("A", { code: "waiting_full" });
  delete host.sessions.runningTasks.A;
  useSendQueue.getState().drain("A");
  await nextTurn();
  assert.equal(host.frames.length, 1, "a refusal must not create an automatic retry loop");
  assert.equal(queueFor("A")[0].docs[0].dataB64, "YWJj");
  useSendQueue.getState().retryDraft("A", queueFor("A")[0].id);
  assert.equal(host.frames.length, 2);
  assert.deepEqual(host.frames[1].attachments, host.frames[0].attachments);
});

test("a message on its way is neither edited nor removed", async () => {
  running(); await composer("keep").submit();
  const row = queueFor("A")[0];
  assert.equal(useSendQueue.getState().beginEdit("A", row.id), false);
  assert.equal(useSendQueue.getState().updateDraft("A", row.id, {text:"changed",images:[],docs:[]}), false);
  assert.equal(useSendQueue.getState().removeDraft("A", row.id), false);
  assert.equal(queueFor("A")[0].text, "keep");
});

test("peer queue submit emits follow only for its own scroller; repeated sends have distinct seeds", async () => {
  focus("B"); running();
  await composer("first", { bound: "A" }).submit();
  await composer("second", { bound: "A" }).submit();
  assert.deepEqual(host.notes.map(n => [n.sessionId, n.scrollerKey]), [["A", "peer:A"], ["A", "peer:A"]]);
  assert.notEqual(host.notes[0].turnSeed, host.notes[1].turnSeed);
  assert.equal(host.sessions.runningTasks.B, undefined);
});

test("ordinary submit still expands paste before transport", async () => {
  const content = "body\n".repeat(500);
  await composer(placeholderToken(pasteStore.add(content)), { isRunning: false }).submit();
  assert.equal(host.frames[0].text, content);
});

test("a stopped or replaced turn does not hold a message back: the Worker decides when it starts", async () => {
  running();
  stopSession("A", () => true);
  await composer("new request", { isRunning: false, runningMessageMode: "steer" }).submit();
  assert.deepEqual(host.frames.map(frame => [frame.text, frame.wait, frame.now]), [["new request", true, undefined]]);
  assert.deepEqual(host.sessions.messageOrder.A, ["exec-A"], "the stopped turn may still have its branch, so no bubble yet");
});

for (const outcome of ["false", "throw"]) {
  for (const replyId of ["exec-A", "user-A_reply"]) {
    test(`cancel ${outcome}, ${replyId}: retains running task and reply`, () => {
      const task = running("A", { replyId });
      assert.doesNotThrow(() => stopSession("A", () => {
        if (outcome === "throw") throw new Error("disconnected");
        return false;
      }));
      assert.equal(host.sessions.runningTasks.A, task);
      assert.equal(host.sessions.rowsById[replyId].status, "streaming");
      assert.equal(host.runWrites.length, 0);
      assert.equal(Object.keys(executionStops).length, 0);
      assert.equal(host.toasts.length, 1);
    });
  }
}

test("successful cancel retains the existing optimistic rollback record", () => {
  const task = running();
  const sent = [];
  stopSession("A", payload => { sent.push(payload); return true; });
  assert.equal(sent[0].action, "execution.cancel");
  assert.equal(sent[0].execution_id, task.execution_id);
  assert.equal(host.sessions.runningTasks.A, undefined);
  assert.equal(executionStops[sent[0].command_id].previousMessageStatus, "streaming");
});

test("pre-ACK stop still records the deferred stop without sending an unidentified cancel", () => {
  running("A", { provisional: true });
  stopSession("A", () => assert.fail("no identified execution to cancel yet"));
  assert.equal(sendStops.A.messageId, "exec-A");
  assert.equal(host.sessions.runningTasks.A, undefined);
});

test("pre-ACK stop names the send at once when its request id is known", () => {
  running("A", { provisional: true });
  pending.setPendingUserText("A", "hello", Date.now(), { requestId: "req-A" });
  const sent = [];
  stopSession("A", payload => { sent.push(payload); return true; });
  assert.equal(sent.length, 1);
  assert.equal(sent[0].action, "execution.cancel");
  assert.equal(sent[0].session_id, "A");
  assert.equal(sent[0].client_request_id, "req-A");
  assert.equal("execution_id" in sent[0], false);
  // The ack sends no second cancel: it finds the stop already in force.
  assert.equal(sendStops.A.commandId, sent[0].command_id);
});

test("a Stop on a function run or retry before its answer names the run by its request id", () => {
  // A REST function run (or a Retry) is admitted with the id the page made;
  // the stop names it before the response names the execution (Codex
  // returns the turn id at once; the request id covers the gap).
  host.sessions.runningTasks.A = { session_id: "A", msg_id: "__optimistic_fn__:f:1", func_name: "f", client_request_id: "fn-req-A" };
  const sent = [];
  stopSession("A", payload => { sent.push(payload); return true; });
  assert.equal(sent.length, 1);
  assert.equal(sent[0].client_request_id, "fn-req-A");
  assert.equal("execution_id" in sent[0], false);
  assert.equal(sendStops.A.commandId, sent[0].command_id);
});

test("a Stop on a turn known by id but not by version cancels at once", async () => {
  // A reconnect's run state handed over the ids alone. A stop names its
  // execution, so it needs no version and goes out without asking.
  host.sessions.runningTasks.A = { session_id: "A", msg_id: "user-A", execution_id: "exec-A" };
  host.sessions.rowsById["exec-A"] = { id: "exec-A", role: "assistant", status: "streaming", content: "partial" };
  host.sessions.messageOrder.A = ["exec-A"];
  const frames = [];
  stopSession("A", (frame) => { frames.push(frame); return true; });
  assert.equal(frames.length, 1);
  assert.deepEqual([frames[0].action, frames[0].execution_id], ["execution.cancel", "exec-A"]);
  assert.equal(host.frames.some(frame => frame.action === "get_run_state"), false);
  assert.equal(host.sessions.runningTasks.A, undefined);
  assert.equal(executionStops[frames[0].command_id].sessionId, "A");
});

for (const focused of ["B", "local_new"]) {
  test(`a message of A that goes while ${focused} is focused leaves that view unchanged`, async () => {
    host.socket.readyState = 3;
    await composer("A follow-up", { isRunning: false }).submit();
    host.socket.readyState = 1;
    host.welcomeWrites.length = 0;
    focus(focused);
    useSendQueue.getState().drain("A");
    assert.equal(host.frames[0].session_id, "A");
    assert.equal(host.sessions.runningTasks.A.session_id, "A");
    assert.equal(host.sessions.runningTasks[focused], undefined);
    assert.equal(host.globalRunWrites.length, 0);
    assert.equal(host.welcomeWrites.length, 0);
    assert.equal(host.sessions.welcomeVisible, true);
  });
}

test("a delayed mention expansion sends to its captured session without altering the newly focused view", async () => {
  let complete;
  host.expandMentions = () => new Promise(resolve => { complete = resolve; });
  const sending = composer("@file explain", { isRunning: false }).submit();
  focus("B");
  complete({ text: "expanded A file" });
  await sending;
  assert.equal(host.frames[0].session_id, "A");
  assert.equal(host.globalRunWrites.length, 0);
  assert.equal(host.welcomeWrites.length, 0);
  assert.equal(host.sessions.runningTasks.B, undefined);
});

test("focused ordinary send still hides welcome and sets running", () => {
  assert.equal(sendChatMessage(sendArgs()), true);
  assert.deepEqual(host.welcomeWrites, [false]);
  assert.deepEqual(host.globalRunWrites, [true]);
});

test("focused provisional send still hides welcome and reserves its own task", () => {
  focus("local_new");
  assert.equal(sendChatMessage(sendArgs({ sessionId: "local_new" })), true);
  assert.deepEqual(host.welcomeWrites, [false]);
  assert.deepEqual(host.globalRunWrites, [true]);
  assert.equal(host.sessions.runningTasks.local_new.session_id, "local_new");
});

test("explicit peer send never writes focused-shell state, even for the same session", () => {
  sendChatMessage(sendArgs({ background: true }));
  assert.equal(host.globalRunWrites.length, 0);
  assert.equal(host.welcomeWrites.length, 0);
});

test("a current conversation that lags the shown chat cannot route setRunning to another session", () => {
  host.sessions.currentSessionId = "B";
  sendChatMessage(sendArgs());
  assert.equal(host.sessions.runningTasks.B, undefined);
  assert.equal(host.globalRunWrites.length, 0);
});

test("a send of a chat that is no longer shown leaves the shell alone", () => {
  host.sessions.activeChatKey = "B";
  host.sessions.currentSessionId = "B";
  sendChatMessage(sendArgs());
  assert.equal(host.globalRunWrites.length, 0);
  assert.equal(host.welcomeWrites.length, 0);
});

test("an image keeps its preview and bytes in the queue after the composer is cleared", async () => {
  running();
  const image = {id:"image",sizeBytes:12,previewUrl:"blob:composer",attachment:{type:"image",media_type:"image/png",data:"b3JpZ2luYWw=",filename:"shot.png"}};
  await composer("image", {pendingImages:[image],clearAttachmentsAfterSubmit(){image.previewUrl=null;}}).submit();
  const row=queueFor("A")[0];
  assert.equal(row.images[0].previewUrl,"data:image/png;base64,b3JpZ2luYWw=");
  assert.equal(host.frames[0].attachments[0].data,"b3JpZ2luYWw=");
});

test("new Agent conversations send the submitting draft configuration, including background panes", () => {
  host.sessions.composerSettingsBySession.local_new = {
    agentInvocation: {agentId: "research", trial: true, config: {system_prompt: "unsaved instruction", memory: {mode: "read_only"}}},
  };
  host.sessions.composerSettingsBySession.B = {agentInvocation: {agentId: "other"}};
  focus("B");
  sendChatMessage(sendArgs({sessionId: "local_new", background: true}));
  assert.equal(host.frames[0].agent_id, "research");
  assert.equal(host.frames[0].agent_trial, true);
  assert.equal(host.frames[0].agent_config.system_prompt, "unsaved instruction");
  assert.equal(host.sessions.composerSettingsBySession.local_new.agentInvocation.agentId, "research", "socket write is not an ACK");
});

test("saved Agent invocations retain only explicit per-conversation model overrides", () => {
  host.sessions.composerSettingsBySession.local_new = {
    agentInvocation: {agentId: "writer", model: {provider: "example", id: "fast"}, thinkingEffort: "low"},
  };
  sendChatMessage(sendArgs({sessionId: "local_new"}));
  assert.equal(host.frames[0].agent_id, "writer");
  assert.deepEqual(host.frames[0].agent_overrides, {model: {provider: "example", id: "fast"}, thinking_effort: "low"});
  assert.equal(host.frames[0].agent_config, undefined);
  assert.equal(host.frames[0].agent_trial, undefined);
});

test("an active run reported without ids is asked again, so a finished turn cannot stay busy", async () => {
  reconcileAfterSessionLoad("A", true, null);
  assert.deepEqual(host.sessions.runningTasks.A, { session_id: "A", msg_id: "" });
  // The session store asks for this on every write of a slot without ids;
  // the writes of one turn of the event loop make one ask, at once.
  recheckRunState("A");
  recheckRunState("A");
  await nextTurn(); await nextTurn();
  assert.deepEqual(host.frames, [{ action: "get_run_state", session_id: "A" }]);
  // An answer that is itself a slot without ids is not asked about again.
  recheckRunState("A");
  await nextTurn(); await nextTurn();
  assert.equal(host.frames.length, 1, "no loop of asks");
  // A running_task_clear the slot could not match asks once more.
  runStateMayHaveChanged("A");
  await nextTurn(); await nextTurn();
  assert.equal(host.frames.length, 2);
  // The reply names the session idle: the slot clears.
  reconcileAfterSessionLoad("A", false, null);
  assert.equal(host.sessions.runningTasks.A, undefined);
  // A reply that names the turn needs no second ask.
  host.frames.length = 0;
  reconcileAfterSessionLoad("B", true, { msg_id: "user-B", execution_id: "exec-B" });
  recheckRunState("B");
  await nextTurn(); await nextTurn();
  assert.deepEqual(host.frames, []);
});

function slashProbe(outcome = "ran") {
  const calls = [];
  return { calls, slash: { close() {}, runCommand(text, submitter) {
    calls.push({ text, busy: submitter.busy });
    return typeof outcome === "function" ? outcome(text, submitter) : outcome;
  } } };
}

test("a slash command with arguments typed during a run runs as a command, not as queued text", async () => {
  running();
  const probe = slashProbe();
  await composer("/compact 5000", { slash: probe.slash, runningMessageMode: "steer" }).submit();
  assert.deepEqual(probe.calls, [{ text: "/compact 5000", busy: true }]);
  assert.equal(queueFor("A").length, 0);
  assert.equal(host.commands.length, 0);
  assert.deepEqual(host.draftWrites, [["A", ""]]);
});

test("a slash command while a request waits is a command, not the reply", async () => {
  host.sessions.pendingDecisions = [{ id: "d1", sessionId: "A", executionId: "exec-A", expectedVersion: 3 }];
  const probe = slashProbe();
  await composer("/branch release", { slash: probe.slash, isRunning: false }).submit();
  assert.deepEqual(probe.calls, [{ text: "/branch release", busy: true }]);
  assert.equal(host.commands.length, 0, "no wait answer was posted");
});

test("while a protected form is open nothing typed in the box is sent", async () => {
  host.sessions.pendingDecisions = [{ id: "d1", kind: "secure_input", sessionId: "A", executionId: "exec-A", expectedVersion: 3 }];
  running();
  for (const runningMessageMode of ["steer", "queue"]) {
    await composer("hunter2", { runningMessageMode }).submit();
  }
  await composer("hunter2", { isRunning: false }).submit();
  assert.equal(queueFor("A").length, 0);
  assert.deepEqual([host.commands, host.frames, host.draftWrites], [[], [], []], "the text stays in the box");
  // An older question of the same conversation would otherwise take the text as its answer.
  host.sessions.pendingDecisions = [{ id: "q0", kind: "ask", sessionId: "A", executionId: "exec-A", expectedVersion: 3 },
    ...host.sessions.pendingDecisions];
  await composer("hunter2", { isRunning: false }).submit();
  assert.deepEqual([host.commands, host.frames, host.draftWrites], [[], [], []]);
  const probe = slashProbe();
  await composer("/stop", { slash: probe.slash }).submit();
  assert.equal(probe.calls.length, 1, "commands still run");
});

test("a command that could not run keeps the draft", async () => {
  const probe = slashProbe("failed");
  await composer("/compact", { slash: probe.slash, isRunning: false }).submit();
  assert.equal(probe.calls.length, 1);
  assert.deepEqual(host.draftWrites, []);
  assert.equal(host.frames.length, 0);
});

test("a chat-type command takes the normal send path, also during a run", async () => {
  host.sessions.composerSettingsBySession.A = { permission_mode: "plan" };
  const sendTask = (text, submitter) => (submitter.sendChat("/task go") ? "ran" : "failed");
  await composer("/task go", { slash: slashProbe(sendTask).slash, isRunning: false }).submit();
  assert.equal(host.frames[0].action, "chat");
  assert.equal(host.frames[0].text, "/task go");
  assert.equal(host.frames[0].permission_mode, "plan", "the chat's own settings ride along");
  assert.ok(host.sessions.messageOrder.A?.length, "it gets the optimistic bubble");

  taken();
  host.frames.length = 0;
  running();
  await composer("/task go", { slash: slashProbe(sendTask).slash }).submit();
  assert.deepEqual(host.frames.map(frame => [frame.text, frame.wait]), [["/task go", true]]);
  assert.deepEqual(host.sessions.messageOrder.A, ["exec-A"]);
});

const runLocal = (text, submitter) => (submitter.sendCommand(text) ? "ran" : "failed");

test("a backend command from a draft is the draft's first message, with its id and settings", async () => {
  focus("local_new");
  host.sessions.composerSettingsBySession.local_new = { permission_mode: "plan", agentInvocation: { agentId: "writer" } };
  host.sessions.pendingProjectsByChat.local_new = "proj-1";
  host.sessions.additionalWorkingDirsBySession.local_new = ["/w/extra"];
  host.sessions.composerDrafts.local_new = "/goal ship it";
  const raw = [];
  await composer("/goal ship it", {
    activeChatKey: "local_new", currentSessionId: null, isRunning: false,
    send: frame => (raw.push(frame), true), slash: slashProbe(runLocal).slash,
  }).submit();
  assert.deepEqual(raw, [], "never a bare frame the server would give a conversation of its own");
  const frame = host.frames[0];
  assert.equal(frame.action, "chat");
  assert.equal(frame.session_id, "local_new");
  assert.equal(frame.text, "/goal ship it");
  assert.equal(frame.permission_mode, "plan");
  assert.equal(frame.agent_id, "writer");
  assert.equal(frame.project_id, "proj-1");
  assert.deepEqual(frame.additional_working_dirs, ["/w/extra"]);
  assert.ok(frame.client_request_id, "the ack and the reply name this send");
  // No bubble yet: the ack draws one for a command that goes on as a turn
  // (/goal <text>); one that only answers (/goal status) leaves its reply.
  assert.deepEqual(host.sessions.messageOrder.local_new ?? [], []);
  assert.equal(pending.getPendingUserText("local_new"), "/goal ship it", "the ack pairs with this send");
  assert.equal(pending.hasPendingFirstAck("local_new"), true);
  assert.deepEqual(host.draftWrites.at(-1), ["local_new", ""]);
});

test("a backend command in a split pane goes to that pane's conversation", async () => {
  await composer("/goal status", {
    bound: "B", activeChatKey: "B", currentSessionId: "B", isRunning: false, slash: slashProbe(runLocal).slash,
  }).submit();
  assert.equal(host.frames[0].session_id, "B");
  assert.equal(host.frames[0].text, "/goal status");
  assert.deepEqual(host.welcomeWrites, [], "the focused chat's shell is not touched");
});

test("a backend command during a run goes at once, beside the turn", async () => {
  running();
  await composer("/goal status", { slash: slashProbe(runLocal).slash }).submit();
  assert.deepEqual(host.frames.map(frame => frame.text), ["/goal status"]);
  assert.equal(host.sessions.runningTasks.A.execution_id, "exec-A");
  assert.deepEqual(host.sessions.messageOrder.A, ["exec-A"], "no bubble");
});

test("a parked row does not hold back the messages queued behind it", () => {
  const queue = useSendQueue.getState();
  const row = (text) => ({ text, thinking: "medium", webSearchEnabled: false, background: false });
  queue.enqueue("A", { ...row("not sent"), deliveryError: true });
  queue.enqueue("A", row("next"));
  queue.drain("A");
  assert.deepEqual(host.frames.map(frame => frame.text), ["next"]);
  assert.deepEqual(queueFor("A").map(item => [item.text, Boolean(item.sending)]), [["not sent", false], ["next", true]]);
});

test("a message resolves its @ mentions and keeps its pasted span collapsed", async () => {
  running();
  const pasted = "row\n".repeat(300);
  host.expandMentions = async text => ({ text: text.replace("@notes.md", "[attachment: notes.md (md, 1 KB) @ /work/notes.md]") });
  await composer(`see @notes.md and ${placeholderToken(pasteStore.add(pasted))}`).submit();
  const row = queueFor("A")[0];
  assert.equal(row.text, `see [attachment: notes.md (md, 1 KB) @ /work/notes.md] and ${pasted}`);
  assert.equal(row.textElements.length, 1);
  assert.equal(host.frames[0].text, row.text);
  assert.deepEqual(host.frames[0].text_elements, row.textElements);
});

test("a reply that was not delivered comes back only into an empty box, as typed", async () => {
  host.sessions.pendingDecisions = [{ id: "d2", sessionId: "A", executionId: "exec-A" }];
  const token = placeholderToken(pasteStore.add("long\n".repeat(300)));
  const typedMeanwhile = { setComposerInputFor(owner, value) {
    host.draftWrites.push([owner, value]);
    host.sessions.composerDrafts[owner] = value === "" ? "typed meanwhile" : value;
  } };
  await composer("do this instead", { isRunning: false, ...typedMeanwhile }).submit();
  assert.equal(host.sessions.composerDrafts.A, "typed meanwhile");
  host.draftWrites.length = 0;
  await composer(`use ${token}`, { isRunning: false }).submit();
  assert.deepEqual(host.draftWrites, [["A", ""], ["A", `use ${token}`]]);
});

test("each chat frame carries its own client_request_id, kept with the pending turn", () => {
  sendChatMessage(sendArgs({ text: "first" }));
  const first = host.frames[0].client_request_id;
  assert.match(first, /^[0-9a-f-]{36}$/);
  assert.equal(pending.getPendingUserRequestId("A"), first);
  sendChatMessage(sendArgs({ sessionId: "B", text: "second" }));
  assert.notEqual(host.frames[1].client_request_id, first);
  pending.rejectPendingUserText("A");
  assert.equal(pending.getPendingUserRequestId("A"), undefined);
});

test("Stop while a message is still preparing keeps it for the person", async () => {
  running();
  let complete;
  host.expandMentions = () => new Promise(resolve => { complete = resolve; });
  const sending = composer("@file explain", { runningMessageMode: "steer" }).submit();
  stopSession("A", () => true);
  complete({ text: "expanded" });
  await sending;
  assert.deepEqual(host.frames, []);
  assert.deepEqual(queueFor("A").map(row => [row.text, row.deliveryError, row.deliveryReason]), [["expanded", true, "stopped"]]);
});
