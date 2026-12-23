/** What the page tells the Worker it shows, and how a read and the text
 *  that was not sent meanwhile come together again. */
import { test } from "node:test";
import assert from "node:assert/strict";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { loadRecordings, withOpenChat } from "../../_support/transcript-replay.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const stored = loadRecordings(join(here, "recordings")).find((recording) => recording.name === "sync_sub_agent");
const session = stored.session_id;
const loaded = stored.cold.find((frame) => frame.type === "session_loaded");
const cursor = loaded.data.window.revision;
const lastTurn = loaded.data.turns.at(-1);

const gap = { type: "transcript_gap", data: { session_id: session } };
const reads = (sent) => sent().filter((message) => message.action === "load_session").length;
const shown = (sent) => sent().flatMap((message) => (message.shown ? [message.shown] : []));
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** The newest turn with a reply that is being written and holds `text`. */
const writing = (text) => ({ ...lastTurn, rows: [
  ...lastTurn.rows.filter((row) => row.role === "user"),
  { id: "open_reply", role: "assistant", status: "running", content: text,
    blocks: [{ type: "text", text, id: "text:0", index: 0 }] },
] });
const turns = (text) => [...loaded.data.turns.slice(0, -1), writing(text)];
const opened = (text, revision = cursor) => stored.cold.map((frame) => frame === loaded
  ? { ...frame, data: { ...frame.data, turns: turns(text), window: { ...frame.data.window, revision } } } : frame);
const page = (text) => [{ type: "session_history_page", data: {
  id: session, action: "load_session", request_id: null, turns: turns(text), window: { ...loaded.data.window, revision: cursor + 1 },
} }];
const words = (offset, text) => ({ type: "chat_response", data: {
  type: "stream_event", session_id: session, msg_id: "open", row_id: "open_reply", item_id: "text:0", item_index: 0, offset,
  event: { type: "text", text },
} });

test("a connection says what is shown with its first frame, and nothing is said again until that changes", async () => {
  await withOpenChat(stored.cold, async ({ sent }) => {
    assert.deepEqual(shown(sent), [[session]]);
    const at = (test) => sent().findIndex(test);
    assert.ok(at((message) => message.shown) <= at((message) => message.action === "load_session"));
  });
});

test("a running conversation that comes on screen is named at once; leaving it is said after a while", async () => {
  await withOpenChat(stored.cold, async ({ sent }) => {
    const { showConversation } = await import("../../../lib/net/ws/shown-conversations.ts");
    const { useSessionStore } = await import("../../../lib/session-store/index.ts");
    const quiet = showConversation("quiet");
    assert.equal(shown(sent).length, 1);
    useSessionStore.setState((state) => ({ runningTasks: { ...state.runningTasks, quiet: { session_id: "quiet" } } }));
    assert.deepEqual(shown(sent).at(-1), ["quiet", session].sort());
    const again = showConversation("quiet");
    quiet();
    quiet();
    again();
    assert.equal(shown(sent).length, 2);
    await pause(1100);
    assert.deepEqual(shown(sent).slice(2), [[session]]);
  });
});

test("text not sent while hidden comes with one read, and the frames after it join without a gap or a double", async () => {
  await withOpenChat(opened("one "), async ({ deliver, deliverTogether, sent, row, answerNextPage }) => {
    await deliver(words(4, "two "));
    assert.equal(row("open_reply").content, "one two ");
    const asked = reads(sent);
    answerNextPage(page("one two three four "));
    // "three" was not sent. The frame behind the gap overlaps what is read.
    await deliverTogether([gap, words(14, "four "), words(19, "five ")]);
    await deliver(words(14, "four "));
    await deliver(words(19, "five "));
    assert.equal(reads(sent), asked + 1);
    assert.equal(row("open_reply").content, "one two three four five ");
  });
});

test("a gap folds into the read that opens the conversation", async () => {
  await withOpenChat(opened("one "), async ({ deliver, answer, sent, row }) => {
    const { requestSessionLoad } = await import("../../../lib/runtime-bridge/session/session-load.ts");
    const asked = reads(sent);
    requestSessionLoad({ action: "load_session", session_id: session });
    await deliver(gap);
    await deliver(words(14, "four "));
    assert.equal(reads(sent), asked + 1);
    await answer(opened("one two three four ", cursor + 1));
    await deliver(words(14, "four "));
    await deliver(words(19, "five "));
    assert.equal(reads(sent), asked + 1);
    assert.equal(row("open_reply").content, "one two three four five ");
  });
});

test("a gap during a read of older rows is followed by a read of the newest, once", async () => {
  const long = opened("one ").map((frame) => frame.type === "session_loaded"
    ? { ...frame, data: { ...frame.data, window: { ...frame.data.window, before: "earlier" } } } : frame);
  await withOpenChat(long, async ({ deliver, sent, row, answerNextPage }) => {
    const { loadOlderSessionHistory } = await import("../../../lib/runtime-bridge/session/session-history-loader.ts");
    const asked = () => sent().filter((message) => message.action === "load_session");
    const before = asked().length;
    const older = loadOlderSessionHistory(session);
    await deliver(gap);
    await deliver(gap);
    const request = asked().at(-1);
    assert.equal(request.history_before, "earlier");
    assert.equal(asked().length, before + 1);
    answerNextPage(page("one two three four "));
    await deliver({ type: "session_history_page", data: {
      id: session, action: "load_session", request_id: request.request_id, turns: [], window: { ...loaded.data.window, before: null },
    } });
    await older;
    await pause(20);
    await deliver(words(19, "five "));
    assert.equal(asked().length, before + 2);
    assert.equal(row("open_reply").content, "one two three four five ");
  });
});
