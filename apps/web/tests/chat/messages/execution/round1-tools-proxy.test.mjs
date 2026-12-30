// Unit tests for Round 1 tool timeline presentations, group summary buckets,
// and cache-safe `tool_search(call=..., arguments=...)` proxy unwrapping.
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { presentTool, unwrapToolSearch } from "../../../../components/chat/messages/execution/tool-presentation.ts";
import {
  inlineEditSummary,
  livePhrase,
  summarizeToolGroup,
} from "../../../../components/chat/messages/execution/tool-group-summary.ts";
import { buildInlineEditDiff } from "../../../../components/chat/messages/execution/inline-edit-diff-model.ts";

const en = (e, _z) => e;
const zh = (_e, z) => z;

describe("unwrapToolSearch & presentTool for Round 1 tools", () => {
  test("unwraps proxied tool_search(call=..., arguments=...) to underlying tool presentation", () => {
    const view = presentTool(
      "tool_search",
      JSON.stringify({
        call: "edit",
        arguments: { file_path: "/workspace/repo/src/main.ts", old_string: "a", new_string: "b" },
      }),
      en,
    );
    assert.deepEqual(view, {
      icon: "pen-2",
      tone: "edit",
      title: "Edited",
      target: "…/repo/src/main.ts",
    });

    const bashView = presentTool(
      "tool_search",
      JSON.stringify({ call: "bash", arguments: { command: "npm test" } }),
      zh,
    );
    assert.deepEqual(bashView, {
      icon: "programming",
      tone: "shell",
      title: "运行",
      target: "npm test",
    });

    // Self-referential call guard never recurses.
    assert.equal(unwrapToolSearch("tool_search", { call: "tool_search" }).proxied, false);
  });

  test("presents tool_search discovery, wait_agents, context_manage, and chat_send cleanly", () => {
    assert.deepEqual(
      presentTool("tool_search", JSON.stringify({ select: "select:edit,write" }), en),
      { icon: "magnifier", tone: "system", title: "Loaded tools", target: "edit, write" },
    );

    assert.deepEqual(
      presentTool("wait_agents", JSON.stringify({ ids: ["exec_1", "exec_2"] }), en),
      { icon: "ghost", tone: "agent", title: "Waited for agents", target: "2 agents" },
    );
    assert.deepEqual(
      presentTool("wait_agents", JSON.stringify({ wait_all: true }), zh),
      { icon: "ghost", tone: "agent", title: "等待子 Agent", target: "全部" },
    );

    assert.deepEqual(
      presentTool("context_manage", JSON.stringify({ action: "pin", section: "owner rule" }), en),
      { icon: "layers", tone: "memory", title: "Staged context pin", target: "owner rule" },
    );
    assert.deepEqual(
      presentTool("context_manage", JSON.stringify({ action: "commit_epoch", target: "ep2" }), zh),
      { icon: "layers", tone: "memory", title: "提交上下文纪元", target: "ep2" },
    );
    assert.deepEqual(
      presentTool("context_manage", JSON.stringify({ action: "search", text: "budget cap" }), en),
      { icon: "layers", tone: "memory", title: "Searched archive", target: "budget cap" },
    );
    assert.deepEqual(
      presentTool("context_manage", JSON.stringify({ action: "expand", target: "ep_001" }), en),
      { icon: "layers", tone: "memory", title: "Expanded archive", target: "ep_001" },
    );

    assert.deepEqual(
      presentTool("chat_send", JSON.stringify({ channel: "telegram", text: "Deploying now" }), en),
      { icon: "plain-2", tone: "agent", title: "Sent message", target: "telegram" },
    );
    assert.deepEqual(
      presentTool("chat_send", JSON.stringify({ text: "Working on it\nline 2" }), zh),
      { icon: "plain-2", tone: "agent", title: "发送消息", target: "Working on it" },
    );
  });
});

describe("tool-group-summary & inline-edit-diff-model proxy unwrapping + Round 1 buckets", () => {
  test("unwraps proxied tool_search edit calls for group summaries, diff badges, and InlineEditDiff", () => {
    const proxiedEdit = {
      type: "tool",
      tool: "tool_search",
      state: "done",
      input: JSON.stringify({
        call: "edit",
        arguments: {
          file_path: "src/app.ts",
          old_string: "const a = 1;\n",
          new_string: "const a = 2;\nconst b = 3;\n",
        },
      }),
    };

    const summary = summarizeToolGroup([proxiedEdit], { text: en });
    assert.equal(summary.label, "Edited app.ts");
    assert.equal(summary.added, 2);
    assert.equal(summary.removed, 1);

    const inline = inlineEditSummary(proxiedEdit, en);
    assert.deepEqual(inline, { hasDiff: true, added: 2, removed: 1 });

    const diff = buildInlineEditDiff(proxiedEdit);
    assert.ok(diff);
    assert.equal(diff.tool, "edit");
    assert.equal(diff.added, 2);
    assert.equal(diff.removed, 1);
    assert.equal(diff.sections[0].path, "src/app.ts");
  });

  test("groups Round 1 tools into clean past and present localized phrases", () => {
    const blocks = [
      { type: "tool", tool: "tool_search", state: "done", input: JSON.stringify({ select: "read" }) },
      { type: "tool", tool: "wait_agents", state: "done", input: JSON.stringify({ ids: ["a1"] }) },
      { type: "tool", tool: "context_manage", state: "done", input: JSON.stringify({ action: "pin" }) },
      { type: "tool", tool: "chat_send", state: "done", input: JSON.stringify({ text: "hello" }) },
    ];
    assert.equal(
      summarizeToolGroup(blocks, { text: en }).label,
      "Loaded tools, waited for agents, accessed memory, sent a message",
    );
    assert.equal(
      summarizeToolGroup(blocks, { text: zh }).label,
      "加载了工具，等待了子 Agent，读写了记忆，发送了 1 条消息",
    );
    assert.equal(
      livePhrase([{ type: "tool", tool: "wait_agents", state: "running", input: "{}" }], { text: en }),
      "waiting for agents",
    );
    assert.equal(
      livePhrase([{ type: "tool", tool: "tool_search", state: "running", input: JSON.stringify({ select: "grep" }) }], { text: en }),
      "loading tools",
    );
  });
});
