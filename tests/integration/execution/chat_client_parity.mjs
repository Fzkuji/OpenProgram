// Read a single Worker timeline from stdin. Both interactive clients run their
// own composer, receive path and cancellation command without opening a port.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import module, { createRequire } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { stripVTControlCharacters } from "node:util";

const trace = JSON.parse(readFileSync(0, "utf8"));
const [, , app, scenario, workdir] = process.argv;
const sid = trace.sid;
const web = name => import(pathToFileURL(resolve("apps/web", name)).href);
const requireApp = name => createRequire(resolve("apps", name, "package.json"));
// A Python-only checkout can omit npm dependencies. Missing application
// modules or any failure after loading the test prerequisites must fail.
const prerequisites = app === "web"
  ? ["react", "react-dom", "linkedom", "typescript"]
  : ["react", "react-reconciler", "esbuild"];
for (const name of prerequisites) {
  try { requireApp(app).resolve(name); }
  catch (error) {
    if (error.code !== "MODULE_NOT_FOUND") throw error;
    console.error("Missing " + name + " for apps/" + app + ". Install npm workspace dependencies.");
    process.exit(77);
  }
}
if (app === "web" && !module.registerHooks) {
  console.error("Web test loader requires Node with module.registerHooks");
  process.exit(77);
}
const sent = [];
const send = (frame) => { sent.push(structuredClone(frame)); return true; };
const messages = (action) => sent.filter(frame => frame.action === action);
const chats = () => messages("chat");
const cancels = () => messages("execution.cancel");
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
globalThis.fetch = async () => new Response("{}", { status: 404 });

function answerLoad(frames, command, receive) {
  assert.equal(command.session_id, sid);
  for (const frame of frames) {
    receive({ ...frame, data: { ...frame.data, request_id: command.request_id } });
  }
}

async function browser() {
  const { installLoader } = await web("tests/_support/load.mjs");
  installLoader({ transpileTs: true });
  const { installDom, render } = await web("tests/_support/dom.mjs");
  installDom({ pathname: "/s/" + sid });
  let socket;
  class Socket {
    static OPEN = 1; static CLOSED = 3;
    readyState = 1; listeners = new Set();
    constructor() { socket = this; }
    addEventListener(kind, listener) { if (kind === "message") this.listeners.add(listener); }
    removeEventListener(kind, listener) { if (kind === "message") this.listeners.delete(listener); }
    send(raw) { if (raw !== "ping") send(JSON.parse(raw)); }
    close() {
      if (this.readyState === Socket.CLOSED) return;
      this.readyState = Socket.CLOSED;
      this.onclose?.({});
    }
    receive(frame) {
      const event = { data: JSON.stringify(frame) };
      this.onmessage?.(event);
      for (const listener of this.listeners) listener(event);
    }
  }
  globalThis.WebSocket = window.WebSocket = Socket;
  const { createElement } = requireApp("web")("react");
  const { useWS } = await web("lib/net/ws/use-ws.ts");
  const { runtimeState } = await web("lib/runtime-bridge/state.ts");
  const { selectRow, useSessionStore } = await web("lib/session-store/index.ts");
  const { sendChatMessage } = await web("components/chat/composer/submit/send-chat-message.ts");
  const { stopSession } = await web("components/chat/composer/submit/use-chat-submit.ts");
  const { flushTextFrames } = await web("lib/net/ws/text-frames.ts");
  const { getPendingUserRequestId } = await web("lib/chat/send/pending-user-text.ts");
  const { requestSessionLoad } = await web("lib/runtime-bridge/session/session-load.ts");
  const { HISTORY_PROTOCOL } = await web("lib/chat/history/session-history.ts");
  const store = () => useSessionStore.getState();
  useSessionStore.setState({ currentSessionId: sid });
  function Host() { useWS(); return null; }
  const view = await render(createElement(Host));
  const settle = async () => view.act(async () => {
    flushTextFrames();
    await sleep(0);
    flushTextFrames();
  });
  // The Worker announces its capabilities before it reads a connection's first command.
  const open = () => { socket.onopen?.(); socket.receive(trace.handshake); };
  await settle();
  runtimeState.currentSessionId = sid;
  open();
  await settle();
  if (!messages("load_session").length) {
    requestSessionLoad({ action: "load_session", session_id: sid, history_version: HISTORY_PROTOCOL }, true);
  }
  answerLoad(trace.web_open, messages("load_session").at(-1), frame => socket.receive(frame));
  await settle();
  return {
    submit: async (text) => {
      assert(sendChatMessage({ text, sessionId: sid, thinking: "medium", webSearchEnabled: false }));
      await settle();
    },
    stop: async () => { stopSession(sid, send); await settle(); },
    feed: frame => socket.receive(frame),
    settle,
    async close() {
      // Close while useWS still owns the socket, so it releases pending
      // change queries. Unmount clears its reconnect timer.
      socket.close();
      await view.unmount();
    },
    async reconnect() {
      const previous = socket;
      previous.close();
      await waitFor(() => socket !== previous, "useWS did not reconnect");
      open();
      await settle();
    },
    displays(answer) {
      return this.inspect().rows.some(([role, text]) => role === "assistant" && text === answer);
    },
    inspect() {
      const state = store();
      const rows = (state.messageOrder[sid] ?? []).map(id => selectRow(sid, id)(state)).filter(Boolean);
      return {
        running: Boolean(state.runningTasks[sid]),
        pending: getPendingUserRequestId(sid),
        rows: rows.map(row => [row.role, row.content, row.status]),
      };
    },
  };
}

async function terminal() {
  // Bundle in a temporary directory, using the same TSX entry and stdin
  // harness as the CLI component tests. No client package build is required.
  const require = requireApp("cli");
  const outfile = resolve(workdir, "parity-repl.cjs");
  await require("esbuild").build({
    stdin: {
      contents: `
        export { createElement } from "react";
        export { REPL } from "./src/screens/REPL";
        export { KEYS, renderWithKeys } from "./tests/keyHarness";
        export { default as instances } from "./src/runtime/ink/instances";
      `,
      resolveDir: resolve("apps/cli"),
    },
    bundle: true, platform: "node", target: "node22", format: "cjs", outfile, jsx: "automatic", logLevel: "error",
  });
  const { createElement, instances, KEYS, renderWithKeys, REPL } = require(outfile);
  const listeners = new Set();
  const states = new Set();
  let state = "connected";
  const client = {
    getState: () => state,
    hasCapability: key => trace.handshake.server.capabilities.includes(key),
    send, sendNow: send,
    on(cb) { listeners.add(cb); return () => listeners.delete(cb); },
    onState(cb) { states.add(cb); cb(state); return () => states.delete(cb); },
  };
  const deliver = frame => { for (const listener of listeners) listener(frame); };
  const view = renderWithKeys(createElement(REPL, { client, initialConversation: sid, altScreen: false }));
  await view.settle();
  assert.equal(instances.size, 1);
  const [ink] = instances.values();
  answerLoad(trace.cli_open, messages("load_session").at(-1), deliver);
  await view.settle();
  return {
    submit: async (text) => { await view.type(text); await view.type(KEYS.enter); },
    stop: async () => { await view.type(KEYS.escape); },
    feed: deliver, settle: view.settle, close: view.unmount,
    async reconnect() {
      for (state of ["disconnected", "connected"]) {
        for (const listener of states) listener(state);
        await view.settle();
      }
    },
    displays(answer) {
      // Ink normally writes only changed cells. Capture one full repaint
      // of this mounted REPL so a reply erased since the last read fails.
      const start = view.frames.length;
      ink.forceRedraw();
      const screen = view.frames.slice(start).join("");
      return stripVTControlCharacters(screen).includes(answer);
    },
  };
}

const view = app === "web" ? await browser() : await terminal();
// Bind transport-generated request and cancel IDs. The Worker execution,
// row identifiers, revisions, receipt statuses and event order stay intact.
const ids = new Map();
function feed(frame) {
  view.feed(JSON.parse(JSON.stringify(frame, (key, v) =>
      ["client_request_id", "clientRequestId", "command_id"].includes(key) ? (ids.get(v) ?? v) : v)));
}
async function show(turn, start = 0, end = turn.frames.length) {
  for (let i = start; i < end; i++) {
    if (app === "web" ? turn.skip_web.includes(i) : turn.frames[i].type === "transcript_update") continue;
    feed(turn.frames[i]);
  }
  await view.settle();
}

async function waitFor(test, message) {
  for (let i = 0; !test() && i < 125; i++) await sleep(40);
  assert(test(), message);
}

async function submit(turn) {
  const before = chats().length;
  await view.submit(turn.text);
  assert.equal(chats().length, before + 1, "the next send did not reach the Worker");
  const request = chats().at(-1);
  assert.equal(request.text, turn.text);
  assert.equal(request.session_id, sid);
  assert(request.client_request_id && ![...ids.values()].includes(request.client_request_id));
  ids.set(turn.id, request.client_request_id);
  return request;
}

function answerRunState(turn, command) {
  assert.equal(command.session_id, sid);
  if (!command.request_id) return feed(turn.run.plain);
  // Preserve the Worker's echo contract. Map only the probe's generated ID.
  const frame = turn.run.tagged;
  assert.equal(frame.data.request_id, "state-probe");
  feed({ ...frame, data: { ...frame.data, request_id: command.request_id } });
}

/** Answer only the reads requested by this client, including reads
 * scheduled by a receipt handler after its state update. */
async function resync(turn, after) {
  const until = Date.now() + 2500;
  let i = after;
  do {
    for (const command of sent.slice(i)) {
      i++;
      if (command.action === "execution.replay") {
        assert.equal(command.execution_id, turn.execution);
        feed(turn.replay);
      }
      if (command.action === "load_session") {
        answerLoad(app === "web" ? turn.web_loaded : turn.loaded, command, feed);
      }
      if (command.action === "get_run_state") answerRunState(turn, command);
      if (command.action === "list_branches") for (const frame of turn.branches) feed(frame);
    }
    await view.settle();
    if (view.displays(turn.answer) && i === sent.length) return true;
    await sleep(20);
  } while (Date.now() < until);
  return false;
}

async function lifecycle() {
  for (const name of ["normal", "early", "during", "next"]) {
    const turn = trace[name];
    const submitted = await submit(turn);
    if (name === "early") {
      await view.stop();
      assert.equal(cancels().length, 1);
      assert.equal(cancels()[0].client_request_id, submitted.client_request_id);
      ids.set("stop-before", cancels()[0].command_id);
      for (const frame of turn.stop) feed(frame);
    }
    if (name === "during") {
      await show(turn, 0, turn.stop_at);
      for (const frame of trace.normal.late_stop) feed(frame);
      feed(trace.normal.ack);
      await view.settle();
      await view.stop();
      assert.equal(cancels().length, 2);
      assert.equal(cancels()[1].execution_id, turn.execution, "a delayed ACK redirected the stop");
      ids.set("stop-during", cancels()[1].command_id);
      await show(turn, turn.stop_at);
    } else {
      if (name === "next") {
        feed(trace.normal.conflict);
        for (const frame of trace.normal.late_frames) feed(frame);
        await view.settle();
        if (app === "web") assert.equal(view.inspect().pending, submitted.client_request_id, "a previous reply completed the pending send");
      }
      await show(turn);
    }
    if (app === "web") {
      const { running, pending, rows } = view.inspect();
      assert(!running && !pending, "the terminal turn still occupies the conversation");
      assert.deepEqual(rows.slice(-2), [["user", turn.text, "done"], ["assistant", turn.answer,
        name === "normal" || name === "next" ? "done" : "cancelled"]]);
      assert.equal(rows.length, 2 * chats().length);
    } else if (name === "normal" || name === "next") {
      assert(view.displays(turn.answer), "REPL did not display the complete reply");
    }
  }
  assert.equal(chats().length, 4);
  assert.equal(cancels().length, 2);
}

async function recover() {
  const turn = trace.normal;
  const original = await submit(turn);
  feed(turn.pending);
  feed(turn.pending);
  await waitFor(() => chats().length >= 2, "request_pending did not retry the original send");
  // The same command under its client_request_id, and a request_id of its own
  // for each transmission. An error about the first one ends nothing.
  const { request_id: again, ...repeated } = chats()[1];
  const { request_id: once, ...command } = original;
  assert.deepEqual(repeated, command);
  assert(once && again && again !== once && again !== original.client_request_id);
  feed({ type: "error", error: "forbidden", action: "chat", session_id: sid, request_id: once });
  await view.settle();
  if (app === "web") {
    assert.equal(view.inspect().pending, original.client_request_id, "an error about the first transmission ended the send");
  }
  assert(!view.displays(turn.answer), "the answer appeared before any Worker reply");
  const after = sent.length;
  feed(turn.admitted);
  await view.settle();
  const displayedAfterReceipt = await resync(turn, after);
  const cut = sent.length;
  await view.reconnect();
  if (app === "cli") assert(sent.slice(cut).some(command => command.action === "load_session"),
    "the REPL did not request the transcript on reconnect");
  assert(await resync(turn, cut), "the response was missing after reconnect");
  // The original ACK contains an older first_read with only the user row.
  feed(turn.ack);
  await view.settle();
  assert(view.displays(turn.answer), "an older first_read removed the restored assistant reply");
  assert(displayedAfterReceipt, "a completed receipt must recover the original reply without reconnecting");
  assert.equal(chats().length, 2);
  await submit(trace.early);
  await view.stop();
  assert.equal(cancels().length, 1);
  assert.equal(cancels()[0].client_request_id, ids.get(trace.early.id));
  ids.set("stop-before", cancels()[0].command_id);
  for (const frame of trace.early.stop) feed(frame);
  await show(trace.early);
  assert.equal(chats().length, 3);

  // A retry can also discover an active turn before that turn's original ACK.
  // Its cancellation must target the same execution the Worker just reported.
  const active = trace.during;
  await submit(active);
  const asked = messages("get_run_state").length;
  feed(active.running);
  await waitFor(() => messages("get_run_state").length > asked, "no active receipt probe");
  const probe = messages("get_run_state").at(-1);
  if (app === "cli") assert(probe.request_id, "the active execution probe must be correlated");
  answerRunState(active, probe);
  await view.settle();
  await view.stop();
  assert.equal(cancels().length, 2);
  assert.equal(cancels()[1].execution_id, active.execution);
  ids.set("stop-during", cancels()[1].command_id);
  await show(active);
  assert.equal(chats().length, 4);
  assert.equal(cancels().length, 2);
}

try {
  if (scenario === "recover") await recover();
  else await lifecycle();
} finally {
  await view.close();
}
process.stdout.write("\nparity passed " + app + " " + scenario + "\n");
