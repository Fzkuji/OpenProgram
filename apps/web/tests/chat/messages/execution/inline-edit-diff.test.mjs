// DOM + React tests for expandable inline diffs inside edit / write / apply_patch
// FunctionStep cards: MotionDrawer collapse/expand, MorphLabel preview toggle,
// Review tab navigation, multi-file apply_patch sections, and fallbacks.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/components/solar-icons": `import { createElement } from "react";
      export const SolarIcon = ({ name, motionPreset }) => createElement("i", { "data-glyph": name, "data-motion": motionPreset });`,
    "@/lib/clipboard": "export const copyText = async (value) => { (globalThis.__inlineDiffCopied ??= []).push(value); return true; };",
  },
});
installDom({ pathname: "/chat" });

const { createElement: h } = await import("react");
const { FunctionStep } = await import("../../../../components/chat/messages/execution/execution-strip.tsx");
const { StepExpansionScope } = await import("../../../../components/chat/messages/execution/step-expansion.tsx");
const { useCenterTabs } = await import("../../../../lib/tabs/center-tabs-store.ts");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");
const { setDefaultTranscriptView } = await import("../../../../lib/prefs/transcript-view.ts");
const { INLINE_DIFF_HARD_LINE_CAP, INLINE_DIFF_PREVIEW_LINES } = await import(
  "../../../../components/chat/messages/execution/inline-edit-diff-model.ts"
);

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  setDefaultTranscriptView("normal");
});

const $ = (selector) => view.container.querySelector(selector);
const $$ = (selector) => [...view.container.querySelectorAll(selector)];

async function flushLazy() {
  for (let i = 0; i < 4; i += 1) {
    await view.act(async () => {
      await Promise.resolve();
    });
  }
}

describe("Inline expandable diffs in file-edit FunctionStep cards", () => {
  test("edit card starts collapsed with +N/-M stats, expands via MotionDrawer, and collapses back", async () => {
    const block = {
      type: "tool",
      tool: "edit",
      tool_call_id: "edit-1",
      input: JSON.stringify({
        file_path: "/repo/src/app.ts",
        old_string: "const count = 1;\nexport default count;\n",
        new_string: "const count = 2;\nconst step = 1;\nexport default count;\n",
      }),
      result: "Edited /repo/src/app.ts (1 replacement)",
      state: "done",
    };

    view = await render(
      h(StepExpansionScope, { view: "s1", row: "msg-1" },
        h(FunctionStep, { block, sessionId: "s1", expansionId: "edit-1" })),
    );

    const head = $(".tl-step-head");
    assert.equal(head.getAttribute("aria-expanded"), "false");
    assert.ok($(".tl-step-chev.op-disclosure-chev"), "uses shared disclosure chevron");
    assert.equal($(".tl-edit-stats .is-add").textContent, "+2");
    assert.equal($(".tl-edit-stats .is-del").textContent, "−1");
    assert.equal($('[data-slot="motion-drawer"]'), null, "collapsed drawer is unmounted");

    // Clicking row head opens MotionDrawer with UnifiedDiff rows.
    await view.act(() => head.click());
    await flushLazy();
    assert.equal(head.getAttribute("aria-expanded"), "true");
    assert.ok($('[data-slot="motion-drawer"]'), "inline diff renders inside MotionDrawer");
    assert.ok($(".tl-inline-diff"));
    assert.equal($$(".file-diff-line.is-add").length, 2);
    assert.equal($$(".file-diff-line.is-del").length, 1);
    assert.ok($(".file-diff-body").classList.contains("is-unnumbered"));

    // Clicking title opens right-dock detail without collapsing the inline diff.
    const shown = [];
    const origShow = useSessionStore.getState().showDetail;
    useSessionStore.setState({ showDetail: (node) => shown.push(node.name) });
    try {
      await view.act(() => $(".tl-step-title").click());
      assert.deepEqual(shown, ["edit"]);
      assert.equal(head.getAttribute("aria-expanded"), "true");
    } finally {
      useSessionStore.setState({ showDetail: origShow });
    }

    // Clicking head again collapses and unmounts the MotionDrawer (no WAAPI in linkedom).
    await view.act(() => head.click());
    assert.equal(head.getAttribute("aria-expanded"), "false");
    assert.equal($('[data-slot="motion-drawer"]'), null);
  });

  test("write card renders numbered added lines and links to full Review tab", async () => {
    const opened = [];
    const origOpen = useCenterTabs.getState().openReviewTab;
    useCenterTabs.setState({ openReviewTab: (...args) => opened.push(args) });
    try {
      const block = {
        type: "tool",
        tool: "write",
        tool_call_id: "write-1",
        input: JSON.stringify({
          file_path: "/repo/src/new-util.ts",
          content: "export function add(a: number, b: number) {\n  return a + b;\n}\n",
        }),
        result: "Wrote 61 bytes to /repo/src/new-util.ts",
        state: "done",
      };

      view = await render(
        h(StepExpansionScope, { view: "s1", row: "msg-write" },
          h(FunctionStep, { block, sessionId: "s1", expansionId: "write-1" })),
      );

      assert.equal($(".tl-edit-stats .is-add").textContent, "+3");
      assert.equal($(".tl-edit-stats .is-del"), null);
      await view.act(() => $(".tl-step-head").click());
      await flushLazy();

      assert.equal($$(".file-diff-line.is-add").length, 3);
      assert.equal($(".file-diff-body").classList.contains("is-unnumbered"), false);
      const reviewBtn = $$(".tl-inline-diff button").find((btn) => btn.textContent.includes("Review"));
      assert.ok(reviewBtn, "Review button shown when sessionId and assistantMsgId are available");
      await view.act(() => reviewBtn.click());
      assert.deepEqual(opened, [["s1", "msg-write", "turn", "/repo/src/new-util.ts"]]);
    } finally {
      useCenterTabs.setState({ openReviewTab: origOpen });
    }
  });

  test("apply_patch renders multi-file sections with nested MotionDrawer toggles and copy diff", async () => {
    globalThis.__inlineDiffCopied = [];
    const patch = [
      "*** Begin Patch",
      "*** Add File: /repo/src/a.ts",
      "+export const a = 1;",
      "*** Update File: /repo/src/b.ts",
      "@@ fn",
      " keep",
      "-oldVal",
      "+newVal",
      "*** Delete File: /repo/src/gone.ts",
      "*** End Patch",
    ].join("\n");

    const block = {
      type: "tool",
      tool: "apply_patch",
      tool_call_id: "patch-1",
      input: JSON.stringify({ patch }),
      result: "Patched 3 files",
      state: "done",
    };

    view = await render(
      h(StepExpansionScope, { view: "s1", row: "msg-patch" },
        h(FunctionStep, { block, sessionId: "s1", expansionId: "patch-1" })),
    );

    assert.equal($(".tl-step-target").textContent, "3 files");
    await view.act(() => $(".tl-step-head").click());
    await flushLazy();

    assert.equal($$(".tl-inline-diff-section").length, 3);
    assert.ok($('.tl-inline-diff-section[data-op="create"]'));
    assert.ok($('.tl-inline-diff-section[data-op="edit"]'));
    assert.ok($('.tl-inline-diff-section[data-op="delete"]'));

    // Multi-file sections carry collapsible disclosure triggers with .op-disclosure-chev.
    const toggles = $$(".tl-inline-diff-toggle");
    assert.equal(toggles.length, 2, "add and update sections are collapsible; delete has no code body");
    assert.equal(toggles[0].getAttribute("aria-expanded"), "true");
    assert.ok(toggles[0].querySelector(".op-disclosure-chev"));
    await view.act(() => toggles[0].click());
    assert.equal(toggles[0].getAttribute("aria-expanded"), "false");

    // Copy all copies the full unified diff.
    const copyAllBtn = $$(".tl-inline-diff-summary button").find((btn) => btn.textContent.includes("Copy all"));
    assert.ok(copyAllBtn);
    await view.act(async () => { copyAllBtn.click(); await Promise.resolve(); });
    assert.equal(globalThis.__inlineDiffCopied.length, 1);
    assert.match(globalThis.__inlineDiffCopied[0], /\+export const a = 1;/);
    assert.match(globalThis.__inlineDiffCopied[0], /-oldVal\n\+newVal/);
  });

  test("large diffs truncate to preview lines with MorphLabel toggle, and huge diffs hard-cap with Review link", async () => {
    const mediumContent = Array.from({ length: 180 }, (_, i) => `const x${i} = ${i};`).join("\n");
    const mediumBlock = {
      type: "tool",
      tool: "write",
      tool_call_id: "write-med",
      input: JSON.stringify({ file_path: "/repo/med.ts", content: mediumContent }),
      state: "done",
    };

    view = await render(
      h(StepExpansionScope, { view: "s1", row: "msg-med" },
        h(FunctionStep, { block: mediumBlock, sessionId: "s1", expansionId: "write-med" })),
    );
    await view.act(() => $(".tl-step-head").click());
    await flushLazy();

    assert.equal($$(".file-diff-line").length, INLINE_DIFF_PREVIEW_LINES);
    const morphToggle = $(".tl-inline-diff-foot [data-slot='morph-label']");
    assert.ok(morphToggle, "preview toggle uses shared MorphLabel");
    assert.match(morphToggle.textContent, /Show 181 lines/);
    await view.act(() => morphToggle.closest("button").click());
    assert.equal($$(".file-diff-line").length, 181);
    assert.equal(morphToggle.textContent, "Show fewer");
    await view.act(() => morphToggle.closest("button").click());
    assert.equal($$(".file-diff-line").length, INLINE_DIFF_PREVIEW_LINES);

    // Huge diff (>600 lines) caps rendered rows at INLINE_DIFF_HARD_LINE_CAP.
    const hugeContent = Array.from({ length: 900 }, (_, i) => `const h${i} = ${i};`).join("\n");
    await view.rerender(
      h(StepExpansionScope, { view: "s1", row: "msg-huge" },
        h(FunctionStep, {
          block: {
            type: "tool",
            tool: "write",
            tool_call_id: "write-huge",
            input: JSON.stringify({ file_path: "/repo/huge.ts", content: hugeContent }),
            state: "done",
          },
          sessionId: "s1",
          expansionId: "write-huge",
        })),
    );
    await view.act(() => $(".tl-step-head").click());
    await flushLazy();
    assert.match($(".tl-inline-diff-foot .tl-inline-diff-meta").textContent, /of 901 lines/);
    const showMoreBtn = $(".tl-inline-diff-foot [data-slot='morph-label']").closest("button");
    await view.act(() => showMoreBtn.click());
    assert.equal($$(".file-diff-line").length, INLINE_DIFF_HARD_LINE_CAP);
    assert.ok(
      $$(".tl-inline-diff-foot button").some((btn) => btn.textContent.includes("Open in Review")),
      "capped diff offers Open in Review link",
    );
  });

  test("empty/missing diff payloads stay non-expandable leaf rows and verbose view opens diffs by default", async () => {
    const emptyWrite = {
      type: "tool",
      tool: "write",
      tool_call_id: "w-bin",
      input: JSON.stringify({ file_path: "/repo/doc.pdf", source_path: "/tmp/doc.pdf" }),
      state: "done",
    };
    view = await render(h(FunctionStep, { block: emptyWrite, sessionId: "s1", expansionId: "w-bin" }));
    assert.equal($(".tl-step-head").hasAttribute("aria-expanded"), false);
    assert.equal($(".tl-step-chev"), null);
    assert.equal($(".tl-edit-stats"), null);

    await view.act(() => setDefaultTranscriptView("verbose"));
    await view.rerender(h(FunctionStep, {
      block: {
        type: "tool",
        tool: "edit",
        tool_call_id: "e-verbose",
        input: JSON.stringify({ file_path: "/repo/v.ts", old_string: "old", new_string: "new" }),
        state: "done",
      },
      sessionId: "s1",
      expansionId: "e-verbose",
    }));
    await flushLazy();
    assert.equal($(".tl-step-head").getAttribute("aria-expanded"), "true");
    assert.ok($(".tl-inline-diff"));
  });
});
