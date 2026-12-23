// Rows live per view. A conversation and a sub-agent's transcript can hold the
// same id as two rows; numbered updates and job text frames reach only the
// views that hold the row.
import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

installLoader();
installDom({ pathname: "/s/main" });
globalThis.WebSocket ??= { OPEN: 1 };
globalThis.requestAnimationFrame = undefined;
const { selectRow, selectViewRows, useSessionStore } = await import("../../lib/session-store/index.ts");
const { applyChatWsMessage } = await import("../../lib/net/ws/chat-stream.ts");
const { flushTextFrames, onTextFrameGap, queueTextFrame } = await import("../../lib/net/ws/text-frames.ts");
const { subAgentChatKey } = await import("../../lib/chat/transcript/sub-agent-transcripts.ts");
const { transcriptRows } = await import("../_support/transcript-rows.mjs");

const MAIN = "main";
const SUB = subAgentChatKey(MAIN, "j_a");
const row = (id, content, fields = {}) => ({ id, role: "assistant", rowKind: "assistant", content, status: "done", timestamp: 1, ...fields });
const store = () => useSessionStore.getState();
const rows = transcriptRows(useSessionStore, selectRow);
const held = (view, id) => rows.readRow(view, id);

beforeEach(() => {
  useSessionStore.setState({ rowsByView: {}, overlaysByView: {}, messageOrder: {}, executionUpdateOrders: {} });
});
afterEach(() => { mock.restoreAll(); });

test("the same id in the main and sub-agent views stays two rows", () => {
  rows.putRow(MAIN, row("x", "main copy"));
  rows.putRow(SUB, row("x", "agent copy"));
  assert.equal(held(MAIN, "x").content, "main copy");
  assert.equal(held(SUB, "x").content, "agent copy");

  rows.patchRow(SUB, "x", { content: "agent edit" });
  assert.equal(held(MAIN, "x").content, "main copy");
  assert.equal(held(SUB, "x").content, "agent edit");
  rows.patchRow(MAIN, "x", { content: "main edit" });
  assert.equal(held(SUB, "x").content, "agent edit");
});

test("a read of one view leaves the other's row in place", () => {
  rows.putRows(SUB, [row("x", "agent copy"), row("y", "agent other")]);
  rows.putRow(MAIN, row("x", "main copy"));
  rows.replaceRows(MAIN, [row("z", "main moved on")]);
  assert.deepEqual(store().messageOrder[SUB], ["x", "y"]);
  assert.equal(held(SUB, "x").content, "agent copy");
  assert.equal(held(MAIN, "x"), undefined);
});

test("a local change naming a view that does not hold its row falls back to the one view that does", () => {
  rows.putRow(SUB, row("only", "agent"));
  store().applyLocalChange(MAIN, { kind: "local_patch", rowId: "only", fields: { content: "patched" } });
  assert.equal(held(SUB, "only").content, "patched");
  assert.equal(held(MAIN, "only"), undefined);
});

test("with more than one holder, a local change naming neither writes nothing and logs", () => {
  const error = mock.method(console, "error", () => {});
  rows.putRow(MAIN, row("x", "main"));
  rows.putRow(SUB, row("x", "agent"));
  store().applyLocalChange("elsewhere", { kind: "local_patch", rowId: "x", fields: { content: "lost" } });
  assert.equal(held(MAIN, "x").content, "main");
  assert.equal(held(SUB, "x").content, "agent");
  assert.equal(error.mock.callCount(), 1);
});

test("a local change for a row no view holds changes nothing", () => {
  store().applyLocalChange(MAIN, { kind: "local_patch", rowId: "ghost", fields: { content: "x" } });
  assert.equal(store().rowsByView[MAIN], undefined);
});

test("removing a conversation drops its views and keeps another conversation's rows", () => {
  store().upsertConversation({ id: MAIN, title: "x" });
  rows.putRow(MAIN, row("x", "main"));
  rows.putRow(SUB, row("j", "agent"));
  rows.putRow("other", row("x", "other copy"));
  store().removeConversation(MAIN);
  assert.equal(store().rowsByView[MAIN], undefined);
  assert.equal(store().rowsByView[SUB], undefined);
  assert.equal(held("other", "x").content, "other copy");
});

/** Every map of the store keyed by a conversation or by a transcript view. */
const SESSION_MAPS = ["composerDrafts", "composerSettingsBySession", "pendingProjectsByChat", "additionalWorkingDirsBySession",
  "agentSettingsBySession", "boundAgentBySession", "runningTasks", "trees", "tokens", "contextWindow", "heads",
  "transcriptReadStatus", "messageOrder", "rowsByView", "overlaysByView", "heldFramesByView", "stepExpansion"];

for (const [path, remove] of [
  ["one by one", (ids) => ids.forEach((id) => store().removeConversation(id))],
  ["together", (ids) => store().batchRemoveConversations(ids)],
]) {
  test(`removing conversations ${path} leaves nothing of theirs, listed or not`, async () => {
    const { useAppActivity } = await import("../../lib/chat/run/app-activity.ts");
    const { useOtherBranchRuns } = await import("../../lib/chat/run/other-branch-runs.ts");
    const { readSessionDraftState } = await import("../../lib/chat/send/session-draft-persistence.ts");
    const all = ["gone", "unlisted", "kept"];
    for (const id of ["gone", "kept"]) store().upsertConversation({ id, title: id });
    const seeded = Object.fromEntries(SESSION_MAPS.map((field) => [field, Object.fromEntries(all.map((id) => [id, {}]))]));
    Object.assign(seeded, {
      messageOrder: Object.fromEntries([...all, subAgentChatKey("gone", "j")].map((id) => [id, [`${id}:row`]])),
      executionUpdateOrders: Object.fromEntries(all.map((id) => [`e-${id}`, { sessionId: id, messageIds: [] }])),
      pendingDecisions: all.map((id) => ({ id: `w-${id}`, sessionId: id })),
      currentSessionId: "gone", activeChatKey: "gone",
    });
    useSessionStore.setState(seeded);
    for (const id of all) useAppActivity.getState().set(id, { state: "tool" });
    useOtherBranchRuns.setState({ runs: Object.fromEntries(all.map((id) => [id, {}])), applied: Object.fromEntries(all.map((id) => [id, { frames: {} }])) });
    const membership = store().membershipVersion;
    let writes = 0;
    const stop = [useSessionStore, useAppActivity, useOtherBranchRuns].map((s) => s.subscribe(() => { writes += 1; }));

    remove(["gone", "unlisted"]);
    if (path === "together") assert.equal(writes, 3, "one write in each store, however many go");

    for (const field of SESSION_MAPS) assert.deepEqual(Object.keys(store()[field]), ["kept"], field);
    assert.deepEqual(Object.keys(store().executionUpdateOrders), ["e-kept"]);
    assert.deepEqual(store().pendingDecisions.map((d) => d.sessionId), ["kept"]);
    assert.deepEqual([store().currentSessionId, store().activeChatKey], [null, null]);
    assert.equal(store().membershipVersion, membership + 1);
    assert.deepEqual(Object.keys(useAppActivity.getState().bySession), ["kept"]);
    assert.deepEqual(Object.keys(useOtherBranchRuns.getState().runs), ["kept"]);
    assert.deepEqual(Object.keys(useOtherBranchRuns.getState().applied), ["kept"]);
    const saved = readSessionDraftState();
    assert.deepEqual([saved.composerDrafts, saved.composerSettingsBySession, saved.pendingProjectsByChat].map(Object.keys),
      [["kept"], ["kept"], ["kept"]]);

    writes = 0;
    remove(["gone", "unlisted"]);
    assert.equal(writes, 0, "removing them again changes nothing");
    stop.forEach((off) => off());
    store().removeConversation("kept");
  });
}

test("a selector for an empty view or id reads nothing and has a stable empty map", () => {
  assert.equal(selectRow(null, "x")(store()), undefined);
  assert.equal(selectRow(MAIN, undefined)(store()), undefined);
  assert.equal(selectViewRows("none")(store()), selectViewRows(null)(store()));
});

const jobText = (offset, text) => applyChatWsMessage({ type: "chat_response", data: {
  session_id: MAIN, msg_id: "j_a_user", job_id: "j_a", type: "stream_event", row_id: "j_a_user_reply",
  item_id: "j_a_user_reply_b0", item_index: 0, offset, event: { type: "text", text },
} });

test("job text reaches every view holding the reply, and its end writes no row", () => {
  rows.putRow(MAIN, row("j_a_user_reply", "", { status: "running", blocks: [] }));
  rows.putRow(SUB, row("j_a_user_reply", "", { status: "running", blocks: [] }));
  jobText(0, "agent ");
  jobText(6, "text");
  flushTextFrames();
  assert.equal(held(MAIN, "j_a_user_reply").content, "agent text");
  assert.equal(held(SUB, "j_a_user_reply").content, "agent text");
  useSessionStore.setState({ currentSessionId: MAIN });
  applyChatWsMessage({ type: "chat_response", data: { session_id: MAIN, msg_id: "j_a_user", job_id: "j_a", type: "result", content: "agent text" } });
  assert.equal(held(MAIN, "j_a_user_reply").status, "running");
  assert.equal(held(MAIN, "j_a_user_reply").autoPreviewFiles, undefined);
});

test("a conversation on another branch gets no row from a job", () => {
  rows.putRows(MAIN, [{ id: "j_a_user", role: "user", rowKind: "user", content: "on this branch", status: "done", timestamp: 1 }, row("other", "elsewhere")]);
  jobText(0, "agent text");
  flushTextFrames();
  applyChatWsMessage({ type: "chat_response", data: { session_id: MAIN, msg_id: "j_a_user", job_id: "j_a", type: "result", content: "agent text" } });
  assert.equal(held(MAIN, "j_a_user_reply"), undefined);
  assert.deepEqual(store().messageOrder[MAIN], ["j_a_user", "other"]);
  assert.equal(store().messageOrder[SUB], undefined);
});

for (const action of ["closed", "reloaded"]) {
  test(`a second holder ${action} while the first receives text cannot receive the old batch`, t => {
    const id = "j_a_user_reply";
    const running = () => row(id, "", { status: "running", blocks: [] });
    store().upsertConversation({ id: MAIN, title: "original" });
    rows.putRow(MAIN, running());
    rows.putRow(SUB, running());
    let changed = false;
    const unsubscribe = useSessionStore.subscribe(() => {
      if (changed || held(MAIN, id)?.content !== "old") return;
      changed = true;
      if (action === "closed") store().removeConversation(MAIN);
      else rows.replaceRows(SUB, [running()]);
    });
    t.after(unsubscribe);
    jobText(0, "old");
    assert.ok(changed, "the main view published its text first");
    if (action === "closed") {
      assert.equal(held(MAIN, id), undefined);
      assert.equal(held(SUB, id), undefined);
    } else {
      assert.equal(held(MAIN, id).content, "old");
      assert.equal(held(SUB, id).content, "");
      jobText(0, "new");
      assert.equal(held(SUB, id).content, "new", "the new holder still accepts later batches");
    }
  });
}

function deferText(t) {
  const previous = globalThis.requestAnimationFrame;
  globalThis.requestAnimationFrame = () => 1;
  t.after(() => { globalThis.requestAnimationFrame = previous; });
}

test("a mixed batch commits interleaved rows in order and skips views opened mid-delivery", t => {
  deferText(t);
  const a = "j_a_user_reply";
  const b = "other_reply";
  const reply = id => row(id, "", { status: "running", blocks: [] });
  rows.putRows(MAIN, [reply(a), reply(b)]);
  rows.putRow(SUB, reply(b));
  const off = useSessionStore.subscribe(() => {
    if (held(MAIN, a)?.content === "AB" && !held("late", b)) rows.putRow("late", reply(b));
  });
  t.after(off);
  const other = (offset, text) => applyChatWsMessage({ type: "chat_response", data: {
    session_id: MAIN, msg_id: "other", type: "stream_event", row_id: b,
    item_id: "text:0", item_index: 0, offset, event: { type: "text", text },
  } });
  jobText(0, "A");
  other(0, "one");
  jobText(1, "B");
  other(3, " two");
  assert.equal(held(MAIN, a).content, "");
  flushTextFrames();
  assert.equal(held(MAIN, a).content, "AB");
  assert.equal(held(MAIN, b).content, "one two");
  assert.equal(held(SUB, b).content, "one two");
  assert.equal(held("late", b).content, "");
});

test("a batch repairs each current view once and leaves a replacement read alone", t => {
  deferText(t);
  const replies = () => ["x", "y"].map(id => row(id, "", { status: "running", blocks: [] }));
  rows.putRows(MAIN, replies());
  rows.putRows(SUB, replies());
  const repairs = [];
  onTextFrameGap(view => repairs.push(view));
  t.after(() => onTextFrameGap(() => {}));
  let replaced = false;
  const off = useSessionStore.subscribe(() => {
    if (replaced || held(MAIN, "y")?.content !== "Y") return;
    replaced = true;
    rows.replaceRows(SUB, replies());
  });
  t.after(off);
  for (const [rowId, offset, text] of [["x", 3, "gap"], ["y", 2, "gap"], ["y", 0, "Y"]]) {
    queueTextFrame({ rowId, itemId: "text:0", itemIndex: 0, type: "text", offset, text });
  }
  flushTextFrames();
  assert.ok(replaced);
  assert.deepEqual(repairs, [MAIN]);
});
