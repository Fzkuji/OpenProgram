/**
 * Mount the real useChatSubmit hook with React createRoot and the real sender,
 * queue, pending-text and paste-store modules. Session/UI ports,
 * Zustand storage and transport are controlled fixtures. These tests do not
 * verify native browser scrolling or backend ACK delivery.
 */
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks, createRequire } from "node:module";
const require = createRequire(new URL("../../../../package.json", import.meta.url));
const { act, createElement } = require("react");
const { createRoot } = require("react-dom/client");
const { parseHTML } = require("linkedom");
import { after, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";
const originalGlobals = new Map(["window", "document", "IS_REACT_ACT_ENVIRONMENT", "sessionStorage", "localStorage", "WebSocket", "__submitReliability"].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
after(() => {
    moduleHooks.deregister();
    for (const [key, descriptor] of originalGlobals) {
        if (descriptor)
            Object.defineProperty(globalThis, key, descriptor);
        else
            delete globalThis[key];
    }
});
const webRoot = new URL("../../../../", import.meta.url);
const host = globalThis.__submitReliability = { runtime: {} };
const mocks = {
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
    "@/lib/session-store": "export const COMPOSER_NEW_KEY = '__new__'; export const useSessionStore = { getState: () => host.sessions, subscribe: () => () => {} }; export const selectViewRows = () => (state) => state.rowsById; export const selectRow = (_sid, id) => (state) => state.rowsById[id];",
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
    const sid = host.runtime.currentSessionId;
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
const moduleHooks = registerHooks({
    resolve(specifier, context, nextResolve) {
        if (Object.hasOwn(mocks, specifier)) {
            return {
                url: "data:text/javascript," + encodeURIComponent("const host = globalThis.__submitReliability;\n" + mocks[specifier]),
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
                if (existsSync(fileURLToPath(url)))
                    return { url, shortCircuit: true };
            }
        }
        return nextResolve(specifier, context);
    },
});
globalThis.window = {};
globalThis.sessionStorage = undefined;
globalThis.localStorage = { getItem: () => null, setItem() { } };
globalThis.WebSocket = { OPEN: 1 };
const { executionStops, sendStops } = await import("../../../../lib/chat/run/stop-records.ts");
const { useChatSubmit } = await import("../../../../components/chat/composer/submit/use-chat-submit.ts");
const { useSendQueue, queueFor } = await import("../../../../lib/chat/send/send-queue.ts");
const { pasteStore } = await import("../../../../components/chat/composer/paste/paste-store.ts");
const pending = await import("../../../../lib/chat/send/pending-user-text.ts");
const { noteWorkerCapabilities } = await import("../../../../lib/net/ws/worker-capabilities.ts");
function focus(sid) {
    host.sessions.activeChatKey = sid;
    host.sessions.currentSessionId = sid?.startsWith("local_") ? null : sid;
    host.runtime.currentSessionId = host.sessions.currentSessionId;
}
function composer(input, { runningMessageMode = "queue", ...overrides } = {}) {
    host.sessions.composerDrafts[overrides.activeChatKey ?? "A"] = input;
    const hook = useChatSubmit({
        bound: null, input, activeChatKey: "A", currentSessionId: "A", isRunning: true,
        noEnabledModels: false, promptNeedModel() { }, send: () => true,
        setComposerInputFor(owner, value) {
            host.draftWrites.push([owner, value]);
            host.sessions.composerDrafts[owner] = value;
            if (host.collectPastesOnClear && value === "")
                pasteStore.retainOnly(new Set());
        },
        setHistoryIndex() { }, slash: { runCommand: () => false, close() { } },
        pendingImages: [], pendingDocs: [], clearAttachmentsAfterSubmit() { },
        thinking: "medium", webSearchEnabled: false, fastEnabled: false, fastSupported: false,
        dispatchFunction: () => false,
        ...overrides,
    });
    // Enter steers, ⌘/Ctrl+Enter queues: the mode rides on each submit.
    return { ...hook, submit: () => hook.submit(runningMessageMode) };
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
        pending.clearPendingUserText(sid);
        pending.clearPendingFirstAck(sid);
    }
    pasteStore.retainOnly(new Set());
    useSendQueue.setState({ queues: {} });
    Object.assign(host.runtime, { currentSessionId: "A" });
  for (const id of Object.keys(executionStops)) delete executionStops[id];
  for (const id of Object.keys(sendStops)) delete sendStops[id];
    Object.assign(host, {
        snapshot: undefined, postCommand: undefined, frames: [], commands: [], notes: [], toasts: [], draftWrites: [], runWrites: [],
        globalRunWrites: [], welcomeWrites: [], collectPastesOnClear: false,
        expandMentions: async (text) => ({ text }),
    });
    host.sessions = {
        activeChatKey: "A", currentSessionId: "A", welcomeVisible: true,
        runningTasks: {}, rowsByView: {}, rowsById: {}, messageOrder: {}, composerDrafts: {}, pendingDecisions: [],
        pendingProjectsByChat: {}, composerSettingsBySession: {}, additionalWorkingDirsBySession: {},
        setRunningTaskFor(sid, task) {
            host.runWrites.push([sid, task]);
            if (task)
                this.runningTasks[sid] = task;
            else
                delete this.runningTasks[sid];
        },
    };
    host.socket = { readyState: 1, send: wire => host.frames.push(JSON.parse(wire)) };
});
async function mounted(specs) {
    const parsed = parseHTML('<html><body><div id="root"></div></body></html>');
    Object.assign(globalThis, { window: parsed.window, document: parsed.document, IS_REACT_ACT_ENVIRONMENT: true });
    const views = [];
    const root = createRoot(document.getElementById("root"));
    function Probe({ i, s }) { views[i] = composer(s.text, { isRunning: false, activeChatKey: s.owner, currentSessionId: s.owner, bound: s.bound ?? null, ...s.overrides }); return null; }
    const render = () => root.render(createElement("div", null, ...specs.map((s, i) => createElement(Probe, { key: i, i, s }))));
    await act(render);
    return { views, async update(next) { specs = next; await act(render); }, async close() { await act(() => root.unmount()); } };
}
function deferMentions() { const pending = []; host.expandMentions = text => new Promise((resolve, reject) => pending.push({ text, resolve: () => resolve({ text }), reject })); return pending; }
test("same hook and focused/bound composers share one pending owner intent", async () => {
    const d = deferMentions();
    const v = await mounted([{ owner: "A", text: "same" }, { owner: "A", text: "same", bound: "A" }]);
    try {
        const a = v.views[0].submit();
        const repeated = v.views[0].submit();
        const peer = v.views[1].submit();
        assert.equal(d.length, 1);
        d[0].resolve();
        await Promise.all([a, repeated, peer]);
        assert.equal(host.frames.length, 1);
        assert.equal(host.sessions.composerDrafts.A, "", "unchanged accepted intent clears its body");
    }
    finally {
        await v.close();
    }
});
test("switch from preparing A to B permits independent captured sends", async () => {
    const d = deferMentions();
    const v = await mounted([{ owner: "A", text: "a" }]);
    try {
        const a = v.views[0].submit();
        focus("B");
        await v.update([{ owner: "B", text: "b" }]);
        const b = v.views[0].submit();
        assert.equal(d.length, 2);
        d[1].resolve();
        await b;
        d[0].resolve();
        await a;
        assert.deepEqual(host.frames.map(x => [x.session_id, x.text]), [["B", "b"], ["A", "a"]]);
    }
    finally {
        await v.close();
    }
});
test("older preparation does not clear edited owner draft", async () => {
    const d = deferMentions();
    const v = await mounted([{ owner: "A", text: "old" }]);
    try {
        const a = v.views[0].submit();
        await v.update([{ owner: "A", text: "new draft" }]);
        d[0].resolve();
        await a;
        assert.equal(host.sessions.composerDrafts.A, "new draft");
        assert.equal(host.frames[0].text, "old");
    }
    finally {
        await v.close();
    }
});
test("a second submit before the pending render keeps its own queued text", async () => {
    const v = await mounted([{ owner: "A", text: "queued first" }]);
    try {
        await v.views[0].submit();
        const request = pending.getPendingUserRequestId("A");
        assert.ok(request);
        await v.update([{ owner: "A", text: "queued second" }]);
        await v.views[0].submit();
        assert.equal(host.frames.length, 1);
        assert.equal(pending.getPendingUserRequestId("A"), request);
        assert.deepEqual(queueFor("A").map(row => [row.text, Boolean(row.sending)]), [["queued first", true], ["queued second", false]]);
        pending.acknowledgePendingUserText("A");
        pending.clearPendingUserText("A");
        useSendQueue.getState().drain("A");
        assert.deepEqual(host.frames.map(frame => frame.text), ["queued first", "queued second"]);
    } finally {
        await v.close();
    }
});
test("mention rejection falls back to original text and later explicit send remains possible", async () => {
    const d = deferMentions();
    const v = await mounted([{ owner: "A", text: "first @file" }]);
    try {
        const a = v.views[0].submit();
        d[0].reject(new Error("resolve failed"));
        await a;
        assert.equal(host.frames.length, 1);
        assert.equal(host.frames[0].text, "first @file");
        // The next independent send follows admission and release.
        pending.acknowledgePendingUserText("A");
        pending.clearPendingUserText("A");
        host.sessions.setRunningTaskFor("A", null);
        await v.update([{ owner: "A", text: "second @file" }]);
        const b = v.views[0].submit();
        d[1].resolve();
        await b;
        assert.equal(host.frames.length, 2);
        assert.equal(host.frames[1].text, "second @file");
    }
    finally {
        await v.close();
    }
});
test("different draft submitted during preparation is observably distinct", async () => {
    const d = deferMentions();
    const v = await mounted([{ owner: "A", text: "old" }]);
    try {
        const a = v.views[0].submit();
        await v.update([{ owner: "A", text: "new intent" }]);
        const b = v.views[0].submit();
        d.forEach(x => x.resolve());
        await Promise.all([a, b]);
        assert.deepEqual(host.frames.map(x => x.text), ["old"]);
        assert.equal(host.sessions.composerDrafts.A, "new intent");
        assert.ok(host.toasts[0][0].includes("was not sent"));
    }
    finally {
        await v.close();
    }
});
test("actual mention body timeout sends fallback without clearing an edited draft", async () => {
    const { expandAtMentions } = await import("../../../../components/chat/composer/attach/mention/at-mention.ts");
    const originalFetch = globalThis.fetch;
    const originalTimeout = AbortSignal.timeout;
    let controller;
    let bodyStarted;
    const ready = new Promise(resolve => { bodyStarted = resolve; });
    AbortSignal.timeout = milliseconds => {
        assert.equal(milliseconds, 15000);
        controller = new AbortController();
        return controller.signal;
    };
    globalThis.fetch = async (_url, { signal }) => ({
        ok: true,
        json: () => new Promise((_resolve, reject) => {
            signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
            bodyStarted();
        }),
    });
    host.expandMentions = text => expandAtMentions(text, null);
    const view = await mounted([{ owner: "A", text: "inspect @frozen.txt" }]);
    let submission;
    try {
        submission = view.views[0].submit();
        await Promise.race([
            ready,
            submission.then(() => { throw new Error("submission settled before mention body started"); }),
        ]);
        await view.update([{ owner: "A", text: "edited draft" }]);
        controller.abort();
        await submission;
        assert.equal(host.frames.length, 1);
        assert.equal(host.frames[0].text, "inspect @frozen.txt");
        assert.equal(host.sessions.composerDrafts.A, "edited draft");
        // The next independent send follows admission and release.
        pending.acknowledgePendingUserText("A");
        pending.clearPendingUserText("A");
        host.sessions.setRunningTaskFor("A", null);
        host.expandMentions = async (text) => ({ text });
        await view.views[0].submit();
        assert.equal(host.frames.length, 2);
    }
    finally {
        controller?.abort();
        await submission;
        await view.close();
        globalThis.fetch = originalFetch;
        AbortSignal.timeout = originalTimeout;
    }
});

for (const [failure, broken] of [
    ["a closed socket", { readyState: 3 }],
    ["a failing write", { readyState: 1, send() { throw new Error("controlled write failure"); } }],
]) {
    test(failure + " keeps the message in the queue for the reconnect", async (t) => {
        t.mock.method(console, "error", () => {});
        const view = await mounted([{ owner: "A", text: "send after reconnect" }]);
        const socket = host.socket;
        host.socket = broken;
        try {
            await view.views[0].submit();
            assert.deepEqual(queueFor("A").map(row => [row.text, row.sending, row.request.outcome]), [["send after reconnect", false, "unsent"]]);
            assert.equal(host.sessions.composerDrafts.A, "");
            assert.deepEqual(host.sessions.messageOrder.A ?? [], []);
            host.socket = socket;
            useSendQueue.getState().drain("A");
            assert.deepEqual(host.frames.map(frame => frame.text), ["send after reconnect"]);
        } finally {
            host.socket = socket;
            await view.close();
        }
    });
}

test("changed attachment intent keeps its unsent caption when older preparation settles", async () => {
    const d = deferMentions();
    const v = await mounted([{ owner: "A", text: "inspect @file.txt" }]);
    const added = { id: "new-doc", order: 1, filename: "new.txt", sourcePath: "/tmp/new.txt", ext: "txt", sizeBytes: 3, dataB64: "YWJj", content: "abc" };
    try {
        const older = v.views[0].submit();
        await v.update([{ owner: "A", text: "inspect @file.txt", overrides: { pendingDocs: [added] } }]);
        await v.views[0].submit();
        assert.equal(d.length, 1, "changed attachment intent is explicitly not submitted during old preparation");
        assert.match(host.toasts.at(-1)[0], /This draft was not sent/);
        assert.equal(host.sessions.composerDrafts.A, "inspect @file.txt");
        d[0].resolve();
        await older;
        assert.equal(host.frames.length, 1);
        assert.equal(host.frames[0].text, "inspect @file.txt");
        assert.equal(host.frames[0].attachments, undefined);
        assert.equal(host.sessions.composerDrafts.A, "inspect @file.txt", "caption of the explicitly unsent changed attachment intent must remain");
    } finally {
        for (const x of d) x.resolve();
        await v.close();
    }
});

for (const peer of [false, true]) {
    test(`changed settings intent preserves same body (${peer ? "peer" : "same"} composer)`, async () => {
        const d = deferMentions();
        const caption = "inspect @file.txt";
        const specs = [{ owner: "A", text: caption }];
        if (peer) specs.push({ owner: "A", text: caption, bound: "A" });
        const v = await mounted(specs);
        try {
            const older = v.views[0].submit();
            specs[peer ? 1 : 0] = { ...specs[peer ? 1 : 0], overrides: { thinking: "high" } };
            await v.update(specs);
            await v.views[peer ? 1 : 0].submit();
            assert.equal(d.length, 1);
            assert.match(host.toasts.at(-1)[0], /This draft was not sent/);
            d[0].resolve();
            await older;
            assert.equal(host.frames.length, 1);
            assert.equal(host.frames[0].text, caption);
            assert.equal(host.sessions.composerDrafts.A, caption);
        } finally {
            for (const x of d) x.resolve();
            await v.close();
        }
    });
}

for (const isRunning of [false, true]) {
    test("branch queue captures intent before mention resolution " + (isRunning ? "while running" : "while idle"), async () => {
        host.sessions.composerSettingsBySession.A = { active_branch_id: "first", permission_mode: "ask", sandbox: true };
        const d = deferMentions();
        const view = await mounted([{ owner: "A", text: "for the first branch", overrides: { isRunning } }]);
        try {
            const send = view.views[0].submit();
            host.sessions.composerSettingsBySession.A = { active_branch_id: "second", permission_mode: "bypass", sandbox: false };
            d[0].resolve();
            await send;
            assert.deepEqual(host.frames.map(f => [f.text, f.expected_branch_id, f.permission_mode, f.sandbox_enabled]),
                [["for the first branch", "first", "inherit", undefined]], "that branch's own settings decide, not those now shown");
        } finally {
            await view.close();
        }
    });
}

/** Sent again: every field but the id of the transmission is the same. */
function sameMessage(again, original) {
    assert.notEqual(again.request_id, original.request_id);
    assert.deepEqual({ ...again, request_id: 0 }, { ...original, request_id: 0 });
}

for (const reason of ["stopped_before_admission", "unconfirmed"]) {
    test("a message with files stays on its branch after " + reason, async () => {
        host.sessions.composerSettingsBySession.A = { active_branch_id: "first", permission_mode: "ask" };
        const overrides = { pendingDocs: [{ id: "data", ext: "txt", filename: "for-a.txt", dataB64: "QUFB", sizeBytes: 3 }] };
        const view = await mounted([{ owner: "A", text: "for the first branch", overrides }]);
        try {
            await view.views[0].submit();
            const original = host.frames[0];
            assert.equal(original.expected_branch_id, "first");
            host.sessions.composerSettingsBySession.A = { active_branch_id: "second", permission_mode: "bypass" };
            host.sessions.composerDrafts.A = "new draft";
            pending.rejectPendingUserText("A", reason === "unconfirmed" ? { unanswered: true } : { code: reason });
            assert.equal(host.sessions.composerDrafts.A, "new draft");
            const row = queueFor("A")[0];
            assert.equal(row.docs[0].dataB64, "QUFB");
            assert.equal(row.deliveryError, true);
            assert.equal(host.frames.length, 1, "it waits for the person");
            useSendQueue.getState().retryDraft("A", row.id);
            const retry = host.frames[1];
            assert.equal(retry.expected_branch_id, "first");
            assert.equal(retry.text, original.text);
            assert.deepEqual(retry.attachments, original.attachments);
            if (reason === "unconfirmed") sameMessage(retry, original);
            else assert.notEqual(retry.client_request_id, original.client_request_id);
        } finally {
            await view.close();
        }
    });
}

test("a demonstration without an answer is repeated after a reload exactly as it was", async () => {
    const { useRecordingStore } = await import("../../../../lib/recording/recording-store.ts");
    const { parseQueues, storableQueues } = await import("../../../../lib/chat/send/queue-storage.ts");
    const recording = { id: "demo-first", purpose: "workflow", steps: 2, duration_ms: 152, images: 1 };
    useRecordingStore.getState().setPending("focused", recording);
    host.sessions.composerSettingsBySession.A = { active_branch_id: "first", permission_mode: "ask" };
    const view = await mounted([{ owner: "A", text: "only the first branch" }]);
    try {
        await view.views[0].submit();
        const original = host.frames[0];
        assert.equal(original.recording, recording.id);
        assert.equal(useRecordingStore.getState().pending.focused, undefined);
        host.sessions.composerSettingsBySession.A = { active_branch_id: "second" };
        const newer = { ...recording, id: "new-recording" };
        useRecordingStore.getState().setPending("focused", newer);
        pending.rejectPendingUserText("A", { unanswered: true });
        useSendQueue.setState({ queues: parseQueues(JSON.parse(JSON.stringify(storableQueues(useSendQueue.getState().queues)))) });
        const [held] = queueFor("A");
        assert.equal(held.deliveryError, true);
        assert.deepEqual(held.request, { requestId: original.client_request_id, branchId: "first", outcome: "unanswered" });
        useSendQueue.getState().retryDraft("A", held.id);
        sameMessage(host.frames[1], original);
        assert.deepEqual(useRecordingStore.getState().pending.focused, newer);
    } finally {
        useRecordingStore.getState().setPending("focused", null);
        await view.close();
    }
});
