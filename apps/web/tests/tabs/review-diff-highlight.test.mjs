// Unit & DOM tests for diff enhancements:
// 1. Bounded intra-line word-diff pairing & O(1) oversized/minified fallbacks.
// 2. Lazy highlight.js syntax highlighting by file extension (zero load for
//    plain text, hunk-isolated old/new highlighting, lossless word-diff merge).
// 3. Zero-state-hover rendering in ReviewDiff (0 React commits across pointer
//    hover/focus movement, pure CSS :hover/:focus-within reveal, keyboard a11y).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";

import {
  canSyntaxHighlightPath,
  computeDiffWordHighlights,
  computeWordDiffRanges,
  highlightDiffRows,
  inferDiffFilePath,
  MAX_SYNTAX_HIGHLIGHT_LINE_LEN,
  MAX_SYNTAX_HIGHLIGHT_LINES,
  MAX_WORD_DIFF_LINE_LEN,
  MAX_WORD_DIFF_PAIRS,
  mergeSyntaxAndWordDiff,
  parseHljsHtmlToRuns,
} from "../../components/chat/messages/turn-files/diff-highlight.ts";
import { parseUnifiedDiff } from "../../components/chat/messages/turn-files/unified-diff-parse.ts";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": "const t = (key) => key; const text = (en) => en; const value = { t, text, locale: 'en' }; export const useTranslation = () => value; export const translateText = text;",
  },
  replace: {
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
  },
});
installDom();

const { createElement: h, Profiler } = await import("react");
const { ReviewDiff } = await import("../../components/center-tabs/review/review-diff.tsx");
const { UnifiedDiff } = await import("../../components/chat/messages/turn-files/unified-diff.tsx");
const { resetDiffHighlighterForTest } = await import("../../components/chat/messages/turn-files/use-diff-highlight.tsx");

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
});

async function flushLazy(ticks = 6) {
  for (let i = 0; i < ticks; i += 1) {
    await view.act(async () => {
      await Promise.resolve();
    });
  }
}

describe("Bounded intra-line word diff & path inference", () => {
  test("highlights single changed token precisely on paired lines", () => {
    const oldLine = "const timeout = 1000;";
    const newLine = "const timeout = 5000;";
    const res = computeWordDiffRanges(oldLine, newLine);
    assert.ok(res);
    assert.deepEqual(
      res.oldRanges.map((r) => oldLine.slice(r.start, r.end)),
      ["1000"],
    );
    assert.deepEqual(
      res.newRanges.map((r) => newLine.slice(r.start, r.end)),
      ["5000"],
    );
  });

  test("handles CJK single-character edits and indentation-only edits cleanly", () => {
    const oldZh = "审阅文件列表排序方式";
    const newZh = "审阅文件列表筛选方式";
    const zhRes = computeWordDiffRanges(oldZh, newZh);
    assert.ok(zhRes);
    assert.deepEqual(zhRes.oldRanges.map((r) => oldZh.slice(r.start, r.end)), ["排序"]);
    assert.deepEqual(zhRes.newRanges.map((r) => newZh.slice(r.start, r.end)), ["筛选"]);

    const wsRes = computeWordDiffRanges("  return value;", "    return value;");
    assert.ok(wsRes);
    assert.deepEqual(wsRes.oldRanges.map((r) => "  return value;".slice(r.start, r.end)), ["  "]);
    assert.deepEqual(wsRes.newRanges.map((r) => "    return value;".slice(r.start, r.end)), ["    "]);
  });

  test("skips noisy word-diff marks when lines are unrelated", () => {
    assert.equal(
      computeWordDiffRanges(
        "import { legacyHelper } from './deprecated';",
        "export function renderCanvas(ctx: CanvasRenderingContext2D) {",
      ),
      null,
    );
  });

  test("degrades cleanly in O(1) on 80KB single-line / minified lines and enforces length boundary", () => {
    const hugeOld = `const a="${"x".repeat(80_000)}";`;
    const hugeNew = `const a="${"y".repeat(80_000)}";`;
    const t0 = performance.now();
    assert.equal(computeWordDiffRanges(hugeOld, hugeNew), null);
    assert.ok(performance.now() - t0 < 20, "80KB line guard must return in O(1)");

    const pad = "word ".repeat(96);
    const okOld = `const v = "${pad}old";`.padEnd(MAX_WORD_DIFF_LINE_LEN, " ");
    const okNew = `const v = "${pad}new";`.padEnd(MAX_WORD_DIFF_LINE_LEN, " ");
    assert.equal(okOld.length, MAX_WORD_DIFF_LINE_LEN);
    const boundaryRes = computeWordDiffRanges(okOld, okNew);
    assert.ok(boundaryRes, "line exactly at MAX_WORD_DIFF_LINE_LEN still diffs");
    assert.deepEqual(boundaryRes.oldRanges.map((r) => okOld.slice(r.start, r.end)), ["old"]);
    assert.deepEqual(boundaryRes.newRanges.map((r) => okNew.slice(r.start, r.end)), ["new"]);

    const overOld = `${okOld}x`;
    const overNew = `${okNew}y`;
    assert.equal(overOld.length, MAX_WORD_DIFF_LINE_LEN + 1);
    assert.equal(computeWordDiffRanges(overOld, overNew), null, "line above MAX_WORD_DIFF_LINE_LEN degrades to plain");
  });

  test("handles high-token punctuation lines via DP cell cap without stalling", () => {
    const denseOld = "a,".repeat(120) + "old" + ",b".repeat(120);
    const denseNew = "a,".repeat(120) + "new" + ",b".repeat(120);
    assert.ok(denseOld.length <= MAX_WORD_DIFF_LINE_LEN);
    const t0 = performance.now();
    const res = computeWordDiffRanges(denseOld, denseNew);
    assert.ok(performance.now() - t0 < 50);
    assert.ok(res);
    assert.deepEqual(res.oldRanges.map((r) => denseOld.slice(r.start, r.end)), ["old"]);
    assert.deepEqual(res.newRanges.map((r) => denseNew.slice(r.start, r.end)), ["new"]);
  });

  test("pairs uneven change blocks by similarity and preserves EOF no-newline pairing", () => {
    const unevenDiff = [
      "@@ -1,2 +1,3 @@",
      " keep();",
      "-const retries = 3;",
      "+// Retry up to 5 times",
      "+const retries = 5;",
    ].join("\n");
    const unevenRows = parseUnifiedDiff(unevenDiff);
    const unevenMap = computeDiffWordHighlights(unevenRows);
    assert.ok(unevenMap.has(2), "deleted line paired");
    assert.equal(unevenMap.has(3), false, "unrelated added comment skipped");
    assert.ok(unevenMap.has(4), "matching added line paired");
    assert.deepEqual(
      unevenMap.get(4).map((r) => unevenRows[4].text.slice(1).slice(r.start, r.end)),
      ["5"],
    );

    const eofDiff = [
      "@@ -1 +1 @@",
      "-const done = false;",
      "\\ No newline at end of file",
      "+const done = true;",
      "\\ No newline at end of file",
    ].join("\n");
    const eofRows = parseUnifiedDiff(eofDiff);
    const eofMap = computeDiffWordHighlights(eofRows);
    assert.deepEqual(
      eofMap.get(1).map((r) => eofRows[1].text.slice(1).slice(r.start, r.end)),
      ["false"],
    );
    assert.deepEqual(
      eofMap.get(3).map((r) => eofRows[3].text.slice(1).slice(r.start, r.end)),
      ["true"],
    );
  });

  test("caps total word-diffed line pairs at MAX_WORD_DIFF_PAIRS", () => {
    const count = MAX_WORD_DIFF_PAIRS + 40;
    const lines = [`@@ -1,${count} +1,${count} @@`];
    for (let i = 0; i < count; i += 1) {
      lines.push(`-const item_${i} = ${i};`);
      lines.push(`+const item_${i} = ${i + 1};`);
    }
    const rows = parseUnifiedDiff(lines.join("\n"));
    const map = computeDiffWordHighlights(rows);
    assert.equal(map.size, MAX_WORD_DIFF_PAIRS * 2);
  });

  test("inferDiffFilePath and canSyntaxHighlightPath handle git headers and extensions", () => {
    assert.equal(inferDiffFilePath("--- a/src/a.ts [index-to-worktree]\n+++ b/src/a.ts [index-to-worktree]\n@@ -1 +1 @@"), "src/a.ts");
    assert.equal(inferDiffFilePath("--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@"), "old.py");
    assert.equal(inferDiffFilePath("diff --git a/Dockerfile b/Dockerfile\n@@ -1 +1 @@"), "Dockerfile");
    assert.equal(inferDiffFilePath("@@ -1 +1 @@\n-a\n+b"), null);

    assert.equal(canSyntaxHighlightPath("src/app.tsx"), true);
    assert.equal(canSyntaxHighlightPath("Makefile"), true);
    assert.equal(canSyntaxHighlightPath("notes.txt"), false);
    assert.equal(canSyntaxHighlightPath(""), false);
  });

  test("parseHljsHtmlToRuns and mergeSyntaxAndWordDiff preserve entities and split spans cleanly", () => {
    const html = '<span class="hljs-keyword">const</span> msg = <span class="hljs-string">&quot;hello &lt;world&gt; &amp; friends&quot;</span>;';
    const runs = parseHljsHtmlToRuns(html);
    const plain = runs.map((r) => r.text).join("");
    assert.equal(plain, 'const msg = "hello <world> & friends";');
    assert.equal(runs[0].className, "hljs-keyword");
    assert.equal(runs[2].className, "hljs-string");

    const wordStart = plain.indexOf("world");
    const merged = mergeSyntaxAndWordDiff(plain, runs, [{ start: wordStart, end: wordStart + 5 }]);
    assert.equal(merged.map((s) => s.text).join(""), plain, "merge is lossless");
    const changed = merged.filter((s) => s.changed);
    assert.equal(changed.length, 1);
    assert.equal(changed[0].text, "world");
    assert.equal(changed[0].className, "hljs-string", "syntax token class survives inside changed range");
  });
});

describe("Lazy syntax highlighting & bounded highlightDiffRows", () => {
  test("highlightDiffRows highlights old/new sides per hunk and skips oversized lines", async () => {
    const mod = await import("../../lib/documents/code-highlighter.ts");
    const diff = [
      "@@ -1,5 +1,5 @@",
      " /* header comment",
      "- * old note",
      "+ * new note",
      "  */",
      " const total = 42;",
    ].join("\n");
    const rows = parseUnifiedDiff(diff);
    const highlighted = highlightDiffRows(rows, "demo.ts", mod);
    assert.ok(highlighted);
    assert.ok(highlighted.get(2)?.some((r) => r.className?.includes("hljs-comment")), "deleted line stays comment");
    assert.ok(highlighted.get(3)?.some((r) => r.className?.includes("hljs-comment")), "added line stays comment");
    assert.ok(highlighted.get(5)?.some((r) => r.className?.includes("hljs-keyword")), "code line highlights keyword");

    // Single huge minified line > MAX_SYNTAX_HIGHLIGHT_LINE_LEN is skipped cleanly while normal lines still highlight.
    const hugeRowDiff = [
      "@@ -1,2 +1,2 @@",
      ` const minified = "${"z".repeat(MAX_SYNTAX_HIGHLIGHT_LINE_LEN + 200)}";`,
      "-const x = 1;",
      "+const x = 2;",
    ].join("\n");
    const hugeRows = parseUnifiedDiff(hugeRowDiff);
    const hugeHighlighted = highlightDiffRows(hugeRows, "bundle.js", mod);
    assert.ok(hugeHighlighted);
    assert.equal(hugeHighlighted.has(1), false, "oversized single line is omitted from hljs");
    assert.ok(hugeHighlighted.has(2) && hugeHighlighted.has(3), "normal lines still highlight");

    // Diff exceeding MAX_SYNTAX_HIGHLIGHT_LINES degrades cleanly to null.
    const manyRows = Array.from({ length: MAX_SYNTAX_HIGHLIGHT_LINES + 5 }, () => ({
      kind: "ctx",
      text: " const a = 1;",
    }));
    assert.equal(highlightDiffRows(manyRows, "many.ts", mod), null);
  });

  test("UnifiedDiff lazily highlights supported code, renders word-diff marks, and preserves exact textContent", async () => {
    resetDiffHighlighterForTest();
    const diff = [
      "@@ -1,2 +1,2 @@",
      "-const count = 1;",
      "+const count = 2;",
      " export default count;",
    ].join("\n");

    view = await render(h(UnifiedDiff, { diff, filePath: "src/counter.ts" }));
    // Word diff renders synchronously before syntax highlighting resolves.
    assert.equal(view.container.querySelector(".file-diff-word-del")?.textContent, "1");
    assert.equal(view.container.querySelector(".file-diff-word-add")?.textContent, "2");

    await flushLazy();
    assert.ok(view.container.querySelector(".file-diff-body.is-highlighted"), "applies highlighted class after lazy load");
    assert.ok(view.container.querySelector(".hljs-keyword"), "renders syntax token spans");
    assert.equal(view.container.querySelector(".file-diff-word-del")?.textContent, "1");
    assert.equal(view.container.querySelector(".file-diff-word-add")?.textContent, "2");

    const texts = [...view.container.querySelectorAll(".file-diff-text")].map((el) => el.textContent);
    assert.deepEqual(texts, [
      "@@ -1,2 +1,2 @@",
      "-const count = 1;",
      "+const count = 2;",
      " export default count;",
    ]);
  });

  test("UnifiedDiff does not trigger syntax highlighting for plain-text/unsupported files and skips 80KB minified lines", async () => {
    resetDiffHighlighterForTest();
    view = await render(h(UnifiedDiff, {
      diff: "@@ -1 +1 @@\n-plain old note\n+plain new note",
      filePath: "notes.txt",
    }));
    await flushLazy();
    assert.equal(view.container.querySelector(".file-diff-body.is-highlighted"), null);
    assert.equal(view.container.querySelector(".hljs-keyword"), null);
    assert.equal(view.container.querySelector(".file-diff-word-del")?.textContent, "old");
    assert.equal(view.container.querySelector(".file-diff-word-add")?.textContent, "new");
    await view.unmount();

    const huge = `-${"a".repeat(80_000)}\n+${"b".repeat(80_000)}`;
    const t0 = performance.now();
    view = await render(h(UnifiedDiff, { diff: `@@ -1 +1 @@\n${huge}`, filePath: "min.js" }));
    await flushLazy();
    assert.ok(performance.now() - t0 < 200);
    assert.equal(view.container.querySelector(".file-diff-word-add"), null);
    assert.equal(view.container.querySelector(".file-diff-word-del"), null);
    assert.equal(view.container.querySelector(".file-diff-body.is-highlighted"), null);
  });
});

describe("ReviewDiff zero-state-hover performance & accessibility", () => {
  test("hovering and focusing across a large diff triggers zero React re-renders and preserves keyboard actions", async () => {
    const lineCount = 120;
    const diffLines = ["--- a/src/large.ts", "+++ b/src/large.ts", `@@ -1,${lineCount} +1,${lineCount} @@`];
    for (let i = 1; i <= lineCount; i += 1) {
      diffLines.push(i % 10 === 0 ? `-const value${i} = ${i};` : ` const keep${i} = ${i};`);
      if (i % 10 === 0) diffLines.push(`+const value${i} = ${i + 1};`);
    }
    const diff = diffLines.join("\n");

    let commits = 0;
    const shown = [];
    const opened = [];
    const commented = [];

    view = await render(
      h(
        Profiler,
        { id: "review-diff-hover", onRender: () => { commits += 1; } },
        h(ReviewDiff, {
          diff,
          filePath: "src/large.ts",
          onShowLine: (line) => shown.push(line),
          onOpenLine: (line) => opened.push(line),
          openLineLabel: "Open in editor",
          onComment: (row, body) => commented.push({ line: row.newNo || row.oldNo, body }),
        }),
      ),
    );
    await flushLazy();

    // Verify lazy syntax highlighting + intra-line word marks rendered inside ReviewDiff.
    assert.ok(view.container.querySelector(".hljs-keyword"), "ReviewDiff renders syntax tokens");
    assert.ok(view.container.querySelector("mark"), "ReviewDiff renders intra-line word diff marks");

    const rows = [...view.container.querySelectorAll(".line")];
    assert.ok(rows.length > 100);
    assert.equal(
      view.container.querySelectorAll('[aria-label="Comment on this line"]').length,
      rows.length,
      "line action controls mount statically and reveal via pure CSS :hover/:focus-within",
    );

    const commitsBeforeHover = commits;
    // Hover and focus across 50 rows — must trigger ZERO React commits.
    await view.act(() => {
      for (let i = 0; i < 50; i += 1) {
        const row = rows[i];
        row.dispatchEvent(new window.Event("mouseover", { bubbles: true }));
        row.dispatchEvent(new window.Event("mouseenter", { bubbles: false }));
        row.dispatchEvent(new window.Event("mousemove", { bubbles: true }));
        row.dispatchEvent(new window.Event("focus", { bubbles: false }));
        row.dispatchEvent(new window.Event("blur", { bubbles: false }));
        row.dispatchEvent(new window.Event("mouseleave", { bubbles: false }));
      }
      view.container.firstElementChild.dispatchEvent(new window.Event("mouseleave", { bubbles: false }));
    });
    assert.equal(commits, commitsBeforeHover, "hovering/focusing diff rows must trigger 0 React re-renders");

    // Keyboard shortcuts (F, E, C) remain accessible on focused rows.
    const press = (element, key) => view.act(() => {
      element.dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), { key }));
    });
    await press(rows[0], "f");
    await press(rows[0], "e");
    assert.deepEqual(shown, [1]);
    assert.deepEqual(opened, [1]);

    await press(rows[0], "c");
    assert.ok(view.container.querySelector("[data-line-comment] textarea"), "C shortcut opens comment form");
    assert.equal(
      rows[0].querySelector('[aria-label="Comment on this line"]'),
      null,
      "row action buttons hide while comment form is open on that row",
    );
  });

  test("CSS module uses pure :hover / :focus-within reveal and review-diff.tsx has no hovered state", () => {
    const css = readFileSync(new URL("../../components/center-tabs/review/review-diff.module.css", import.meta.url), "utf8");
    const tsx = readFileSync(new URL("../../components/center-tabs/review/review-diff.tsx", import.meta.url), "utf8");
    assert.match(css, /\.line:hover\s+\.lineActions/);
    assert.match(css, /\.line:focus-within\s+\.lineActions/);
    assert.doesNotMatch(tsx, /\buseState\([^)]*\)\s*;?.*hovered|setHovered|setFocusedLine/);
    assert.doesNotMatch(tsx, /\bonMouseEnter=/);
  });
});
