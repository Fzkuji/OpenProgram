/**
 * Defense-in-depth self-healing tests for orphaned stream deltas, unsettled
 * terminal frames, failed-view gap recovery, and external_transcript_changed
 * deduplication.
 */
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader({});
installDom({ pathname: "/s/S" });
globalThis.WebSocket = class { static OPEN = 1; };
globalThis.requestAnimationFrame = undefined;

const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { acceptRunFrame } = await import("../../../lib/chat/decisions/run-seq.ts");
const { staleHistoryRead, useSessionHistory } = await import("../../../lib/chat/history/session-history.ts");
const { applyChatWsMessage, clearSessionByMsgId } = await import("../../../lib/net/ws/chat-stream.ts");
const { clearPendingTextRepairs, flushTextFrames, onTextFrameGap } = await import("../../../lib/net/ws/text-frames.ts");
const { applyFirstRead, applyTranscriptUpdate, repairSessionViews } = await import("../../../lib/runtime-bridge/session/transcript-updates.ts");
const { transcriptFrames } = await import("../../../lib/net/ws/frames/transcripts.ts");
const { setSocket } = await import("../../../lib/net/ws/socket.ts");

const SID = "S";
const window0 = { head_id: "u0", revision: 10, before: null, after: null, start: 0, total: 1 };
const user0 = { id: "u0", role: "user", content: "first", status: "done", timestamp: 1 };
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let sent = [];
let gaps = [];

function fakeSocket() {
  return {
    readyState: WebSocket.OPEN,
    addEventListener() {},
    removeEventListener() {},
    send(payload) {
      sent.push(JSON.parse(payload));
    },
  };
}

beforeEach(() => {
  sent = [];
  gaps = [];
  clearSessionByMsgId();
  clearPendingTextRepairs();
  useSessionStore.getState().removeConversation(SID);
  useSessionStore.setState({ currentSessionId: SID, transcriptReadStatus: {} });
  useSessionHistory.setState({ pages: {} });
  setSocket(fakeSocket());
  onTextFrameGap((view) => gaps.push(view));
  applyFirstRead(SID, { turns: [{ id: "u0", rows: [user0] }], window: window0 });
});

afterEach(() => {
  clearSessionByMsgId();
  clearPendingTextRepairs();
  onTextFrameGap(() => {});
});

test("orphaned stream_event text on an open latest view triggers one gap repair after grace", async () => {
  applyChatWsMessage({
    type: "chat_response",
    data: {
      type: "stream_event", session_id: SID, msg_id: "u1", row_id: "u1_reply",
      item_id: "text:0", item_index: 0, offset: 0,
      event: { type: "text", text: "hello" },
    },
  });
  flushTextFrames();
  assert.deepEqual(gaps, []);
  await pause(1350);
  assert.deepEqual(gaps, [SID]);
});

test("orphaned stream_event cancels repair when row arrives within grace period", async () => {
  applyChatWsMessage({
    type: "chat_response",
    data: {
      type: "stream_event", session_id: SID, msg_id: "u1", row_id: "u1_reply",
      item_id: "text:0", item_index: 0, offset: 0,
      event: { type: "text", text: "hello" },
    },
  });
  flushTextFrames();

  applyTranscriptUpdate({
    session_id: SID, view: SID, previous: 10, revision: 11, stamp: "s11",
    changes: [{
      kind: "turn_upsert", afterTurnId: "u0",
      turn: {
        id: "u1",
        rows: [
          { id: "u1", role: "user", content: "q", status: "done", timestamp: 2 },
          { id: "u1_reply", role: "assistant", content: "", status: "running", timestamp: 3 },
        ],
      },
    }],
  });
  applyChatWsMessage({
    type: "chat_response",
    data: {
      type: "stream_event", session_id: SID, msg_id: "u1", row_id: "u1_reply",
      item_id: "text:0", item_index: 0, offset: 0,
      event: { type: "text", text: "hello" },
    },
  });
  flushTextFrames();
  await pause(1350);
  assert.deepEqual(gaps, []);
});

test("orphaned stream_event is ignored when viewing older history (after != null)", async () => {
  useSessionHistory.setState((state) => ({
    pages: { ...state.pages, [SID]: { ...state.pages[SID], after: "u5" } },
  }));
  applyChatWsMessage({
    type: "chat_response",
    data: {
      type: "stream_event", session_id: SID, msg_id: "u9", row_id: "u9_reply",
      item_id: "text:0", item_index: 0, offset: 0,
      event: { type: "text", text: "hello" },
    },
  });
  flushTextFrames();
  await pause(1350);
  assert.deepEqual(gaps, []);
});

test("terminal chat_response with missing row triggers repair read after grace", async () => {
  applyChatWsMessage({
    type: "chat_response",
    data: { type: "result", session_id: SID, msg_id: "u1", row_id: "u1_reply" },
  });
  assert.equal(sent.filter((m) => m.action === "load_session").length, 0);
  await pause(1650);
  const loads = sent.filter((m) => m.action === "load_session" && m.session_id === SID);
  assert.equal(loads.length, 1);
});

test("repairSessionViews reloads a shown session whose initial read failed", () => {
  useSessionHistory.setState({ pages: {} });
  useSessionStore.setState({ currentSessionId: SID, transcriptReadStatus: { [SID]: "error" } });
  repairSessionViews(SID);
  const loads = sent.filter((m) => m.action === "load_session" && m.session_id === SID);
  assert.equal(loads.length, 1);
});

test("external_transcript_changed skips reload after recent transcript_update", async () => {
  const conn = { socket: fakeSocket(), current: () => true, conversationAnswered: () => {} };
  setSocket(conn.socket);
  applyTranscriptUpdate({
    session_id: SID, view: SID, previous: 10, revision: 11, stamp: "s11",
    changes: [],
  });
  transcriptFrames.external_transcript_changed({ type: "external_transcript_changed", data: { session_id: SID } }, conn);
  await pause(200);
  assert.equal(sent.filter((m) => m.action === "load_session").length, 0);
});

test("transcript_gap with reset accepts restarted remote Worker revision and run_seq", () => {
  applyFirstRead(SID, {
    turns: [{ id: "u0", rows: [user0] }],
    window: { ...window0, revision: 420 },
  });
  assert.equal(acceptRunFrame(SID, 150), true);
  assert.equal(staleHistoryRead(SID, { revision: 1 }), true);
  assert.equal(acceptRunFrame(SID, 1), false);

  const conn = { socket: fakeSocket(), current: () => true, conversationAnswered: () => {} };
  setSocket(conn.socket);
  transcriptFrames.transcript_gap({ type: "transcript_gap", data: { session_id: SID, reset: true } }, conn);

  const loads = sent.filter((m) => m.action === "load_session" && m.session_id === SID);
  assert.equal(loads.length, 1);
  assert.equal(loads[0].history_latest, undefined);
  assert.equal(staleHistoryRead(SID, { revision: 1 }), false);
  assert.equal(acceptRunFrame(SID, 1), true);
});
