/** After a lost connection the first read of a conversation asks for what changed since. */
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader({});
installDom({ pathname: "/s/S" });
globalThis.WebSocket = class { static OPEN = 1; };
globalThis.requestAnimationFrame = undefined;
globalThis.fetch = () => new Promise(() => {});

const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { beginHistoryConnection } = await import("../../../lib/chat/history/session-history.ts");
const { applyTranscriptUpdate } = await import("../../../lib/runtime-bridge/session/transcript-updates.ts");
const { dropHistoryWindow } = await import("../../../lib/runtime-bridge/session/session-history-loader.ts");
const { acceptSessionLoad, disposeSessionLoads, requestSessionLoad } = await import("../../../lib/runtime-bridge/session/session-load.ts");
const { loadSessionData } = await import("../../../lib/runtime-bridge/session/conversations.ts");
const { setSocket } = await import("../../../lib/net/ws/socket.ts");

const SID = "S";
const text = (id, words) => ({ id: `text:${id}`, index: id, type: "text", text: words });
const call = (id, more = {}) => ({ id: `c${id}`, index: id, type: "tool", tool: "bash", tool_call_id: `c${id}`, input: "{}", ...more });
const user = (n) => ({ id: `u${n}`, role: "user", rowKind: "user", content: `question ${n}`, status: "done", timestamp: n });
const reply = (n, more = {}) => ({ id: `u${n}_reply`, role: "assistant", rowKind: "assistant", content: `answer ${n}`,
  blocks: [text(0, `answer ${n}`)], status: "done", timestamp: n, ...more });
const turn = (n, more) => ({ id: `u${n}`, rows: [user(n), reply(n, more)] });
const windowOf = (start, end, more = {}) => ({ head_id: `u${end - 1}_reply`, revision: 10, stamp: "rec:100",
  before: start ? `u${start}` : null, after: null, start, end, total: end, ...more });
const running = { content: "One", blocks: [text(0, "One"), call(1)], tools: [{ id: "c1", tool: "bash", status: "running" }], status: "running" };

const rows = () => (useSessionStore.getState().messageOrder[SID] ?? []).map((id) => useSessionStore.getState().rowsByView[SID][id]);
let socket;
function connect() {
  if (socket) disposeSessionLoads(socket);
  socket = { readyState: 1, sent: [], send(frame) { this.sent.push(JSON.parse(frame)); } };
  beginHistoryConnection();
  setSocket(socket);
}
const loads = () => socket.sent.filter((frame) => frame.action === "load_session");
function read(turns, window, more = {}) {
  requestSessionLoad({ action: "load_session", session_id: SID }, true);
  return answer(turns, window, more);
}
const answer = (turns, window, more = {}) => acceptSessionLoad(socket, { id: SID, request_id: loads().at(-1).request_id,
  active_branch_id: "main", settings: { active_branch_id: "main" }, turns, window, ...more }, loadSessionData);

beforeEach(() => {
  dropHistoryWindow(SID);
  connect();
  assert.equal(read([turn(0), turn(1), turn(2, running)], windowOf(0, 3)), true);
});

afterEach(() => disposeSessionLoads(socket));

test("the read after a lost connection says what is held, and takes only what is new", () => {
  assert.equal("since" in loads()[0], false);
  applyTranscriptUpdate({ session_id: SID, view: SID, previous: 10, revision: 11, stamp: "rec:120", changes: [
    { kind: "item_upsert", turnId: "u2", rowId: "u2_reply", list: "blocks", item: text(2, "two"), index: 2 },
  ] });
  requestSessionLoad({ action: "load_session", session_id: SID }, true);
  assert.equal("since" in loads().at(-1), false, "this connection kept the rows current");
  answer([turn(0), turn(1), turn(2, { ...running, blocks: [...running.blocks, text(2, "two")] })], windowOf(0, 3, { revision: 11, stamp: "rec:120" }));

  const before = rows();
  connect();
  requestSessionLoad({ action: "load_session", session_id: SID });
  assert.deepEqual(loads()[0].since, { stamp: "rec:120", first: "u0", last: "u2",
    replies: { u2_reply: { blocks: 3, last: "text:2", content: 3, thinking: 0, text: 3 } } });

  const { blocks: _blocks, content: _content, tools: _tools, ...around } = reply(2, running);
  assert.equal(answer([
    { id: "u2", rows: [{ id: "u2", same: true }, { ...around, content: "", blocks: [{ ...text(2, " more") }, call(3)], tools: [{ id: "c3", tool: "bash", status: "running" }],
      kept: { blocks: 2, tools: 1, text: 3, content: 3, thinking: 0,
        changed: [{ index: 1, block: call(1, { result: "ok" }), toolIndex: 0, tool: { id: "c1", tool: "bash", status: "done" } }] } }] },
    turn(3),
  ], windowOf(2, 4, { revision: 3, stamp: "rec:200", joins: true })), true);

  const after = rows();
  assert.deepEqual(after.map((row) => row.id), ["u0", "u0_reply", "u1", "u1_reply", "u2", "u2_reply", "u3", "u3_reply"]);
  for (let at = 0; at < 4; at += 1) assert.equal(after[at], before[at], "an earlier row is not touched");
  assert.equal(after[4].content, "question 2");
  assert.deepEqual(after[5].blocks.map((block) => block.text ?? block.result ?? ""), ["One", "ok", "two more", ""]);
  assert.deepEqual(after[5].tools.map((tool) => tool.status), ["done", "running"]);

  connect();
  requestSessionLoad({ action: "load_session", session_id: SID });
  const { stamp, first, last } = loads()[0].since;
  assert.deepEqual([stamp, first, last], ["rec:200", "u0", "u3"]);
});

for (const [name, turns, more] of [
  ["names a row that is not held", [{ id: "u9", rows: [{ id: "u9", same: true }] }], {}],
  ["is of another branch", [{ id: "u2", rows: [{ id: "u2", same: true }, reply(2)] }], { active_branch_id: "other" }],
]) {
  test(`an answer that ${name} changes nothing and is followed by one whole read`, () => {
    const before = rows();
    connect();
    requestSessionLoad({ action: "load_session", session_id: SID });
    assert.ok(loads()[0].since);
    assert.equal(answer(turns, windowOf(2, 3, { revision: 4 }), more), false);
    assert.deepEqual(rows(), before);
    assert.equal(useSessionStore.getState().transcriptReadStatus[SID], "loading");
    assert.equal(loads().length, 2);
    assert.equal("since" in loads()[1], false);
    assert.equal(answer([turn(0), turn(1), turn(2)], windowOf(0, 3, { revision: 5 }), more), true);
    assert.equal(rows().at(-1).status, "done");
    assert.equal(useSessionStore.getState().transcriptReadStatus[SID], "ready");
  });
}

const turns = (from, to) => Array.from({ length: to - from }, (_, at) => turn(from + at));
const comeBack = () => { connect(); requestSessionLoad({ action: "load_session", session_id: SID }); return loads()[0].since; };
const update = (revision, changes) => applyTranscriptUpdate({ session_id: SID, view: SID, previous: revision - 1, revision, stamp: `rec:${revision}00`, changes });

test("a first read instead of what changed replaces the older turns, which it says nothing of", () => {
  read(turns(0, 30), windowOf(0, 30));
  assert.ok(comeBack());
  answer(turns(24, 30), windowOf(24, 30, { revision: 3, stamp: "rec:500" }));
  assert.equal(rows()[0].id, "u24");
  assert.equal(comeBack().first, "u24");
  // On one connection every change of the older turns has come: they stay.
  answer(turns(23, 30), windowOf(23, 30, { revision: 4 }));
  read(turns(24, 30), windowOf(24, 30, { revision: 5 }));
  assert.equal(rows()[0].id, "u23");
});

test("a change that was not taken in is asked for again after the connection is lost", () => {
  update(11, [{ kind: "item_upsert", turnId: "u2", rowId: "u2_reply", list: "blocks", item: call(3), index: 3 }]);
  assert.equal(rows().at(-1).blocks.length, 2, "one before it is missing");
  update(12, []);
  assert.equal(comeBack().stamp, "rec:100");
  answer([turn(2)], windowOf(2, 3, { revision: 3, stamp: "rec:1300", joins: true }));
  assert.deepEqual([rows()[0].id, comeBack().stamp], ["u0", "rec:1300"]);
});

test("coming back many times does not let go of older turns", () => {
  for (let last = 3; last < 20; last += 1) {
    comeBack();
    answer([{ id: `u${last - 1}`, rows: turn(last - 1).rows.map(({ id }) => ({ id, same: true })) }, turn(last)],
      windowOf(last - 1, last + 1, { revision: last, stamp: `rec:${last}000`, joins: true }));
  }
  assert.deepEqual([rows()[0].id, rows().length], ["u0", 40]);
});

test("a view that does not hold the newest turns reads them whole", () => {
  read([turn(0), turn(1)], windowOf(0, 2, { after: "u1", total: 9 }));
  connect();
  requestSessionLoad({ action: "load_session", session_id: SID });
  assert.equal("since" in loads()[0], false);
});
