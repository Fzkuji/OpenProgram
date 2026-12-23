/** Replies the server sends in `history_fragment` frames reach the request
 *  that asked for them, through the production socket hook. */
import assert from "node:assert/strict";
import { test } from "node:test";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { loadRecordings, withOpenChat } from "../../_support/transcript-replay.mjs";
import { render } from "../../_support/dom.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const stored = loadRecordings(join(here, "recordings")).find((recording) => recording.name === "sync_sub_agent");
const session = stored.session_id;
const loaded = stored.cold.find((frame) => frame.type === "session_loaded");
const lastTurn = loaded.data.turns.at(-1);
const replyId = lastTurn.rows.findLast((row) => row.role === "assistant").id;
const cursor = loaded.data.window.revision;
const large = "x".repeat(200 * 1024);

let transfers = 0;
/** The frames openprogram/interfaces/server/ws_delivery.py sends for a large reply. */
function fragments(frame, size = 16 * 1024) {
  const text = JSON.stringify(frame);
  const id = `transfer-${++transfers}`;
  return Array.from({ length: Math.ceil(text.length / size) }, (_, index) => ({
    type: "history_fragment",
    data: { id, index, text: text.slice(index * size, (index + 1) * size), final: (index + 1) * size >= text.length },
  }));
}
/** The answer, or "unanswered": a missing one would wait for the request's own deadline. */
const soon = (promise) => Promise.race([promise, new Promise((resolve) => setTimeout(resolve, 500, "unanswered"))]);
const asked = (sent, action) => sent().findLast((message) => message.action === action);

test("a page over the fragment size lands, and the updates behind it apply on top of it", async () => {
  await withOpenChat(stored.cold, async ({ deliverTogether, row, sent }) => {
    const { loadSessionHistoryWindow } = await import("../../../lib/runtime-bridge/session/session-history-loader.ts");
    const load = loadSessionHistoryWindow(session, "latest");
    const { request_id } = asked(sent, "load_session");
    const turns = loaded.data.turns.map((turn) => turn !== lastTurn ? turn : {
      ...turn, rows: turn.rows.map((item) => item.id === replyId ? { ...item, content: large } : item),
    });
    const parts = fragments({ type: "session_history_page", data: {
      id: session, action: "load_session", request_id, turns, window: { ...loaded.data.window, revision: cursor + 5 },
    } });
    assert.ok(parts.length > 1);
    // The update arrives while the page is still being sent.
    const update = { type: "transcript_update", data: { session_id: session, view: session, previous: cursor + 5, revision: cursor + 6,
      changes: [{ kind: "row_patch", turnId: lastTurn.id, rowId: replyId, fields: { content: "newer" } }] } };
    await deliverTogether([...parts.slice(0, -1), update, parts.at(-1)]);
    assert.equal(await soon(load), true);
    await new Promise((resolve) => setTimeout(resolve, 50));
    assert.equal(row(replyId).content, "newer", "the page does not overwrite the update that followed it");
    assert.equal(sent().filter((message) => message.action === "load_session").length, 2, "nothing is read again");
  });
});

test("a small reply does not wait for a transfer in progress, and giving up on a request leaves the transfer whole", async () => {
  await withOpenChat(stored.cold, async ({ deliverTogether, sent }) => {
    const { wsRequest, wsListen } = await import("../../../lib/net/ws/ws-request.ts");
    const abort = new AbortController();
    const heard = [];
    const stop = wsListen("sub_agent_transcript", (data) => heard.push(data));
    const dropped = wsRequest("load_sub_agent_transcript", {}, "sub_agent_transcript", { requestId: true, signal: abort.signal });
    const { request_id } = asked(sent, "load_sub_agent_transcript");
    const parts = fragments({ type: "sub_agent_transcript", data: { action: "load_sub_agent_transcript", request_id, large } });
    await deliverTogether(parts.slice(0, 2));
    const small = wsRequest("review_scope", {}, "review_scope_result");
    await deliverTogether([{ type: "review_scope_result", data: { action: "review_scope", request_id: asked(sent, "review_scope").request_id, ok: 1 } }]);
    assert.equal((await soon(small)).ok, 1);
    abort.abort();
    assert.equal(await dropped, null);
    await deliverTogether(parts.slice(2));
    assert.equal(heard[0]?.large, large);
    stop();
  });
});

test("a large sub-agent transcript and a large tool output reach their readers", async () => {
  await withOpenChat(stored.cold, async ({ deliverTogether, sent }) => {
    const { readSubAgentTranscript, subAgentChatKey } = await import("../../../lib/chat/transcript/sub-agent-transcripts.ts");
    const { fetchFullToolOutput } = await import("../../../lib/net/tool-output.ts");
    const read = readSubAgentTranscript(session, "agent", { headId: "head" });
    await deliverTogether(fragments({ type: "sub_agent_transcript", data: {
      session_id: session, action: "load_sub_agent_transcript", request_id: asked(sent, "load_sub_agent_transcript").request_id,
      view: subAgentChatKey(session, "agent"),
      turns: [{ id: "big", rows: [{ id: "big", role: "assistant", rowKind: "assistant", content: large, status: "done" }] }],
      window: { ...loaded.data.window, head_id: "big" },
    } }));
    assert.equal((await soon(read)).tip, "big");
    const output = fetchFullToolOutput(session, "row", "node");
    const { action: _action, ...echo } = asked(sent, "get_full_tool_output");
    await deliverTogether(fragments({ type: "full_tool_output", data: { ...echo, result: large } }));
    assert.equal((await soon(output)).result, large);
  });
});

test("a broadcast of the same type during a transfer does not answer the request", async () => {
  await withOpenChat(stored.cold, async ({ deliverTogether, sent }) => {
    const { wsRequest } = await import("../../../lib/net/ws/ws-request.ts");
    let answers = 0;
    const reply = wsRequest("list_branches", {}, "branches_list", { requestId: true }).then((data) => { answers += 1; return data; });
    const { request_id } = asked(sent, "list_branches");
    const parts = fragments({ type: "branches_list", data: { action: "list_branches", request_id, branches: [], large } });
    await deliverTogether([...parts.slice(0, -1), { type: "branches_list", data: { branches: [] } }]);
    assert.equal(answers, 0, "a broadcast carries no request_id");
    await deliverTogether(parts.slice(-1));
    assert.equal((await soon(reply)).large, large);
  });
});

test("a disconnect in the middle of a transfer ends the request, and the next connection starts clean", async () => {
  await withOpenChat(stored.cold, async ({ deliverTogether, sent }) => {
    const { wsRequest, wsDispatcherAttached } = await import("../../../lib/net/ws/ws-request.ts");
    const { getSocket } = await import("../../../lib/runtime-bridge/state.ts");
    const ask = () => wsRequest("get_full_tool_output", {}, "full_tool_output", { requestId: true });
    const reply = (request_id) => fragments({ type: "full_tool_output", data: { action: "get_full_tool_output", request_id, large } });
    const first = getSocket();
    const cut = ask();
    const parts = reply(asked(sent, "get_full_tool_output").request_id);
    await deliverTogether(parts.slice(0, -1));
    first.close();
    assert.equal(await soon(cut), null);
    assert.equal(wsDispatcherAttached(first), false);

    window.dispatchEvent(new window.Event("op:ws-reconnect-now"));
    for (let turn = 0; [first, undefined, null].includes(getSocket()) && turn < 50; turn += 1) await new Promise((resolve) => setTimeout(resolve, 10));
    const next = getSocket();
    assert.ok(next && next !== first);
    const receive = (frame) => {
      const event = { data: JSON.stringify(frame) };
      next.onmessage(event);
      for (const listener of [...next.listeners.message]) listener(event);
    };
    const heard = [];
    const onFrame = (event) => heard.push(event.detail.type);
    window.addEventListener("op:ws-message", onFrame);
    try {
      receive({ type: "probe_frame", data: {} });
      assert.deepEqual(heard, ["probe_frame"], "nothing of the cut transfer holds later frames back");
      let requestId;
      const send = next.send;
      next.send = (raw) => { requestId = JSON.parse(raw).request_id ?? requestId; };
      const again = ask();
      next.send = send;
      for (const part of reply(requestId)) receive(part);
      assert.equal((await soon(again)).large, large);
    } finally {
      window.removeEventListener("op:ws-message", onFrame);
      next.onclose = null;
    }
  });
});

test("page reads that keep failing wait longer each time; an answered one starts over", async () => {
  await withOpenChat(stored.cold, async () => {
    const { TranscriptReadStatus } = await import("../../../components/chat/messages/list/transcript-read-status.tsx");
    const { updateSessionHistory, useSessionHistory } = await import("../../../lib/chat/history/session-history.ts");
    const { act } = await import("react");
    const generation = useSessionHistory.getState().pages[session].generation;
    const page = (patch) => act(async () => { updateSessionHistory(session, generation, patch); });
    const realTimeout = globalThis.setTimeout;
    const warn = console.warn;
    const delays = [];
    console.warn = () => {};
    const view = await render(createElement(TranscriptReadStatus, { sessionId: session }));
    let retry;
    globalThis.setTimeout = (callback, delay, ...rest) => {
      if (delay >= 1000 && delay <= 30_000 && String(callback).includes("failures")) {
        delays.push(delay);
        retry = callback;
        return 0;
      }
      return realTimeout(callback, delay, ...rest);
    };
    const { setSocket, getSocket } = await import("../../../lib/runtime-bridge/state.ts");
    const socket = getSocket();
    try {
      for (let failure = 0; failure < 3; failure += 1) {
        await page({ loading: true, error: false });
        await page({ loading: false, error: true });
        // The retry itself is refused here; the next pass is the read it starts.
        setSocket(null);
        await act(async () => { const due = retry; retry = undefined; due(); });
        delays.pop();
      }
      assert.deepEqual(delays, [1000, 2000, 4000]);
      await page({ loading: true, error: false });
      await page({ loading: false, error: false });
      await page({ loading: false, error: true });
      assert.equal(delays.at(-1), 1000);
    } finally {
      globalThis.setTimeout = realTimeout;
      console.warn = warn;
      setSocket(socket);
      await view.unmount();
    }
  });
});
