import assert from "node:assert/strict";
import test from "node:test";
import { parseHTML } from "linkedom";

const { window } = parseHTML("<!doctype html><html><body></body></html>");
globalThis.window = window;
globalThis.document = window.document;

const { renderMd } = await import("../../../lib/runtime-bridge/dom/markdown-render.ts");

test("a reply's footnotes render as notes, not a dead link", () => {
  const html = renderMd("脚注测试[^1]。\n\n[^1]: 脚注内容");
  assert.match(html, /<sup><a id="footnote-ref-1" href="#footnote-1" data-footnote-ref[^>]*>1<\/a><\/sup>/);
  assert.match(html, /<section class="footnotes" data-footnotes="?"?>/);
  assert.match(html, /<li id="footnote-1">\s*<p>脚注内容 <a href="#footnote-ref-1" data-footnote-backref/);
});

test("a reply's Obsidian and GitHub callouts render as titled callout boxes", () => {
  const { document: doc } = parseHTML(`<body>${renderMd("> [!NOTE]\n> 先删掉旧 key，再点 `Check now`。\n\n> [!caution]- 小心 **这里**\n> 折叠的内容\n\n> [!weird]\n> x")}</body>`);
  const [note, folded, unknown] = doc.querySelectorAll(".callout");
  assert.equal(note.tagName, "DIV");
  assert.equal(note.getAttribute("data-callout"), "note");
  assert.equal(note.querySelector(".callout-title").textContent, "Note");
  assert.equal(note.querySelector(".callout-content code").textContent, "Check now");
  assert.equal(folded.tagName, "DETAILS");
  assert.ok(!folded.hasAttribute("open"));
  assert.equal(folded.getAttribute("data-callout"), "warning");
  assert.equal(folded.querySelector("summary strong").textContent, "这里");
  assert.equal(unknown.getAttribute("data-callout"), "note");
  assert.equal(doc.querySelector("blockquote"), null);
});

test("a plain quote stays a quote", () => {
  const { document: doc } = parseHTML(`<body>${renderMd("> just [!a] quote")}</body>`);
  assert.equal(doc.querySelector(".callout"), null);
  assert.ok(doc.querySelector("blockquote"));
});

test("a callout keeps lazy continuation lines, as a quote does", () => {
  const { document: doc } = parseHTML(`<body>${renderMd("> [!warning] Heads up\n> first line\nlazy line\n\nafter")}</body>`);
  const callout = doc.querySelector(".callout");
  assert.match(callout.querySelector(".callout-content").textContent, /first line\s*lazy line/);
  assert.equal(doc.querySelector(".md-rendered > p").textContent, "after");
});

test("inline code with [!NOTE] stays literal and a callout after a paragraph splits cleanly", () => {
  const { document: inlineDoc } = parseHTML(`<body>${renderMd("`>[!NOTE]`")}</body>`);
  assert.equal(inlineDoc.querySelector(".callout"), null);
  assert.equal(inlineDoc.querySelector("code").textContent, ">[!NOTE]");

  const { document: splitDoc } = parseHTML(`<body>${renderMd("hello\n> [!NOTE]\n> body")}</body>`);
  assert.equal(splitDoc.querySelector(".md-rendered > p").textContent, "hello");
  assert.equal(splitDoc.querySelector(".callout-content p").textContent, "body");
});
