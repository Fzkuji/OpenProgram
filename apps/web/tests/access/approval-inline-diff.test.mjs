// Tests for lazy InlineEditDiff reuse inside QuestionMode approval cards
// (edit / write / apply_patch and proxied tool_search(call=...)) with raw JSON
// tucked behind ExecutionDetails (MotionDrawer).
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/net/ws/socket": "export const getSocket = () => ({ readyState: 1, send() {} });",
    "@/lib/clipboard": "export const copyText = async () => true;",
  },
});
installDom({ pathname: "/chat" });
globalThis.WebSocket ??= { OPEN: 1 };

const { createElement: h } = await import("react");
const { QuestionMode, approvalEditBlock } = await import(
  "../../components/chat/composer/modes/question/question-mode.tsx"
);
const { useDecisionSubmissions } = await import("../../lib/chat/decisions/decision-submissions.ts");
const { useDecisionDrafts } = await import("../../lib/chat/decisions/decision-drafts.ts");

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  useDecisionSubmissions.setState({ submissions: {} });
  useDecisionDrafts.setState({ drafts: {} });
});

async function flushLazy() {
  for (let i = 0; i < 6; i += 1) {
    await view.act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }
}

const baseDecision = {
  id: "wait-diff-1",
  sessionId: "s-approval",
  kind: "approval",
  prompt: "Allow editing this file?",
  options: [],
  allowedScopes: ["once", "always"],
  multi: false,
  allow_custom: false,
  executionId: "exec-1",
  expectedVersion: 1,
  waitGeneration: 0,
};

describe("approvalEditBlock", () => {
  test("detects direct and tool_search-proxied file edit approvals and skips no-ops or other tools", () => {
    const edit = approvalEditBlock("edit", { file_path: "a.ts", old_string: "a", new_string: "b" });
    assert.equal(edit?.tool, "edit");
    assert.equal(edit?.state, "waiting");

    const proxied = approvalEditBlock("tool_search", {
      call: "write",
      arguments: { file_path: "new.ts", content: "export const x = 1;\n" },
    });
    assert.equal(proxied?.tool, "write");
    assert.equal(proxied?.state, "waiting");

    assert.equal(approvalEditBlock("edit", { file_path: "a.ts", old_string: "same", new_string: "same" }), null);
    assert.equal(approvalEditBlock("bash", { command: "ls" }), null);
  });
});

describe("QuestionMode approval InlineEditDiff", () => {
  test("renders lazy InlineEditDiff for edit approvals and hides raw JSON in Execution details", async () => {
    view = await render(h(QuestionMode, {
      decision: {
        ...baseDecision,
        tool: "edit",
        args: {
          file_path: "src/app.ts",
          old_string: "const v = 1;\n",
          new_string: "const v = 2;\nconst ok = true;\n",
        },
      },
      onResolve() {},
    }));
    await flushLazy();

    const diff = view.container.querySelector(".tl-inline-diff");
    assert.ok(diff, "renders InlineEditDiff inside approval card");
    assert.equal(diff.getAttribute("data-tool"), "edit");
    assert.equal(view.container.querySelectorAll(".file-diff-line.is-add").length, 2);
    assert.equal(view.container.querySelectorAll(".file-diff-line.is-del").length, 1);
    assert.match(diff.textContent, /src\/app\.ts/);
    assert.match(diff.textContent, /Pending/);

    // Raw JSON is tucked inside Execution details (collapsed by default).
    assert.doesNotMatch(view.container.textContent, /"old_string"/);
    const detailsBtn = [...view.container.querySelectorAll("button")]
      .find((b) => b.textContent.includes("Execution details"));
    assert.ok(detailsBtn);
    assert.equal(detailsBtn.getAttribute("aria-expanded"), "false");
    await view.act(() => detailsBtn.click());
    assert.equal(detailsBtn.getAttribute("aria-expanded"), "true");
    assert.match(view.container.textContent, /"old_string"/);
  });

  test("unwraps proxied tool_search(call=apply_patch) into InlineEditDiff and tool_search(call=bash) into bash code", async () => {
    view = await render(h(QuestionMode, {
      decision: {
        ...baseDecision,
        id: "wait-diff-proxy",
        tool: "tool_search",
        args: {
          call: "apply_patch",
          arguments: {
            patch: [
              "*** Begin Patch",
              "*** Update File: src/util.ts",
              "@@",
              "-const a = 1;",
              "+const a = 2;",
              "*** End Patch",
            ].join("\n"),
          },
        },
      },
      onResolve() {},
    }));
    await flushLazy();

    const diff = view.container.querySelector(".tl-inline-diff");
    assert.ok(diff, "proxied apply_patch renders InlineEditDiff");
    assert.equal(diff.getAttribute("data-tool"), "apply_patch");
    assert.match(diff.textContent, /src\/util\.ts/);
    assert.doesNotMatch(view.container.textContent, /"call": "apply_patch"/);

    await view.unmount();

    view = await render(h(QuestionMode, {
      decision: {
        ...baseDecision,
        id: "wait-bash-proxy",
        tool: "tool_search",
        args: {
          call: "bash",
          arguments: { command: "git status -sb" },
        },
      },
      onResolve() {},
    }));
    assert.match(view.container.textContent, /git status -sb/);
    assert.doesNotMatch(view.container.textContent, /"call": "bash"/);
  });
});
