import test from "node:test";
import assert from "node:assert/strict";
import { latexToMarkdown, extractLatexSections } from "../../../lib/documents/latex-to-markdown.ts";
import { parseUnifiedDiff } from "../../../lib/documents/diff-parser.ts";
import { parseJsonInput, setJsonValueAtPath, formatJsonPath } from "../../../lib/documents/json-edit.ts";

test("latexToMarkdown converts metadata, sections, math blocks, and inline formatting", () => {
  const tex = [
    "% comment with % symbol",
    "\\documentclass{article}",
    "\\title{Async \\textbf{Compaction}}",
    "\\author{Alice}",
    "\\begin{document}",
    "\\maketitle",
    "\\begin{abstract}",
    "Fast 100\\% safe compaction.",
    "\\end{abstract}",
    "\\section{Introduction}",
    "We use \\emph{async} hooks and \\texttt{flush()} (see \\href{https://example.com}{docs}).",
    "\\begin{align}",
    "x &= a + b \\\\",
    "y &= c",
    "\\end{align}",
    "\\begin{itemize}",
    "\\item First item",
    "\\item Second item",
    "\\end{itemize}",
    "\\end{document}",
  ].join("\n");

  const md = latexToMarkdown(tex);
  assert.match(md, /^# Async \*\*Compaction\*\*/);
  assert.match(md, /\*Alice\*/);
  assert.match(md, /> \*\*Abstract\.\*\* Fast 100\\% safe compaction\./);
  assert.match(md, /## Introduction/);
  assert.match(md, /\*async\*/);
  assert.match(md, /`flush\(\)`/);
  assert.match(md, /\[docs\]\(https:\/\/example\.com\)/);
  assert.match(md, /\$\$\n\\begin\{aligned\}/);
  assert.match(md, /- First item\n- Second item/);
  assert.equal(md.includes("comment with"), false);

  assert.deepEqual(extractLatexSections(tex), ["Introduction"]);
});

test("parseUnifiedDiff tracks per-file hunks, line numbers, additions, and deletions", () => {
  const diff = [
    "diff --git a/src/app.ts b/src/app.ts",
    "index 1111111..2222222 100644",
    "--- a/src/app.ts",
    "+++ b/src/app.ts",
    "@@ -10,4 +10,5 @@ function run() {",
    " const x = 1;",
    "-const y = 2;",
    "+const y = 3;",
    "+const z = 4;",
    " return x + y;",
  ].join("\n");

  const parsed = parseUnifiedDiff(diff);
  assert.equal(parsed.files.length, 1);
  assert.equal(parsed.files[0].header, "src/app.ts");
  assert.equal(parsed.additions, 2);
  assert.equal(parsed.deletions, 1);
  const addLine = parsed.files[0].lines.find((l) => l.text === "const y = 3;");
  assert.deepEqual({ kind: addLine.kind, oldLine: addLine.oldLine, newLine: addLine.newLine }, {
    kind: "add",
    oldLine: null,
    newLine: 11,
  });
  const delLine = parsed.files[0].lines.find((l) => l.text === "const y = 2;");
  assert.deepEqual({ kind: delLine.kind, oldLine: delLine.oldLine, newLine: delLine.newLine }, {
    kind: "del",
    oldLine: 11,
    newLine: null,
  });
});

test("json-edit parses primitives, updates nested paths immutably, and formats JSONPath", () => {
  assert.equal(parseJsonInput("true"), true);
  assert.equal(parseJsonInput("null"), null);
  assert.equal(parseJsonInput("42.5"), 42.5);
  assert.equal(parseJsonInput('"hello"'), "hello");
  assert.equal(parseJsonInput("plain text"), "plain text");

  const root = { a: { b: [10, { c: "old" }] } };
  const updated = setJsonValueAtPath(root, ["a", "b", 1, "c"], "new");
  assert.equal(updated.a.b[1].c, "new");
  assert.equal(root.a.b[1].c, "old");

  assert.equal(formatJsonPath(["a", "b", 1, "k-1"]), '$.a.b[1]["k-1"]');
});
