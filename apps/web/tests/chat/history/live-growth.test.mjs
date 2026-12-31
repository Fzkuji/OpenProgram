// A conversation that stays open while it grows: live turns fill the same
// window a read fills, and the rows behind it leave the store with it.
import assert from "node:assert/strict";
import test from "node:test";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";

import { installDom } from "../../_support/dom.mjs";
import { scratchDir } from "../../scratch-dir.mjs";

const root = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const dir = scratchDir(root, "live-growth");
await build({ absWorkingDir: root, stdin: { contents: `
export {seedWholeRead,loadOlderSessionHistory} from './lib/runtime-bridge/session/session-history-loader';
export {applyTranscriptUpdate} from './lib/runtime-bridge/session/transcript-updates';
export {applyReadToView} from './lib/chat/transcript/apply-read';
export {setPendingUserText,clearPendingUserText} from './lib/chat/send/pending-user-text';
export { setSocket } from './lib/net/ws/socket';
export {useSessionStore} from './lib/session-store';
export {useSessionHistory} from './lib/chat/history/session-history';
export {setRowHeight,heightsFor} from './lib/chat/history/message-window';
export {queueTextFrame,flushTextFrames} from './lib/net/ws/text-frames';
export {subscribeRowText} from './lib/session-store/row-text';
`, resolveDir: root }, bundle: true, format: "esm", platform: "node", packages: "external", tsconfig: join(root, "tsconfig.json"), outfile: join(dir, "test.mjs") });
// Node's own, before the DOM's Event takes its place.
const { MessageEvent } = globalThis;
installDom({ pathname: "/chat" });
class Socket extends EventTarget {
  static OPEN = 1;
  readyState = 1;
  sent = [];
  send(text) { this.sent.push(JSON.parse(text)); }
}
globalThis.WebSocket = Socket;
const {
  seedWholeRead, loadOlderSessionHistory, applyTranscriptUpdate, applyReadToView, setSocket, useSessionStore,
  useSessionHistory, queueTextFrame, flushTextFrames, subscribeRowText, setPendingUserText, clearPendingUserText,
} = await import(pathToFileURL(join(dir, "test.mjs")));
const LIMIT = 6 * 25;
const turn = (n, fields = {}) => ({ id: `t${n}`, rows: [
  { id: `t${n}`, role: "user", rowKind: "user", content: `Question ${n}`, status: "done", timestamp: n },
  { id: `t${n}_reply`, role: "assistant", rowKind: "assistant", content: `Answer ${n}`, status: "done", timestamp: n, calledBy: `t${n}`, ...fields },
] });
const order = (id) => useSessionStore.getState().messageOrder[id];
const page = (id) => useSessionHistory.getState().pages[id];
const rested = () => new Promise((resolve) => setTimeout(resolve, 5));

function open(id, count = 10) {
  const turns = Array.from({ length: count }, (_, n) => turn(n));
  useSessionStore.setState({ rowsByView: {}, messageOrder: {}, overlaysByView: {}, heldFramesByView: {} });
  useSessionStore.setState({ currentSessionId: "elsewhere" });
  setSocket(new Socket());
  applyReadToView(id, seedWholeRead(id, turns, { head_id: "h", revision: 1, start: 0, end: count, total: count, before: null, after: null }));
  let revision = 1, next = count;
  const update = (changes) => applyTranscriptUpdate({ session_id: id, view: id, previous: revision, revision: ++revision, changes });
  const grow = async (turns, fields) => {
    for (let n = 0; n < turns; n += 1, next += 1) {
      update([{ kind: "turn_upsert", afterTurnId: `t${next - 1}`, turn: turn(next, fields) }]);
      await rested();
    }
  };
  return { update, grow };
}

test("turn 400 holds what turn 150 held: the newest turns, and a cursor to the rest", async () => {
  const { grow } = open("grow");
  await grow(390);
  const held = order("grow");
  assert.ok(held.length <= LIMIT * 2, `${held.length} rows`);
  assert.equal(Object.keys(useSessionStore.getState().rowsByView.grow).length, held.length);
  assert.equal(held.at(-1), "t399_reply");
  const { start, end, total, before, after: newer } = page("grow");
  assert.deepEqual({ end, total, newer }, { end: 400, total: 400, newer: null });
  assert.equal(before, held[0]);
  assert.equal(held[0], `t${start}`);
  assert.equal(held.length, (end - start) * 2);
});

test("the turns that left are read again from the server, in their place", async () => {
  const { grow } = open("back");
  await grow(200);
  const { start } = page("back");
  const socket = new Socket();
  setSocket(socket);
  const load = loadOlderSessionHistory("back");
  await Promise.resolve();
  assert.equal(socket.sent.at(-1).history_before, `t${start}`);
  const turns = Array.from({ length: 25 }, (_, n) => turn(start - 25 + n));
  socket.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "session_history_page", data: {
    action: "load_session", request_id: socket.sent.at(-1).request_id, id: "back", turns,
    window: { head_id: "h", revision: 99, start: start - 25, end: start, total: 210, before: `t${start - 25}`, after: `t${start - 1}` },
  } }) }));
  await load;
  assert.equal(order("back")[0], `t${start - 25}`);
  assert.deepEqual([...order("back")], [...new Set(order("back"))], "no row twice");
});

test("a reply still running stays drawn after its turn left, keeps its text, and goes once it has finished", async () => {
  const { update, grow } = open("run");
  await grow(1, { status: "running", blocks: [{ type: "text", id: "text:0", text: "Working" }], content: "Working" });
  await grow(199);
  const running = "t10_reply";
  assert.equal(page("run").start > 10, true);
  assert.equal(order("run")[0], running, "above the turns that came after it");
  queueTextFrame({ rowId: running, itemId: "text:0", itemIndex: 0, offset: 7, type: "text", text: " on it" });
  flushTextFrames();
  assert.equal(useSessionStore.getState().rowsByView.run[running].content, "Working on it");
  update([{ kind: "turn_upsert", afterTurnId: "t9", turn: turn(10, { status: "done" }) }]);
  assert.equal(page("run").total, 210, "an old turn written again is not a new one");
  await grow(60);
  assert.equal(order("run").includes(running), false);
  assert.ok(order("run").length <= LIMIT * 2);
});

test("a send not answered yet stays at the end while turns leave", async () => {
  const { grow } = open("send");
  setPendingUserText("send", "Hello", Date.now(), { messageId: "mine", requestId: "r" });
  useSessionStore.getState().applyLocalChange("send", { kind: "local_append", row: { id: "mine", role: "user", rowKind: "user", content: "Hello", status: "pending" } });
  await grow(200);
  assert.equal(order("send").at(-1), "mine");
  clearPendingUserText("send");
});

test("a streamed word writes one row and tells only its readers", async () => {
  const { grow } = open("text");
  await grow(1, { status: "running", blocks: [{ type: "text", id: "text:0", text: "One" }], content: "One" });
  const store = useSessionStore.getState();
  const rows = store.rowsByView.text;
  const other = rows.t5_reply;
  const told = { store: 0, row: 0, view: 0, other: 0 };
  const offs = [
    useSessionStore.subscribe(() => { told.store += 1; }),
    subscribeRowText("text", "t10_reply", () => { told.row += 1; }),
    subscribeRowText("text", null, () => { told.view += 1; }),
    subscribeRowText("text", "t5_reply", () => { told.other += 1; }),
  ];
  const say = (itemIndex, offset, text) => {
    queueTextFrame({ rowId: "t10_reply", itemId: `text:${itemIndex}`, itemIndex, offset, type: "text", text });
    flushTextFrames();
  };
  say(0, 3, " two");
  say(0, 7, " three");
  assert.deepEqual(told, { store: 0, row: 2, view: 2, other: 0 });
  assert.equal(useSessionStore.getState().rowsByView.text, rows, "nothing is copied");
  assert.equal(rows.t10_reply.content, "One two three");
  assert.equal(rows.t5_reply, other);
  // A new block changes the shape of the reply: every reader of the view hears it.
  say(1, 0, "Next");
  assert.equal(told.store, 1);
  assert.equal(useSessionStore.getState().rowsByView.text.t10_reply.blocks.length, 2);
  for (const off of offs) off();
});
