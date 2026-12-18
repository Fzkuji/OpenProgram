import assert from "node:assert/strict";
import test from "node:test";
import { parseHTML } from "linkedom";

const { window } = parseHTML("<!doctype html><html><body></body></html>");
globalThis.window = window;
globalThis.document = window.document;

const { MarkdownChunks } = await import("../../../lib/chat/markdown/streaming-blocks.ts");
const { renderMd } = await import("../../../lib/runtime-bridge/dom/markdown-render.ts");

const cut = (src, starts) => starts.map((start, at) => src.slice(start, starts[at + 1]));
const splitMarkdownBlocks = (src) => cut(src, new MarkdownChunks().of(src).starts);
const inner = (html) => html.replace(/^<span class="md-rendered">/, "").replace(/<\/span>$/, "");

test("chunks rejoin to the source and split only between top-level blocks", () => {
  const src = "# Title\n\nFirst paragraph\nstill first.\n\n- a\n- b\n\n- c\n\n```py\nx = 1\n\ny = 2\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nLast";
  const chunks = splitMarkdownBlocks(src);
  assert.equal(chunks.join(""), src);
  assert.deepEqual(chunks, [
    "# Title\n\n",
    "First paragraph\nstill first.\n\n",
    "- a\n- b\n\n- c\n\n",
    "```py\nx = 1\n\ny = 2\n```\n\n",
    "| a | b |\n|---|---|\n| 1 | 2 |\n\n",
    "Last",
  ]);
});

test("finished chunks render as the whole text does", () => {
  for (const src of [
    "Intro with **bold** and `code`.\n\n1. one\n2. two\n\n   indented continuation\n\n> quote\n\n---\n\nEnd $a_b$ here.",
    "A\n\n$$\nx = 1\n\ny = 2\n$$\n\nB \\(c\\)",
    "Text\n\n~~~\nfence\n\n~~~\n\n    indented code\n\nTail",
    "- a\nlazy\n\n- b\n\nPara\n\n2. two\n3. three",
    "Intro\n\n### Fixes\n- a\n\n- b\n\nEnd",
    "The steps:\n1. one\n  \n   more of one\n\n2. two\n\nEnd",
  ]) {
    const chunks = splitMarkdownBlocks(src);
    assert.ok(chunks.length > 1, src);
    assert.equal(chunks.map((chunk) => inner(renderMd(chunk))).join(""), inner(renderMd(src)), src);
  }
});

test("open fences and open formulas do not split", () => {
  assert.deepEqual(splitMarkdownBlocks("Before\n\n```js\nconst a = 1;\n\nconst b"), ["Before\n\n", "```js\nconst a = 1;\n\nconst b"]);
  assert.deepEqual(splitMarkdownBlocks("Before\n\n$$\nx\n\ny"), ["Before\n\n", "$$\nx\n\ny"]);
  assert.deepEqual(splitMarkdownBlocks(""), [""]);
});

test("what joins distant parts stops the splitting only from what it reaches", () => {
  for (const [src, chunks] of [
    // A definition reaches back to the first chunk using its label.
    ["See [docs][1].\n\nMore\n\n[1]: https://example.com", ["See [docs][1].\n\nMore\n\n[1]: https://example.com"]],
    ["Plain\n\nSee [docs][1].\n\nMore\n\n[1]: https://example.com\n\nEnd", ["Plain\n\n", "See [docs][1].\n\nMore\n\n[1]: https://example.com\n\nEnd"]],
    ["Plain\n\n[info]: ready\n\nEnd", ["Plain\n\n", "[info]: ready\n\nEnd"]],
    ["Plain\n\nNote[^1]\n\nMore", ["Plain\n\n", "Note[^1]\n\nMore"]],
    ["Plain\n\n<details>\n\n**x**\n\n</details>", ["Plain\n\n", "<details>\n\n**x**\n\n</details>"]],
    // None of these joins anything: code, a link, a price.
    ["```html\n<div>\n[a]: b\n$$\n```\n\nEnd", ["```html\n<div>\n[a]: b\n$$\n```\n\n", "End"]],
    ["<https://example.com>\n\nEnd", ["<https://example.com>\n\n", "End"]],
    ["The pid is `$$`.\n\nEnd", ["The pid is `$$`.\n\n", "End"]],
    ["```one line```\n\nEnd", ["```one line```\n\n", "End"]],
  ]) {
    assert.deepEqual(splitMarkdownBlocks(src), chunks);
    assert.equal(chunks.map((chunk) => inner(renderMd(chunk))).join(""), inner(renderMd(src)), src);
  }
});

test("a text read as it grows splits as one read whole, whatever the cuts", () => {
  const parts = [
    "# Title\n\n", "First paragraph\nstill first.\n\n", "- a\n- b\n\n- c\n\n", "1. one\n\n2. two\n\n", "   indented\n\n",
    "```py\nx = 1\n\ny = `2`\n```\n\n", "~~~\n```\n~~~\n\n", "$$\na\n\nb\n$$\n\n", "\\[ x \\]\n\n", "Cost `$$` $5\n\n",
    "| a |\n|---|\n| 1 |\n\n", "> quote\n\n", "<https://a.b>\n\n", "See [x][1] here\n\n", "[1]: https://a.b\n\n", "<div>\n\n", "Note[^2]\n\n",
  ];
  let seed = 7;
  const random = (below) => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed % below; };
  for (let round = 0; round < 300; round += 1) {
    const src = Array.from({ length: 2 + random(9) }, () => parts[random(parts.length)]).join("");
    const chunks = new MarkdownChunks();
    for (let end = 0; end < src.length;) {
      end = Math.min(src.length, end + 1 + random(12));
      const text = src.slice(0, end);
      assert.deepEqual(cut(text, chunks.of(text).starts), splitMarkdownBlocks(text), text);
    }
    assert.equal(chunks.of("Other text\n\nhere").grew, false);
    assert.deepEqual(chunks.of("Other text\n\nhere").starts, [0, 12]);
  }
});

test("a delta reads the line it adds to, not the text before it", () => {
  const src = "A paragraph of the reply.\n\n".repeat(20_000);
  const chunks = new MarkdownChunks();
  chunks.of(src);
  let sliced = 0;
  const { slice } = String.prototype;
  // eslint-disable-next-line no-extend-native
  String.prototype.slice = function counted(...args) { const out = slice.apply(this, args); sliced += out.length; return out; };
  try {
    chunks.of(`${src}one more`);
    chunks.of(`${src}one more word`);
  } finally {
    // eslint-disable-next-line no-extend-native
    String.prototype.slice = slice;
  }
  assert.ok(sliced < 100, `${sliced} characters`);
});
