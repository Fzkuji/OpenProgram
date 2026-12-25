/** Words of the Knowledge page: progress, reasons the Worker gives and refusals, in both languages. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader({});
const { documentCount, progressText, reasonText, refusalText } = await import("../../lib/knowledge/collections.ts");
const en = (text) => text, zh = (_, text) => text;

test("progress names the step and counts from one", () => {
  assert.equal(progressText({ phase: "reading", done: 0, total: 9, file: "" }, en), "Reading 1 of 9");
  assert.equal(progressText({ phase: "elsewhere", done: 0, total: 0, file: "" }, zh), "另一个程序正在读取");
});

test("a reason is the Worker's sentence in the person's language", () => {
  const source = { reason: "it holds no text", reason_zh: "没有文字内容" };
  assert.equal(reasonText(source, en), "It holds no text");
  assert.equal(reasonText(source, zh), "没有文字内容");
});

test("a refusal has its own words, another failure its message", () => {
  assert.match(refusalText({ code: "too_wide", message: "x" }, en), /home folder/);
  assert.equal(refusalText(new Error("offline"), zh), "offline");
  assert.equal(documentCount(1, en), "1 document");
});

test("scanned pages: how far the reader is", () => {
  assert.equal(progressText({ phase: "reading", done: 0, total: 2, file: "a.pdf", page: 4, pages: 30 }, en), "Reading 1 of 2, page 4 of 30");
});
