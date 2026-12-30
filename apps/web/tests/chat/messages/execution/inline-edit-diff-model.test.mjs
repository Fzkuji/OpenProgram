// Pure unit tests for inline edit/write/apply_patch diff generation,
// summary counts, structured diff payloads, edge cases, and size bounds.
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  buildInlineEditDiff,
  buildUnifiedDiffFromStrings,
  countRenderedDiffRows,
  extractStructuredDiff,
  formatInlineDiffCopyText,
  INLINE_DIFF_HARD_LINE_CAP,
  INLINE_DIFF_MAX_CHARS,
} from "../../../../components/chat/messages/execution/inline-edit-diff-model.ts";
import { inlineEditSummary } from "../../../../components/chat/messages/execution/tool-group-summary.ts";
import { parseUnifiedDiff } from "../../../../components/chat/messages/turn-files/unified-diff-parse.ts";

const en = (english) => english;
const tool = (name, args, extra = {}) => ({
  type: "tool",
  tool: name,
  tool_call_id: `tc-${name}`,
  input: typeof args === "string" ? args : JSON.stringify(args),
  state: "done",
  ...extra,
});

describe("buildUnifiedDiffFromStrings", () => {
  test("produces context-collapsed hunks with accurate counts for multi-region edits", () => {
    const before = Array.from({ length: 20 }, (_, i) => `line ${i + 1}`).join("\n");
    const afterLines = Array.from({ length: 20 }, (_, i) => `line ${i + 1}`);
    afterLines[1] = "line 2 updated";
    afterLines[17] = "line 18 updated";
    afterLines.splice(18, 0, "line 18.5 inserted");
    const after = afterLines.join("\n");

    const built = buildUnifiedDiffFromStrings(before, after, { contextLines: 2 });
    assert.ok(built);
    assert.equal(built.added, 3);
    assert.equal(built.removed, 2);
    assert.equal(built.capped, false);

    const parsed = parseUnifiedDiff(built.diff);
    const hunks = parsed.filter((row) => row.kind === "hunk");
    assert.equal(hunks.length, 2, "far-apart edits collapse into two separate hunks");
    assert.equal(parsed.filter((row) => row.kind === "add").length, 3);
    assert.equal(parsed.filter((row) => row.kind === "del").length, 2);
  });

  test("returns null for identical or empty strings", () => {
    assert.equal(buildUnifiedDiffFromStrings("same\nline", "same\nline"), null);
    assert.equal(buildUnifiedDiffFromStrings("", ""), null);
  });

  test("falls back cleanly without hanging when middle section exceeds LCS cell cap", () => {
    const before = Array.from({ length: 420 }, (_, i) => `old_${i}`).join("\n");
    const after = Array.from({ length: 420 }, (_, i) => `new_${i}`).join("\n");
    const built = buildUnifiedDiffFromStrings(before, after);
    assert.ok(built);
    assert.equal(built.added, 420);
    assert.equal(built.removed, 420);
    assert.equal(built.capped, true, "841 lines exceed INLINE_DIFF_HARD_LINE_CAP");
    assert.equal(built.renderedLines, INLINE_DIFF_HARD_LINE_CAP);
    assert.equal(built.totalLines, 841);
  });
});

describe("buildInlineEditDiff and inlineEditSummary", () => {
  test("edit with old_string/new_string builds unnumbered diff, AST symbol range adds real line numbers, and replace_all scales counts", () => {
    const basic = tool("edit", {
      file_path: "/repo/src/app.ts",
      old_string: "const a = 1;\nconst b = 2;\n",
      new_string: "const a = 1;\nconst b = 3;\nconst c = 4;\n",
    }, { result: "Edited /repo/src/app.ts (1 replacement)" });

    const summary = inlineEditSummary(basic, en);
    assert.deepEqual(summary, { hasDiff: true, added: 2, removed: 1 });

    const diff = buildInlineEditDiff(basic);
    assert.ok(diff);
    assert.equal(diff.tool, "edit");
    assert.equal(diff.added, 2);
    assert.equal(diff.removed, 1);
    assert.equal(diff.sections.length, 1);
    assert.equal(diff.sections[0].numbered, false);
    assert.equal(diff.sections[0].path, "/repo/src/app.ts");

    const astEdit = tool("edit", {
      file_path: "/repo/src/worker.py",
      symbol: "Runner.step",
      old_string: "",
      new_string: "def step(self):\n    return True\n",
    }, { result: "Edited /repo/src/worker.py (1 replacement (AST symbol Runner.step lines 42-48))" });

    const astSummary = inlineEditSummary(astEdit, en);
    assert.deepEqual(astSummary, { hasDiff: true, added: 2, removed: null });
    const astDiff = buildInlineEditDiff(astEdit);
    assert.ok(astDiff);
    assert.equal(astDiff.sections[0].numbered, true);
    assert.equal(astDiff.sections[0].symbol, "Runner.step");
    assert.match(astDiff.sections[0].diff, /^@@ -41,0 \+42,2 @@ Runner\.step/);

    const replaceAll = tool("edit", {
      file_path: "/repo/src/constants.ts",
      old_string: "OLD_NAME",
      new_string: "NEW_NAME",
      replace_all: true,
    }, { result: "Edited /repo/src/constants.ts (4 replacements)" });
    const repDiff = buildInlineEditDiff(replaceAll);
    assert.ok(repDiff);
    assert.equal(repDiff.added, 4);
    assert.equal(repDiff.removed, 4);
    assert.equal(repDiff.sections[0].replacements, 4);
  });

  test("write with content builds numbered added-lines diff; binary source_path and empty content fall back to null", () => {
    const written = tool("write", {
      file_path: "/repo/src/new.ts",
      content: "export const ok = true;\nexport const n = 1;\n",
    }, { result: "Wrote 44 bytes to /repo/src/new.ts" });

    assert.deepEqual(inlineEditSummary(written, en), { hasDiff: true, added: 2, removed: null });
    const diff = buildInlineEditDiff(written);
    assert.ok(diff);
    assert.equal(diff.tool, "write");
    assert.equal(diff.added, 2);
    assert.equal(diff.removed, null);
    assert.equal(diff.sections[0].numbered, true);
    const parsed = parseUnifiedDiff(diff.sections[0].diff);
    assert.deepEqual(
      parsed.filter((r) => r.kind === "add").map((r) => [r.newNo, r.text]),
      [["1", "+export const ok = true;"], ["2", "+export const n = 1;"]],
    );

    const staged = tool("write", { file_path: "/repo/out.pdf", source_path: "/tmp/staged.pdf" });
    assert.equal(inlineEditSummary(staged, en)?.hasDiff, false);
    assert.equal(buildInlineEditDiff(staged), null);

    const empty = tool("write", { file_path: "/repo/empty.txt", content: "" });
    assert.equal(inlineEditSummary(empty, en)?.hasDiff, false);
    assert.equal(buildInlineEditDiff(empty), null);
  });

  test("apply_patch parses Codex Add/Update/Move/Delete multi-file patches including tricky --- deletions", () => {
    const patch = [
      "*** Begin Patch",
      "*** Add File: /repo/src/created.ts",
      "+export const created = 1;",
      "+export const two = 2;",
      "*** Update File: /repo/docs/guide.md",
      "*** Move to: /repo/docs/guide-v2.md",
      "@@ section title",
      " intro",
      "---- horizontal rule",
      "-old paragraph",
      "+new paragraph",
      "+extra line",
      "*** Delete File: /repo/src/obsolete.ts",
      "*** End Patch",
    ].join("\n");

    const block = tool("apply_patch", { patch });
    const summary = inlineEditSummary(block, en);
    assert.deepEqual(summary, {
      hasDiff: true,
      added: 4,
      removed: null,
      target: "3 files",
    });

    const diff = buildInlineEditDiff(block);
    assert.ok(diff);
    assert.equal(diff.sections.length, 3);
    assert.equal(diff.sections[0].op, "create");
    assert.equal(diff.sections[0].numbered, true);
    assert.equal(diff.sections[0].added, 2);

    const updated = diff.sections[1];
    assert.equal(updated.op, "rename");
    assert.equal(updated.moveTo, "/repo/docs/guide-v2.md");
    assert.equal(updated.numbered, false);
    assert.equal(updated.added, 2);
    assert.equal(updated.removed, 2);
    const updatedRows = parseUnifiedDiff(updated.diff);
    assert.equal(
      updatedRows.filter((row) => row.kind === "del").length,
      2,
      "line starting with '----' stays classified as a deletion inside normalized hunk",
    );

    const deleted = diff.sections[2];
    assert.equal(deleted.op, "delete");
    assert.equal(deleted.diff, "");
    assert.equal(deleted.added, null);
    assert.equal(deleted.removed, null);
    assert.equal(diff.added, 4, "expanded summary agrees with collapsed +4 across Add + Update + Delete");
    assert.equal(diff.removed, null);

    const addPlusDelete = tool("apply_patch", {
      patch: [
        "*** Begin Patch",
        "*** Add File: /repo/a.ts",
        "+one",
        "*** Delete File: /repo/b.ts",
        "*** End Patch",
      ].join("\n"),
    });
    assert.deepEqual(inlineEditSummary(addPlusDelete, en), {
      hasDiff: true,
      added: 1,
      removed: null,
      target: "2 files",
    });
    const addDelDiff = buildInlineEditDiff(addPlusDelete);
    assert.ok(addDelDiff);
    assert.equal(addDelDiff.added, 1);
    assert.equal(addDelDiff.removed, null);
    assert.equal(addDelDiff.sections[1].added, null);

    const deleteOnly = tool("apply_patch", {
      patch: "*** Begin Patch\n*** Delete File: /repo/only.ts\n*** End Patch",
    });
    assert.equal(inlineEditSummary(deleteOnly, en)?.added, null);
    assert.equal(buildInlineEditDiff(deleteOnly)?.added, null);
  });

  test("apply_patch and structured result payloads parse standard git unified diffs", () => {
    const gitDiff = [
      "diff --git a/src/a.ts b/src/a.ts",
      "--- a/src/a.ts",
      "+++ b/src/a.ts",
      "@@ -10,3 +10,4 @@ function a()",
      " const x = 1;",
      "-return x;",
      "+const y = 2;",
      "+return x + y;",
    ].join("\n");

    const patchBlock = tool("apply_patch", { patch: gitDiff });
    assert.equal(inlineEditSummary(patchBlock, en)?.hasDiff, true);
    const patchDiff = buildInlineEditDiff(patchBlock);
    assert.ok(patchDiff);
    assert.equal(patchDiff.sections.length, 1);
    assert.equal(patchDiff.sections[0].path, "src/a.ts");
    assert.equal(patchDiff.sections[0].numbered, true);
    assert.equal(patchDiff.added, 2);
    assert.equal(patchDiff.removed, 1);

    const jsonResult = JSON.stringify({ ok: true, diff: gitDiff });
    assert.equal(extractStructuredDiff(jsonResult), gitDiff);
    const editFromResult = tool("edit", { file_path: "/repo/src/a.ts" }, { result: jsonResult });
    assert.equal(inlineEditSummary(editFromResult, en)?.hasDiff, true);
    const parsedFromResult = buildInlineEditDiff(editFromResult);
    assert.ok(parsedFromResult);
    assert.equal(parsedFromResult.added, 2);
    assert.equal(parsedFromResult.removed, 1);

    const renamedDiff = [
      "diff --git a/src/old.ts b/src/new.ts",
      "--- a/src/old.ts",
      "+++ b/src/new.ts",
      "@@ -1,2 +1,2 @@",
      "-export const oldName = 1;",
      "+export const newName = 1;",
      " export const keep = 2;",
    ].join("\n");
    const renamed = buildInlineEditDiff(tool("apply_patch", { patch: renamedDiff }));
    assert.ok(renamed);
    assert.equal(renamed.sections.length, 1);
    assert.equal(renamed.sections[0].op, "rename");
    assert.equal(renamed.sections[0].path, "src/old.ts");
    assert.equal(renamed.sections[0].moveTo, "src/new.ts");
    assert.match(formatInlineDiffCopyText(renamed), /^--- src\/old\.ts\n\+\+\+ src\/new\.ts\n@@/);
  });

  test("bounds huge write diffs by line cap and char cap while reporting full line count", () => {
    const hugeLines = Array.from({ length: 1200 }, (_, i) => `export const line_${i} = ${i};`).join("\n");
    const block = tool("write", { file_path: "/repo/big.ts", content: hugeLines });
    const diff = buildInlineEditDiff(block);
    assert.ok(diff);
    assert.equal(diff.capped, true);
    assert.equal(diff.added, 1200);
    assert.equal(diff.sections[0].totalLines, 1201);
    assert.equal(diff.sections[0].renderedLines, INLINE_DIFF_HARD_LINE_CAP);
    assert.equal(countRenderedDiffRows(diff.sections[0].diff), INLINE_DIFF_HARD_LINE_CAP);

    const longLineContent = Array.from({ length: 20 }, (_, i) => `// ${i} ${"x".repeat(5000)}`).join("\n");
    const charCapped = buildInlineEditDiff(tool("write", { file_path: "/repo/wide.ts", content: longLineContent }));
    assert.ok(charCapped);
    assert.equal(charCapped.capped, true);
    assert.ok(charCapped.sections[0].diff.length <= INLINE_DIFF_MAX_CHARS);

    const singleOversizedLine = "x".repeat(80_000);
    const singleCapped = buildInlineEditDiff(tool("write", { file_path: "/repo/bundle.min.js", content: singleOversizedLine }));
    assert.ok(singleCapped);
    assert.equal(singleCapped.capped, true);
    assert.equal(singleCapped.sections[0].renderedLines, 2, "keeps hunk header plus truncated body line");
    assert.ok(singleCapped.sections[0].diff.length <= INLINE_DIFF_MAX_CHARS);
    assert.equal(parseUnifiedDiff(singleCapped.sections[0].diff).filter((r) => r.kind === "add").length, 1);
    assert.match(singleCapped.sections[0].diff, /…$/);
  });

  test("handles missing/empty inputs, non-edit tools, and failed/pending states gracefully", () => {
    assert.equal(inlineEditSummary(tool("bash", { command: "ls" }), en), null);
    assert.equal(buildInlineEditDiff(tool("bash", { command: "ls" })), null);
    assert.equal(buildInlineEditDiff(tool("edit", "{not json")), null);
    assert.equal(buildInlineEditDiff(tool("edit", { file_path: "/a.ts", old_string: "x", new_string: "x" })), null);
    assert.equal(inlineEditSummary(tool("edit", { file_path: "/a.ts", old_string: "x", new_string: "x" }), en)?.hasDiff, false);
    const crlfOnly = tool("edit", { file_path: "/a.ts", old_string: "a\r\nb", new_string: "a\nb" });
    assert.equal(inlineEditSummary(crlfOnly, en)?.hasDiff, false, "CRLF-only edit agrees between summary and builder");
    assert.equal(buildInlineEditDiff(crlfOnly), null);
    assert.equal(inlineEditSummary(tool("apply_patch", { patch: "*** Update File: /repo/empty.py" }), en)?.hasDiff, false);
    assert.equal(buildInlineEditDiff(tool("apply_patch", { patch: "*** Update File: /repo/empty.py" })), null);

    const failedEdit = tool("edit", {
      file_path: "/repo/src/x.ts",
      old_string: "a",
      new_string: "b",
    }, { state: "failed", result: "Error: old_string not found" });
    assert.deepEqual(inlineEditSummary(failedEdit, en), { hasDiff: true, added: null, removed: null });
    assert.equal(buildInlineEditDiff(failedEdit)?.statusNote, "not_applied");

    const waitingEdit = tool("edit", {
      file_path: "/repo/src/x.ts",
      old_string: "a",
      new_string: "b",
    }, { state: "waiting", reason: "approval" });
    assert.equal(buildInlineEditDiff(waitingEdit)?.statusNote, "pending");
  });

  test("formatInlineDiffCopyText includes file headers and diff body", () => {
    const diff = buildInlineEditDiff(tool("edit", {
      file_path: "/repo/src/a.ts",
      old_string: "a",
      new_string: "b",
    }));
    const text = formatInlineDiffCopyText(diff);
    assert.match(text, /^--- \/repo\/src\/a\.ts\n\+\+\+ \/repo\/src\/a\.ts\n@@/);
    assert.match(text, /\n-a\n\+b$/);
  });
});
