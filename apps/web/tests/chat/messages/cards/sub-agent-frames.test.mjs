/**
 * A sub-agent (a Job in the same session) streams frames stamped with
 * job_id. They build that agent's own transcript for the turn's
 * Sub-agents card and never touch the conversation's rows or bookkeeping.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });

const { useSessionStore, selectRow } = await import("../../../../lib/session-store/index.ts");
const { transcriptRows } = await import("../../../_support/transcript-rows.mjs");
const rows = transcriptRows(useSessionStore, selectRow);

const { applyChatWsMessage } = await import("../../../../lib/net/ws/chat-stream.ts");
const { agentJobFor, noteJobStatus, ownsSubAgentChatKey, promptBody, releaseSubAgentTranscripts, subAgentChatKey } = await import(
  "../../../../lib/chat/transcript/sub-agent-transcripts.ts"
);
const { setPendingUserText, getPendingUserText, clearPendingUserText } = await import(
  "../../../../lib/chat/send/pending-user-text.ts"
);

const SID = "s_sub";
const frame = (data) => applyChatWsMessage({ type: "chat_response", data: { session_id: SID, ...data } });

test("a removed session releases its Jobs' continuations, other sessions keep theirs", () => {
  noteJobStatus({ job_id: "rel_b", session_id: "rel_s1", status: "queued", parent_msg_id: "rel_a_user_reply", continues_job_id: "rel_a" });
  noteJobStatus({ job_id: "rel_d", session_id: "rel_s2", status: "queued", parent_msg_id: "rel_c_user_reply", continues_job_id: "rel_c" });
  assert.equal(agentJobFor("rel_b"), "rel_a");
  releaseSubAgentTranscripts("rel_s1");
  assert.equal(agentJobFor("rel_b"), "rel_b");
  assert.equal(agentJobFor("rel_d"), "rel_c");
  assert.equal(ownsSubAgentChatKey("rel_s1", subAgentChatKey("rel_s1", "rel_a")), true);
  assert.equal(ownsSubAgentChatKey("rel_s1", subAgentChatKey("rel_s10", "rel_a")), false);
});

test("removing a conversation drops its sub-agent transcripts, not another's", () => {
  const store = useSessionStore.getState();
  store.upsertConversation({ id: "rm_s", title: "x" });
  rows.putRows("rm_s", [{ id: "rm_u", role: "user", content: "a", status: "done" }]);
  rows.putRows(subAgentChatKey("rm_s", "j1"), [{ id: "rm_j1", role: "user", content: "b", status: "done" }]);
  rows.putRows(subAgentChatKey("rm_s0", "j1"), [{ id: "rm_other", role: "user", content: "c", status: "done" }]);
  store.removeConversation("rm_s");
  const s = useSessionStore.getState();
  assert.equal(s.messageOrder[subAgentChatKey("rm_s", "j1")], undefined);
  assert.equal(rows.readRow(subAgentChatKey("rm_s", "j1"), "rm_j1"), undefined);
  assert.deepEqual(s.messageOrder[subAgentChatKey("rm_s0", "j1")], ["rm_other"]);
});

const { createElement, Profiler } = await import("react");
const { AgentBranchBanner } = await import("../../../../components/chat/messages/cards/agent-branch-banner.tsx");
const { SpawnedFromCard } = await import("../../../../components/chat/messages/cards/spawned-from-card.tsx");
const { TranscriptScopeContext } = await import("../../../../components/chat/messages/list/transcript-view-scope.tsx");
const { loadSessionData } = await import("../../../../lib/runtime-bridge/session/conversations.ts");
const { setSocket } = await import("../../../../lib/net/ws/socket.ts");
const { rowToShow } = await import("../../../../lib/chat/history/row-to-show.ts");

const spawned = {
  root_id: "root", caller_id: "caller", first_reply: "reply", back_target: "latest", label: "Research",
};
const load = (id, branch) => loadSessionData({
  id, turns: [], graph: [], spawned_branch: branch, branches: { session_id: id, branches: [] },
});
const branch = sessionId => createElement(TranscriptScopeContext.Provider, { value: { sessionId, viewKey: sessionId } },
  createElement(AgentBranchBanner, { sessionId }),
  createElement(SpawnedFromCard, { msg: { id: "root", spawnedFrom: { callerId: "caller" } } }),
);

test("on a sub-agent branch the way back comes from the load, not the graph", async t => {
  const requests = [];
  const socket = new window.EventTarget();
  socket.readyState = WebSocket.OPEN;
  socket.send = raw => {
    const frame = JSON.parse(raw);
    requests.push(frame);
    const reply = Object.assign(new Event("message"), {
      data: JSON.stringify({ type: "branch_checked_out", data: { ...frame, ok: false } }),
    });
    queueMicrotask(() => socket.dispatchEvent(reply));
  };
  setSocket(socket);
  t.after(() => setSocket(null));
  load("branch", spawned);
  const view = await render(branch("branch"));
  t.after(view.unmount);
  assert.equal(view.container.querySelector("[data-spawned-root]"), null);
  assert.match(view.container.textContent, /Research/);
  await view.act(() => view.container.querySelector("button").click());
  assert.deepEqual(requests.map(r => [r.action, r.session_id, r.head_msg_id]), [["checkout_branch", "branch", "latest"]]);
  assert.deepEqual(rowToShow.subAgent, { head: "reply", anchor: "caller" });
});

test("a split view follows each committed read even if branch listings were unchanged", async t => {
  load("split", spawned);
  const view = await render(branch("split"));
  t.after(view.unmount);
  await view.act(() => load("split", { ...spawned, label: "Reviewer", caller_session_id: "peer" }));
  assert.match(view.container.textContent, /Reviewer/);
  assert.match(view.container.textContent, /Back to source conversation/);
  await view.act(() => load("split", null));
  assert.equal(view.container.querySelector(".agent-branch-banner"), null);
  assert.equal(view.container.querySelector("[data-spawned-root]")?.dataset.spawnedRoot, "root");
});

test("the first commit after a switch never shows another conversation's branch", async t => {
  load("left", spawned);
  load("right", { ...spawned, label: "Review" });
  const commits = [];
  const container = document.querySelector("#root");
  const frame = id => createElement(Profiler, { id, onRender: () => commits.push(container.textContent) }, branch(id));
  const view = await render(frame("left"), { container });
  t.after(view.unmount);
  commits.length = 0;
  await view.rerender(frame("right"));
  assert.match(commits[0], /Review/);
  assert.doesNotMatch(commits.join(" "), /Research/);
});
