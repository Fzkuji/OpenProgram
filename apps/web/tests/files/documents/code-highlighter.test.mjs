import assert from "node:assert/strict";
import test from "node:test";
import { extToHljsLang, highlightCodeLines } from "../../../lib/documents/code-highlighter.ts";

test("extToHljsLang maps common extensions and basenames", () => {
  assert.equal(extToHljsLang("src/app.tsx"), "typescript");
  assert.equal(extToHljsLang("paper/main.tex"), "latex");
  assert.equal(extToHljsLang("diagram.svg"), "xml");
  assert.equal(extToHljsLang("Dockerfile"), "dockerfile");
  assert.equal(extToHljsLang("unknown.xyz"), null);
});

test("highlightCodeLines returns balanced HTML lines for multi-line comments", () => {
  const code = "/* line 1\n   line 2 */\nconst x = 1;\n";
  const lines = highlightCodeLines(code, "demo.ts");
  assert.ok(lines);
  assert.equal(lines.length, 3);
  assert.match(lines[0], /hljs-comment/);
  assert.match(lines[1], /hljs-comment/);
  assert.match(lines[2], /hljs-keyword/);
});

test("highlightCodeLines skips oversized files cleanly", () => {
  assert.equal(highlightCodeLines("a".repeat(130_000), "big.ts"), null);
});
