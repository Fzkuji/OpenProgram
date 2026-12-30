// Mid-generation tool-call & SpeculativeReadPool live streaming feedback:
// WS frame handling (`tool_preparing`), `doingOf`/`doingWords`, live
// `StepOrbit`/`ShimmerText` rendering in `ExecutionStrip`/`AssistantBubble`,
// `tool_call_id` reconciliation, and turn-end/retry/reset cleanup.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/components/solar-icons": `import { createElement } from "react";
      export const SolarIcon = ({ name, motionPreset }) => createElement("i", { "data-glyph": name, "data-motion": motionPreset });`,
    "@/lib/clipboard": "export const copyText = async () => true;",
  },
});
installDom({ pathname: "/chat" });

const { createElement: h } = await import("react");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");
const {
  clearAllToolPreparing,
  getSessionToolPreparing,
  getToolPreparing,
  noteToolPreparing,
} = await import("../../../../lib/chat/tool-preparing.ts");
const { applyChatWsMessage, clearSessionByMsgId } = await import("../../../../lib/net/ws/chat-stream.ts");
const {
  chatFrames,
  handleChatResponse,
  wsHandleChatResponse,
} = await import("../../../../lib/net/ws/frames/chat.ts");
const {
  applyFirstRead,
  applyTranscriptUpdate,
  repairSessionViews,
} = await import("../../../../lib/runtime-bridge/session/transcript-updates.ts");
const { useSessionHistory } = await import("../../../../lib/chat/history/session-history.ts");
const { setDefaultTranscriptView } = await import("../../../../lib/prefs/transcript-view.ts");
const { doingOf, doingWords, preparingWords } = await import(
  "../../../../components/chat/messages/execution/doing.ts"
);
const { subAgentChatKey } = await import("../../../../lib/chat/transcript/sub-agent-transcripts.ts");
const { PreparingStep, SubAgentStep, preparingStripLabel } = await import(
  "../../../../components/chat/messages/execution/execution-strip.tsx"
);
const { AssistantBubble } = await import(
  "../../../../components/chat/messages/bubbles/assistant-bubble.tsx"
);

const en = (english) => english;
const zh = (_english, chinese) => chinese;

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  clearAllToolPreparing();
  clearSessionByMsgId();
  setDefaultTranscriptView("normal");
});

const $ = (selector) => view.container.querySelector(selector);
const $$ = (selector) => [...view.container.querySelectorAll(selector)];

describe("tool_preparing frame handling & reconciliation", () => {
  test("frames/chat.ts routes stream_event and top-level tool_preparing frames and clears on turn end/retry/cancel", () => {
    const sid = "s_prep_1";
    const rowId = "u1_reply";

    // Via chatFrames.chat_response (stream_event wrapper)
    chatFrames.chat_response({
      data: {
        type: "stream_event",
        session_id: sid,
        msg_id: "u1",
        row_id: rowId,
        event: {
          type: "tool_preparing",
          tool_call_id: "c1",
          tool: "write",
          phase: "preparing",
          target_hint: "src/app.ts",
          bytes: 1840,
          lines: 42,
        },
      },
    });
    assert.equal(getToolPreparing(sid, rowId).length, 1);
    assert.equal(getToolPreparing(sid, rowId)[0].target_hint, "src/app.ts");
    assert.equal(getToolPreparing(sid, rowId)[0].bytes, 1840);
    assert.equal(getToolPreparing(sid, rowId)[0].lines, 42);

    // Speculative promotion upgrades phase; out-of-order preparing frame never downgrades it.
    handleChatResponse({
      type: "tool_preparing",
      session_id: sid,
      row_id: rowId,
      tool_call_id: "c2",
      tool: "read",
      phase: "speculative_running",
      input: JSON.stringify({ file_path: "README.md" }),
    });
    chatFrames.tool_preparing({
      data: {
        session_id: sid,
        row_id: rowId,
        tool_call_id: "c2",
        tool: "read",
        phase: "preparing",
      },
    });
    assert.equal(getToolPreparing(sid, rowId)[1].phase, "speculative_running");

    // tool_use reconciles c1 cleanly while keeping c2.
    applyChatWsMessage({
      type: "chat_response",
      data: {
        type: "stream_event",
        session_id: sid,
        msg_id: "u1",
        row_id: rowId,
        event: { type: "tool_use", tool_call_id: "c1", tool: "write", input: "{}" },
      },
    });
    assert.deepEqual(
      getToolPreparing(sid, rowId).map((entry) => entry.tool_call_id),
      ["c2"],
    );

    // Retry with restart clears remaining preparing entries.
    applyChatWsMessage({
      type: "chat_response",
      data: {
        type: "stream_event",
        session_id: sid,
        msg_id: "u1",
        row_id: rowId,
        event: { type: "retry", attempt: 2, reason: "transport", restart: true },
      },
    });
    assert.equal(getToolPreparing(sid, rowId).length, 0);

    // Turn end (result / error / cancelled) clears preparing entries.
    noteToolPreparing(sid, rowId, { tool_call_id: "c3", tool: "grep", phase: "preparing" });
    handleChatResponse({ type: "result", session_id: sid, msg_id: "u1", row_id: rowId, content: "ok" });
    assert.equal(getToolPreparing(sid, rowId).length, 0);

    noteToolPreparing(sid, rowId, { tool_call_id: "c4", tool: "bash", phase: "preparing" });
    wsHandleChatResponse({ type: "cancelled", session_id: sid, msg_id: "u1", row_id: rowId });
    assert.equal(getToolPreparing(sid, rowId).length, 0);
  });

  test("chatFrames.chat_response accepts msg_id-less tool_preparing frames while honoring branch selection and session cache", () => {
    const sid = "s_prep_nomsgid";
    const rowId = "r_live";
    useSessionStore.setState({
      composerSettingsBySession: { [sid]: { active_branch_id: "main" } },
    });

    // Off-branch preparing frame is ignored.
    chatFrames.chat_response({
      data: {
        type: "tool_preparing",
        session_id: sid,
        branch_id: "other_branch",
        row_id: rowId,
        tool_call_id: "c_off",
        tool: "read",
        phase: "preparing",
      },
    });
    assert.equal(getSessionToolPreparing(sid).length, 0);

    // Direct chat_response type:"tool_preparing" without msg_id succeeds.
    chatFrames.chat_response({
      data: {
        type: "tool_preparing",
        session_id: sid,
        branch_id: "main",
        row_id: rowId,
        tool_call_id: "c_direct",
        tool: "write",
        phase: "preparing",
        target_hint: "src/index.ts",
      },
    });
    // stream_event wrapper without msg_id also succeeds.
    chatFrames.chat_response({
      data: {
        type: "stream_event",
        session_id: sid,
        row_id: rowId,
        event: {
          type: "tool_preparing",
          tool_call_id: "c_stream",
          tool: "read",
          phase: "speculative_running",
          target_hint: "README.md",
        },
      },
    });

    const snap1 = getSessionToolPreparing(sid);
    const snap2 = getToolPreparing(sid, undefined);
    assert.equal(snap1, snap2, "getSessionToolPreparing and row-less getToolPreparing share referentially stable cache");
    assert.deepEqual(snap1.map((e) => e.tool_call_id), ["c_direct", "c_stream"]);

    // Per-call clear invalidates cache and removes only that call.
    chatFrames.chat_response({
      data: {
        type: "stream_event",
        session_id: sid,
        row_id: rowId,
        event: { type: "tool_preparing", tool_call_id: "c_direct", tool: "", phase: "clear" },
      },
    });
    const snap3 = getSessionToolPreparing(sid);
    assert.notEqual(snap3, snap1);
    assert.deepEqual(snap3.map((e) => e.tool_call_id), ["c_stream"]);
  });

  test("applyFirstRead reconciles loaded rows and repairSessionViews clears stale session preparing", () => {
    const sid = "s_prep_gap";
    const rowRun = "r_run";
    const rowDone = "r_done";
    useSessionHistory.setState({ pages: {} });

    noteToolPreparing(sid, rowRun, { tool_call_id: "t_seen", tool: "read", phase: "speculative_running", target_hint: "a.ts" });
    noteToolPreparing(sid, rowRun, { tool_call_id: "t_pending", tool: "edit", phase: "preparing", target_hint: "b.ts" });
    noteToolPreparing(sid, rowDone, { tool_call_id: "t_old", tool: "bash", phase: "preparing" });

    applyFirstRead(sid, {
      turns: [
        {
          id: "u_old",
          rows: [{ id: rowDone, role: "assistant", rowKind: "assistant", content: "finished", status: "done", blocks: [] }],
        },
        {
          id: "u_cur",
          rows: [{
            id: rowRun,
            role: "assistant",
            rowKind: "assistant",
            content: "",
            status: "running",
            blocks: [{ type: "tool", tool: "read", tool_call_id: "t_seen", input: '{"file_path":"a.ts"}', state: "running" }],
          }],
        },
      ],
      window: {
        total_turns: 2,
        before: null,
        after: null,
        anchor: "u_cur",
        revision: 4,
        stamp: "st4",
      },
    });
    assert.equal(getToolPreparing(sid, rowDone).length, 0, "settled row cleared on first read");
    assert.deepEqual(getToolPreparing(sid, rowRun).map((e) => e.tool_call_id), ["t_pending"]);

    // transcript_gap -> repairSessionViews clears remaining preparing entries for the session.
    repairSessionViews(sid);
    assert.equal(getSessionToolPreparing(sid).length, 0);
  });

  test("transcript_update item_upsert and settled status reconcile tool_preparing by tool_call_id", () => {
    const sid = "s_prep_tx";
    const rowId = "u2_reply";
    useSessionStore.setState({
      rowsByView: {
        [sid]: {
          u2: { id: "u2", role: "user", rowKind: "user", content: "hi", status: "done" },
          [rowId]: { id: rowId, role: "assistant", rowKind: "assistant", content: "", status: "running", blocks: [] },
        },
      },
      messageOrder: { [sid]: ["u2", rowId] },
      composerSettingsBySession: { [sid]: { active_branch_id: "main" } },
    });
    useSessionHistory.setState({
      pages: { [sid]: { revision: 1, generation: 1, stamp: "st1", after: null, isBehind: false } },
    });

    noteToolPreparing(sid, rowId, { tool_call_id: "tc_1", tool: "read", phase: "speculative_running", target_hint: "a.ts" });
    noteToolPreparing(sid, rowId, { tool_call_id: "tc_2", tool: "edit", phase: "preparing", target_hint: "b.ts" });

    applyTranscriptUpdate({
      session_id: sid,
      view: sid,
      previous: 1,
      revision: 2,
      stamp: "st2",
      changes: [{
        kind: "item_upsert",
        turnId: "u2",
        rowId,
        list: "blocks",
        index: 0,
        item: { type: "tool", tool: "read", tool_call_id: "tc_1", input: '{"file_path":"a.ts"}', state: "running" },
      }],
    });
    assert.deepEqual(getToolPreparing(sid, rowId).map((e) => e.tool_call_id), ["tc_2"]);

    applyTranscriptUpdate({
      session_id: sid,
      view: sid,
      previous: 2,
      revision: 3,
      stamp: "st3",
      changes: [{
        kind: "row_patch",
        turnId: "u2",
        rowId,
        fields: { status: "done" },
      }],
    });
    assert.equal(getToolPreparing(sid, rowId).length, 0);
  });
});

describe("doingOf / doingWords with tool_preparing & unwrapToolSearch", () => {
  test("reports preparing writer progress, speculative reads, and unwrapped tool_search proxies", () => {
    const editPrep = {
      tool_call_id: "p1",
      tool: "tool_search",
      phase: "preparing",
      input: JSON.stringify({ call: "edit", arguments: { file_path: "/repo/src/app.ts" } }),
      bytes: 2048,
      lines: 42,
      updatedAt: 1,
    };
    assert.equal(doingWords(doingOf([], { preparing: [editPrep] }), en), "Preparing edit app.ts · 42 lines · 2.0 KB");
    assert.equal(doingWords(doingOf([], { preparing: [editPrep] }), zh), "准备修改 app.ts · 42 行 · 2.0 KB");

    const specRead = {
      tool_call_id: "p2",
      tool: "read",
      phase: "speculative_running",
      input: JSON.stringify({ file_path: "/repo/README.md" }),
      updatedAt: 2,
    };
    assert.equal(doingWords(doingOf([], { preparing: [editPrep, specRead] }), en), "Reading README.md");
    assert.equal(doingWords(doingOf([], { preparing: [editPrep, specRead] }), zh), "正在读取 README.md");

    // Once p2 enters authoritative blocks, preparing ignores p2 and falls back to p1.
    const realRead = { type: "tool", tool: "read", tool_call_id: "p2", state: "done", input: '{"file_path":"/repo/README.md"}' };
    assert.equal(doingWords(doingOf([realRead], { preparing: [editPrep, specRead] }), en), "Preparing edit app.ts · 42 lines · 2.0 KB");
    assert.equal(preparingWords(specRead, en), "Reading README.md");
    assert.equal(preparingStripLabel([editPrep, specRead], en), "Reading README.md… (2 calls)");
  });
});

describe("PreparingStep & AssistantBubble live reconciliation", () => {
  test("PreparingStep renders StepOrbit, ShimmerText, and unwrapped tool_search presentation", async () => {
    view = await render(h(PreparingStep, {
      entry: {
        tool_call_id: "proxied_1",
        tool: "tool_search",
        phase: "preparing",
        input: JSON.stringify({ call: "edit", arguments: { file_path: "/workspace/repo/src/main.ts" } }),
        bytes: 1536,
        lines: 24,
        updatedAt: 1,
      },
    }));
    assert.ok($(".tl-step-orbit"), "renders live StepOrbit");
    assert.ok($(".tl-step-note .tl-label-shimmer"), "renders ShimmerText status");
    assert.equal($(".tl-step-icon [data-glyph]").getAttribute("data-glyph"), "pen-2");
    assert.equal($(".tl-step-title").textContent, "Edited");
    assert.equal($(".tl-step-target").textContent, "…/repo/src/main.ts");
    assert.match($(".tl-step-note").textContent, /Preparing · 24 lines · 1\.5 KB/);
  });

  test("AssistantBubble swaps Thinking… for live preparing rows, reconciles by tool_call_id, and clears on turn end", async () => {
    setDefaultTranscriptView("verbose");
    const sid = "s_bubble_prep";
    const rowId = "u9_reply";
    const baseMsg = {
      id: rowId,
      role: "assistant",
      rowKind: "assistant",
      content: "",
      status: "running",
      blocks: [],
    };
    useSessionStore.setState({
      rowsByView: { [sid]: { [rowId]: baseMsg } },
      messageOrder: { [sid]: [rowId] },
      pendingDecisions: [],
      executionUpdateOrders: {},
      runningTasks: {},
    });

    view = await render(h(AssistantBubble, { msg: baseMsg, sessionIdOverride: sid }));
    assert.ok($(".thinking-status"), "initially shows Thinking… while empty");

    // Mid-generation speculative read + writer preparing arrive.
    await view.act(() => {
      noteToolPreparing(sid, rowId, {
        tool_call_id: "c_read",
        tool: "read",
        phase: "speculative_running",
        input: JSON.stringify({ file_path: "src/config.ts" }),
      });
      noteToolPreparing(sid, rowId, {
        tool_call_id: "c_edit",
        tool: "edit",
        phase: "preparing",
        target_hint: "src/app.ts",
        bytes: 1200,
        lines: 30,
      });
    });

    assert.equal($(".thinking-status"), null, "replaces frozen Thinking… indicator");
    assert.equal($$(".tl-step").length, 2);
    assert.equal($$(".tl-step-orbit").length, 2);
    assert.deepEqual(
      $$(".tl-step-title").map((el) => el.textContent),
      ["Read", "Edited"],
    );

    // Real tool block arrives for c_read -> reconciles cleanly with zero duplicate rows.
    const withRealRead = {
      ...baseMsg,
      blocks: [{
        type: "tool",
        tool: "read",
        tool_call_id: "c_read",
        input: JSON.stringify({ file_path: "src/config.ts" }),
        state: "running",
      }],
    };
    await view.rerender(h(AssistantBubble, { msg: withRealRead, sessionIdOverride: sid }));
    assert.equal($$(".tl-step").length, 2, "c_read reconciled into real row; no duplicate");
    assert.deepEqual(
      $$(".tl-step-title").map((el) => el.textContent),
      ["Read", "Edited"],
    );

    // Turn settles -> preparing rows disappear cleanly.
    await view.act(() => {
      handleChatResponse({ type: "result", session_id: sid, msg_id: "u9", row_id: rowId, content: "All done" });
    });
    const doneMsg = {
      ...withRealRead,
      content: "All done",
      status: "done",
      blocks: [
        { ...withRealRead.blocks[0], state: "done", result: "ok" },
        { type: "text", text: "All done" },
      ],
    };
    await view.rerender(h(AssistantBubble, { msg: doneMsg, sessionIdOverride: sid }));
    assert.equal($$(".tl-step").length, 1, "no orphan phantom preparing rows remain");
    assert.equal($$(".tl-step-orbit").length, 0);
  });

  test("SubAgentStep isolates preparing by exact sub-agent replyId without parent session cross-talk", async () => {
    const sharedSid = "s_shared_parent_and_sub";
    const subReplyId = "sub_reply_1";
    const card = {
      id: "sub_card_1",
      role: "assistant",
      rowKind: "sub_agent_step",
      content: "",
      attach: {
        session_id: sharedSid,
        label: "Worker",
        status: "running",
        head_id: "h1",
      },
    };
    const chatKey = subAgentChatKey(sharedSid, "h1");
    useSessionStore.setState({
      rowsByView: {},
      messageOrder: {},
    });

    view = await render(h(SubAgentStep, { card }));
    assert.match($(".tl-agent-shimmer").textContent, /running…/);

    // Parent turn preparing on a different row_id (or row-less) must NOT bleed onto collapsed/unloaded sub-agent.
    await view.act(() => {
      noteToolPreparing(sharedSid, "parent_reply_1", {
        tool_call_id: "parent_tc_1",
        tool: "edit",
        phase: "preparing",
        input: JSON.stringify({ file_path: "src/parent.ts" }),
      });
      noteToolPreparing(sharedSid, undefined, {
        tool_call_id: "parent_tc_rowless",
        tool: "bash",
        phase: "preparing",
        input: JSON.stringify({ command: "pytest" }),
      });
    });
    assert.match($(".tl-agent-shimmer").textContent, /running…/, "unloaded sub-agent ignores parent preparing");

    // Once sub-agent branch loads its replyId, parent preparing STILL must not leak onto it.
    await view.act(() => {
      useSessionStore.setState({
        rowsByView: {
          [chatKey]: {
            [subReplyId]: { id: subReplyId, role: "assistant", rowKind: "assistant", content: "", status: "running", blocks: [] },
          },
        },
        messageOrder: { [chatKey]: [subReplyId] },
      });
    });
    assert.equal(getToolPreparing(sharedSid, subReplyId, true).length, 0);
    assert.match($(".tl-agent-shimmer").textContent, /Thinking|running…/, "parent row-less preparing does not bleed into loaded sub-agent");

    // Preparing stamped with the sub-agent's exact replyId renders immediately and clears cleanly.
    await view.act(() => {
      noteToolPreparing(sharedSid, subReplyId, {
        tool_call_id: "sub_tc_1",
        tool: "read",
        phase: "speculative_running",
        input: JSON.stringify({ file_path: "src/worker.ts" }),
      });
    });
    assert.equal($(".tl-agent-shimmer").textContent, "Reading worker.ts");

    await view.act(() => {
      noteToolPreparing(sharedSid, subReplyId, {
        tool_call_id: "sub_tc_1",
        tool: "",
        phase: "clear",
      });
    });
    assert.notEqual($(".tl-agent-shimmer").textContent, "Reading worker.ts");
  });
});
