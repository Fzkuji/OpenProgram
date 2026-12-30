// Unit & DOM tests for per-file Keep / Revert actions inside chat InlineEditDiff drawers:
// 1. Keep marks a file Kept, collapses multi-file sections, and persists across remount.
// 2. Revert dispatches review_scope -> review_file_diff -> review_revert_hunk with busy state
//    and Undo toast action, without touching sibling files in multi-file turns.
// 3. Sole-file created/deleted turns fall back cleanly to revert_turn; multi-file created/deleted
//    turns never silently revert sibling files.
// 4. Keep / Revert stay hidden when statusNote is set, context lacks sessionId/assistantMsgId,
//    or the path is a remote mesh:// file.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": "const t = (key) => key; const text = (en) => en; const value = { t, text, locale: 'en' }; export const useTranslation = () => value; export const translateText = text;",
    "@/lib/clipboard": "export const copyText = async () => true;",
    "@/lib/format-utils/toast": "export const showToast = (message, options) => { (globalThis.__inlineRevertToasts ??= []).push({ message, ...options }); };",
  },
  replace: {
    "/lib/net/ws/ws-request.ts": [
      "export const REPLY_WAIT_MS = 120_000;",
      "export class MutationRegistryCapacityError extends Error {}",
      "export const idempotencyKeyFor = (scope, payload) => `${scope}:${JSON.stringify(payload)}`;",
      "export const wsMutationRequest = (_key, run) => run(new AbortController().signal);",
      "export const wsRequest = (action, payload, responseType, match, timeout = REPLY_WAIT_MS, options) =>",
      "  new Promise((resolve) => (globalThis.__inlineRevertWs ??= []).push({ action, payload, responseType, match, timeout, options, resolve }));",
      "export const wsFire = () => true;",
    ].join("\n"),
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
  },
});
installDom({ pathname: "/chat" });

const { createElement: h } = await import("react");
const { InlineEditDiff } = await import("../../../../components/chat/messages/execution/inline-edit-diff.tsx");
const {
  clearInlineFileDecisionsForTest,
  matchReviewFile,
  stitchDiffPages,
} = await import("../../../../components/chat/messages/execution/inline-edit-revert.ts");

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  clearInlineFileDecisionsForTest();
  globalThis.__inlineRevertWs = [];
  globalThis.__inlineRevertToasts = [];
});

const sent = () => (globalThis.__inlineRevertWs ??= []);
const toasts = () => (globalThis.__inlineRevertToasts ??= []);
const settle = async (v, ticks = 6) => {
  for (let i = 0; i < ticks; i += 1) {
    await v.act(async () => { await Promise.resolve(); });
  }
};
const answer = async (v, req, data) => {
  await v.act(async () => { req.resolve(data); });
  await settle(v);
};

describe("matchReviewFile helper", () => {
  test("matches exact path, relative path, or unique suffix cleanly", () => {
    const files = [
      { path: "/repo/src/app.ts", rel: "src/app.ts", op: "modify", added: 1, removed: 1 },
      { path: "/repo/src/util.ts", rel: "src/util.ts", op: "modify", added: 1, removed: 0 },
    ];
    assert.equal(matchReviewFile(files, "/repo/src/app.ts")?.rel, "src/app.ts");
    assert.equal(matchReviewFile(files, "./src/util.ts")?.path, "/repo/src/util.ts");
    assert.equal(matchReviewFile(files, "app.ts")?.path, "/repo/src/app.ts");
    assert.equal(matchReviewFile(files, "/repo/missing.ts"), null);
  });
});

describe("InlineEditDiff per-file Keep and Revert controls", () => {
  test("hides Keep/Revert when session/msg context is absent, pending/not_applied, or remote mesh://", async () => {
    const editBlock = {
      type: "tool",
      tool: "edit",
      input: JSON.stringify({ file_path: "/repo/src/a.ts", old_string: "a", new_string: "b" }),
      state: "done",
    };

    // Missing sessionId / assistantMsgId (e.g. approval preview card).
    view = await render(h(InlineEditDiff, { block: editBlock }));
    assert.equal(view.container.querySelector('[aria-label="Keep changes"]'), null);
    assert.equal(view.container.querySelector('[aria-label="Revert file"]'), null);
    await view.unmount();

    // Waiting (pending) edit block.
    view = await render(h(InlineEditDiff, {
      block: { ...editBlock, state: "waiting" },
      sessionId: "s1",
      assistantMsgId: "m1",
    }));
    assert.equal(view.container.querySelector('[aria-label="Keep changes"]'), null);
    assert.equal(view.container.querySelector('[aria-label="Revert file"]'), null);
    await view.unmount();

    // Remote mesh:// file cannot be reverted locally.
    view = await render(h(InlineEditDiff, {
      block: {
        ...editBlock,
        input: JSON.stringify({ file_path: "mesh://peer/src/a.ts", old_string: "a", new_string: "b" }),
      },
      sessionId: "s1",
      assistantMsgId: "m1",
    }));
    assert.equal(view.container.querySelector('[aria-label="Keep changes"]'), null);
    assert.equal(view.container.querySelector('[aria-label="Revert file"]'), null);
  });

  test("Keep marks file Kept, collapses multi-file section, and persists across drawer remount", async () => {
    const patch = [
      "*** Begin Patch",
      "*** Update File: /repo/src/a.ts",
      "@@",
      "-const a = 1;",
      "+const a = 2;",
      "*** Update File: /repo/src/b.ts",
      "@@",
      "-const b = 1;",
      "+const b = 2;",
      "*** End Patch",
    ].join("\n");
    const block = { type: "tool", tool: "apply_patch", input: JSON.stringify({ patch }), state: "done" };

    view = await render(h(InlineEditDiff, { block, sessionId: "s-keep", assistantMsgId: "m-keep" }));
    const sections = [...view.container.querySelectorAll(".tl-inline-diff-section")];
    assert.equal(sections.length, 2);

    const firstKeep = sections[0].querySelector('[aria-label="Keep changes"]');
    assert.ok(firstKeep);
    await view.act(() => firstKeep.click());

    assert.equal(sections[0].getAttribute("data-decision"), "kept");
    assert.equal(sections[0].querySelector('[data-inline-decision="kept"]')?.textContent, "Kept");
    assert.equal(sections[0].querySelector('[aria-label="Keep changes"]'), null);
    assert.equal(sections[0].querySelector(".tl-inline-diff-toggle")?.getAttribute("aria-expanded"), "false");
    // Second file still exposes Keep / Revert.
    assert.ok(sections[1].querySelector('[aria-label="Keep changes"]'));

    // Remounting preserves the Kept decision for the first file.
    await view.unmount();
    view = await render(h(InlineEditDiff, { block, sessionId: "s-keep", assistantMsgId: "m-keep" }));
    const remountedSections = [...view.container.querySelectorAll(".tl-inline-diff-section")];
    assert.equal(remountedSections[0].getAttribute("data-decision"), "kept");
    assert.equal(remountedSections[1].getAttribute("data-decision"), null);
  });

  test("Revert dispatches review_scope -> review_file_diff -> review_revert_hunk with busy feedback and Undo toast", async () => {
    const block = {
      type: "tool",
      tool: "edit",
      input: JSON.stringify({ file_path: "/repo/src/app.ts", old_string: "oldVal", new_string: "newVal" }),
      state: "done",
    };
    const historyEvents = [];
    const onHistory = (ev) => historyEvents.push(ev.detail);
    window.addEventListener("turn-files-history-changed", onHistory);

    try {
      view = await render(h(InlineEditDiff, { block, sessionId: "s-rev", assistantMsgId: "m-rev" }));
      const revertBtn = view.container.querySelector('[aria-label="Revert file"]');
      assert.ok(revertBtn);

      await view.act(() => revertBtn.click());
      // Busy state while WS requests are in flight.
      const busyBtn = view.container.querySelector('[aria-busy="true"]');
      assert.ok(busyBtn);
      assert.equal(busyBtn.disabled, true);

      // 1. review_scope
      assert.equal(sent()[0].action, "review_scope");
      await answer(view, sent()[0], {
        session_id: "s-rev",
        assistant_msg_id: "m-rev",
        scope: "turn",
        status: "ready",
        snapshot_id: "snap-42",
        file_count: 2,
        files: [
          { path: "/repo/src/app.ts", rel: "src/app.ts", op: "modify", added: 1, removed: 1 },
          { path: "/repo/src/other.ts", rel: "src/other.ts", op: "modify", added: 1, removed: 0 },
        ],
      });

      // 2. review_file_diff (for app.ts ONLY)
      assert.equal(sent()[1].action, "review_file_diff");
      assert.equal(sent()[1].payload.path, "/repo/src/app.ts");
      await answer(view, sent()[1], {
        session_id: "s-rev",
        scope: "turn",
        path: "/repo/src/app.ts",
        snapshot_id: "snap-42",
        diff_state: "available",
        diff: "--- a/src/app.ts\n+++ b/src/app.ts\n@@ -1,1 +1,1 @@\n-oldVal\n+newVal",
      });

      // 3. review_revert_hunk
      assert.equal(sent()[2].action, "review_revert_hunk");
      assert.deepEqual(sent()[2].payload.hunk, {
        new_start: 1,
        old_lines: ["oldVal"],
        new_lines: ["newVal"],
      });
      const undoHunk = { new_start: 1, old_lines: ["newVal"], new_lines: ["oldVal"], text_digest: "abc" };
      await answer(view, sent()[2], { status: "ready", undo: undoHunk });

      const section = view.container.querySelector(".tl-inline-diff-section");
      assert.equal(section.getAttribute("data-decision"), "reverted");
      assert.equal(section.querySelector('[data-inline-decision="reverted"]')?.textContent, "Reverted");
      assert.equal(historyEvents.length, 1);
      assert.equal(historyEvents[0].sessionId, "s-rev");

      // Toast carries Undo action which restores changes cleanly.
      const toast = toasts().at(-1);
      assert.match(toast.message, /Reverted app\.ts/);
      assert.equal(toast.action.label, "Undo");
      await view.act(() => toast.action.run());
      assert.equal(sent()[3].action, "review_revert_hunk");
      assert.equal(sent()[3].payload.undo, true);
      await answer(view, sent()[3], { status: "ready" });
      assert.equal(section.getAttribute("data-decision"), null, "Undo clears Reverted state");
    } finally {
      window.removeEventListener("turn-files-history-changed", onHistory);
    }
  });

  test("falls back to revert_turn for sole-file write creation, and refuses silent multi-file turn revert", async () => {
    const writeBlock = {
      type: "tool",
      tool: "write",
      input: JSON.stringify({ file_path: "/repo/src/created.ts", content: "export const ok = 1;\n" }),
      state: "done",
    };

    // Case A: sole file in turn -> calls revert_turn cleanly.
    view = await render(h(InlineEditDiff, { block: writeBlock, sessionId: "s-sole", assistantMsgId: "m-sole" }));
    await view.act(() => view.container.querySelector('[aria-label="Revert file"]').click());
    await answer(view, sent()[0], {
      session_id: "s-sole",
      assistant_msg_id: "m-sole",
      scope: "turn",
      status: "ready",
      snapshot_id: "snap-sole",
      file_count: 1,
      files: [{ path: "/repo/src/created.ts", rel: "src/created.ts", op: "add", added: 1, removed: 0 }],
    });
    assert.equal(sent()[1].action, "revert_turn");
    assert.equal(sent()[1].payload.msg_id, "m-sole");
    await answer(view, sent()[1], { session_id: "s-sole", msg_id: "m-sole", status: "committed", errors: [] });
    assert.equal(view.container.querySelector(".tl-inline-diff-section").getAttribute("data-decision"), "reverted");
    await view.unmount();

    // Case B: multi-file turn with created file -> does NOT call revert_turn (protects sibling files).
    sent().length = 0;
    toasts().length = 0;
    view = await render(h(InlineEditDiff, { block: writeBlock, sessionId: "s-multi", assistantMsgId: "m-multi" }));
    await view.act(() => view.container.querySelector('[aria-label="Revert file"]').click());
    await answer(view, sent()[0], {
      session_id: "s-multi",
      assistant_msg_id: "m-multi",
      scope: "turn",
      status: "ready",
      snapshot_id: "snap-multi",
      file_count: 2,
      files: [
        { path: "/repo/src/created.ts", rel: "src/created.ts", op: "add", added: 1, removed: 0 },
        { path: "/repo/src/sibling.ts", rel: "src/sibling.ts", op: "modify", added: 2, removed: 1 },
      ],
    });
    assert.equal(sent().some((req) => req.action === "revert_turn"), false);
    assert.match(toasts().at(-1).message, /turn card or Review/i);
    assert.equal(view.container.querySelector(".tl-inline-diff-section").getAttribute("data-decision"), null);
  });

  test("reverts multi-hunk immutable turn diff in reverse order without re-fetching, supports multi-hunk Undo, and rolls back on mid-file conflict", async () => {
    const block = {
      type: "tool",
      tool: "edit",
      input: JSON.stringify({ file_path: "/repo/src/multi.ts", old_string: "a", new_string: "b" }),
      state: "done",
    };
    const twoHunkDiff = [
      "--- a/src/multi.ts",
      "+++ b/src/multi.ts",
      "@@ -1,1 +1,1 @@",
      "-firstOld",
      "+firstNew",
      "@@ -20,1 +20,1 @@",
      "-secondOld",
      "+secondNew",
    ].join("\n");

    // Success path: 2 hunks reverted in reverse order (line 20 then line 1) with single diff read.
    view = await render(h(InlineEditDiff, { block, sessionId: "s-mh", assistantMsgId: "m-mh" }));
    await view.act(() => view.container.querySelector('[aria-label="Revert file"]').click());
    await answer(view, sent()[0], {
      session_id: "s-mh",
      assistant_msg_id: "m-mh",
      scope: "turn",
      status: "ready",
      snapshot_id: "snap-mh",
      file_count: 2,
      files: [
        { path: "/repo/src/multi.ts", rel: "src/multi.ts", op: "modify", added: 2, removed: 2 },
        { path: "/repo/src/other.ts", rel: "src/other.ts", op: "modify", added: 1, removed: 0 },
      ],
    });
    await answer(view, sent()[1], {
      session_id: "s-mh",
      scope: "turn",
      path: "/repo/src/multi.ts",
      snapshot_id: "snap-mh",
      diff_state: "available",
      diff: twoHunkDiff,
    });
    assert.equal(sent()[2].action, "review_revert_hunk");
    assert.equal(sent()[2].payload.hunk.new_start, 20, "reverts bottom hunk first");
    const undo2 = { new_start: 20, old_lines: ["secondNew"], new_lines: ["secondOld"], text_digest: "d2" };
    await answer(view, sent()[2], { status: "ready", undo: undo2 });

    // Must proceed straight to hunk[0] (line 1) WITHOUT re-fetching the immutable turn diff.
    assert.equal(sent()[3].action, "review_revert_hunk");
    assert.equal(sent()[3].payload.hunk.new_start, 1, "reverts top hunk second");
    assert.equal(sent().filter((r) => r.action === "review_file_diff").length, 1);
    const undo1 = { new_start: 1, old_lines: ["firstNew"], new_lines: ["firstOld"], text_digest: "d1" };
    await answer(view, sent()[3], { status: "ready", undo: undo1 });

    assert.equal(view.container.querySelector(".tl-inline-diff-section").getAttribute("data-decision"), "reverted");
    // Multi-hunk Undo replays LIFO: undo1 then undo2.
    const toast = toasts().at(-1);
    assert.equal(toast.action.label, "Undo");
    await view.act(() => toast.action.run());
    assert.equal(sent()[4].payload.undo, true);
    assert.equal(sent()[4].payload.hunk.new_start, 1);
    await answer(view, sent()[4], { status: "ready" });
    assert.equal(sent()[5].payload.undo, true);
    assert.equal(sent()[5].payload.hunk.new_start, 20);
    await answer(view, sent()[5], { status: "ready" });
    assert.equal(view.container.querySelector(".tl-inline-diff-section").getAttribute("data-decision"), null);
    await view.unmount();

    // Mid-file conflict rollback: hunk[1] succeeds, hunk[0] conflicts -> hunk[1] is automatically rolled back.
    sent().length = 0;
    toasts().length = 0;
    view = await render(h(InlineEditDiff, { block, sessionId: "s-rb", assistantMsgId: "m-rb" }));
    await view.act(() => view.container.querySelector('[aria-label="Revert file"]').click());
    await answer(view, sent()[0], {
      session_id: "s-rb",
      assistant_msg_id: "m-rb",
      scope: "turn",
      status: "ready",
      snapshot_id: "snap-rb",
      file_count: 1,
      files: [{ path: "/repo/src/multi.ts", rel: "src/multi.ts", op: "modify", added: 2, removed: 2 }],
    });
    await answer(view, sent()[1], {
      session_id: "s-rb",
      scope: "turn",
      path: "/repo/src/multi.ts",
      snapshot_id: "snap-rb",
      diff_state: "available",
      diff: twoHunkDiff,
    });
    await answer(view, sent()[2], { status: "ready", undo: undo2 });
    await answer(view, sent()[3], { status: "conflict", error: "changed" });
    // Rollback call must undo hunk[1].
    assert.equal(sent()[4].action, "review_revert_hunk");
    assert.equal(sent()[4].payload.undo, true);
    assert.deepEqual(sent()[4].payload.hunk, undo2);
    await answer(view, sent()[4], { status: "ready" });
    assert.equal(view.container.querySelector(".tl-inline-diff-section").getAttribute("data-decision"), null);
  });

  test("paginates multi-page review_scope and stitches continued review_file_diff pages cleanly", async () => {
    const stitched = stitchDiffPages([
      { diff: "--- a/big.ts\n+++ b/big.ts\n@@ -1,2 +1,2 @@\n-old1\n+new1", continued: false },
      { diff: "@@ -2,1 +2,1 @@\n-old2\n+new2", continued: true },
    ]);
    assert.equal(stitched, "--- a/big.ts\n+++ b/big.ts\n@@ -1,2 +1,2 @@\n-old1\n+new1\n-old2\n+new2");

    const block = {
      type: "tool",
      tool: "edit",
      input: JSON.stringify({ file_path: "/repo/src/page2.ts", old_string: "old1", new_string: "new1" }),
      state: "done",
    };
    view = await render(h(InlineEditDiff, { block, sessionId: "s-pg", assistantMsgId: "m-pg" }));
    await view.act(() => view.container.querySelector('[aria-label="Revert file"]').click());

    // Scope page 1 lacks target and carries next_cursor.
    await answer(view, sent()[0], {
      session_id: "s-pg",
      assistant_msg_id: "m-pg",
      scope: "turn",
      status: "ready",
      snapshot_id: "snap-pg",
      file_count: 102,
      next_cursor: "100",
      files: [{ path: "/repo/src/other.ts", rel: "src/other.ts", op: "modify", added: 1, removed: 0 }],
    });
    assert.equal(sent()[1].action, "review_scope");
    assert.equal(sent()[1].payload.cursor, "100");
    await answer(view, sent()[1], {
      session_id: "s-pg",
      assistant_msg_id: "m-pg",
      scope: "turn",
      status: "ready",
      snapshot_id: "snap-pg",
      file_count: 102,
      next_cursor: null,
      files: [{ path: "/repo/src/page2.ts", rel: "src/page2.ts", op: "modify", added: 2, removed: 2 }],
    });

    // Diff page 1 splits a 2-line hunk across pages (`continued: true` on page 2).
    assert.equal(sent()[2].action, "review_file_diff");
    await answer(view, sent()[2], {
      session_id: "s-pg",
      scope: "turn",
      path: "/repo/src/page2.ts",
      snapshot_id: "snap-pg",
      diff_state: "available",
      diff: "--- a/src/page2.ts\n+++ b/src/page2.ts\n@@ -1,2 +1,2 @@\n-old1\n+new1",
      next_cursor: 5,
      continued: false,
    });
    assert.equal(sent()[3].action, "review_file_diff");
    assert.equal(sent()[3].payload.cursor, "5");
    await answer(view, sent()[3], {
      session_id: "s-pg",
      scope: "turn",
      path: "/repo/src/page2.ts",
      snapshot_id: "snap-pg",
      diff_state: "available",
      diff: "@@ -2,1 +2,1 @@\n-old2\n+new2",
      next_cursor: null,
      continued: true,
    });

    assert.equal(sent()[4].action, "review_revert_hunk");
    assert.deepEqual(sent()[4].payload.hunk, {
      new_start: 1,
      old_lines: ["old1", "old2"],
      new_lines: ["new1", "new2"],
    });
    await answer(view, sent()[4], { status: "ready" });
    assert.equal(view.container.querySelector(".tl-inline-diff-section").getAttribute("data-decision"), "reverted");
  });

  test("revert_turn conflict/unavailable with empty errors never marks Reverted, and sibling edit blocks stay synced", async () => {
    const writeBlock = {
      type: "tool",
      tool: "write",
      input: JSON.stringify({ file_path: "/repo/src/c.ts", content: "export const c = 1;\n" }),
      state: "done",
    };
    view = await render(h(InlineEditDiff, { block: writeBlock, sessionId: "s-cf", assistantMsgId: "m-cf" }));
    await view.act(() => view.container.querySelector('[aria-label="Revert file"]').click());
    await answer(view, sent()[0], {
      session_id: "s-cf",
      assistant_msg_id: "m-cf",
      scope: "turn",
      status: "ready",
      snapshot_id: "snap-cf",
      file_count: 1,
      files: [{ path: "/repo/src/c.ts", rel: "src/c.ts", op: "add", added: 1, removed: 0 }],
    });
    await answer(view, sent()[1], {
      session_id: "s-cf",
      msg_id: "m-cf",
      status: "conflict",
      conflicts: ["/repo/src/c.ts"],
      errors: [],
    });
    assert.equal(view.container.querySelector(".tl-inline-diff-section").getAttribute("data-decision"), null);
    await view.unmount();

    // Sibling edit blocks for the same file in one turn sync reactively via useSyncExternalStore.
    const edit1 = {
      type: "tool",
      tool: "edit",
      input: JSON.stringify({ file_path: "/repo/src/shared.ts", old_string: "x", new_string: "y" }),
      state: "done",
    };
    const edit2 = {
      type: "tool",
      tool: "edit",
      input: JSON.stringify({ file_path: "/repo/src/shared.ts", old_string: "p", new_string: "q" }),
      state: "done",
    };
    view = await render(h("div", null,
      h(InlineEditDiff, { block: edit1, sessionId: "s-sync", assistantMsgId: "m-sync" }),
      h(InlineEditDiff, { block: edit2, sessionId: "s-sync", assistantMsgId: "m-sync" }),
    ));
    const sections = [...view.container.querySelectorAll(".tl-inline-diff-section")];
    assert.equal(sections.length, 2);
    await view.act(() => sections[0].querySelector('[aria-label="Keep changes"]').click());
    assert.equal(sections[0].getAttribute("data-decision"), "kept");
    assert.equal(sections[1].getAttribute("data-decision"), "kept", "sibling edit block syncs Kept immediately");
  });
});
