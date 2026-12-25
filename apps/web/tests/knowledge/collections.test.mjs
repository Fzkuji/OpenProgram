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

test("a reason reads in the person's language, and an unknown one is shown as it is", () => {
  assert.equal(reasonText("only its first 5000 passages are searched", en), "Only its first 5000 passages are searched");
  assert.equal(reasonText("only its first 5000 passages are searched", zh), "只搜索前 5000 个段落");
  assert.equal(reasonText("the server answers 404", zh), "服务器返回 404");
  assert.equal(reasonText("something new", zh), "something new");
});

test("a refusal has its own words, another failure its message", () => {
  assert.match(refusalText({ code: "too_wide", message: "x" }, en), /home folder/);
  assert.equal(refusalText(new Error("offline"), zh), "offline");
  assert.equal(documentCount(1, en), "1 document");
});

test("scanned pages: how far the reader is, and why pictures give no text", () => {
  assert.equal(progressText({ phase: "reading", done: 0, total: 2, file: "a.pdf", page: 4, pages: 30 }, en), "Reading 1 of 2, page 4 of 30");
  assert.equal(reasonText("3 of its 9 pages are pictures without text: text recognition needs tesseract, which is not installed", zh),
    "9 页中有 3 页是没有文字的图片：文字识别需要 tesseract，此电脑没有安装");
  assert.equal(reasonText("the text in 2 of its 1002 pictures is not searched: the text of 1000 pictures is recognized at most", zh),
    "1002 张图片中有 2 张的文字不会被搜索：最多识别 1000 张图片的文字");
  assert.equal(reasonText("it is a picture: the text recognition of macOS cannot be used", zh), "这是图片：无法使用 macOS 的文字识别");
  assert.equal(reasonText("it is not an Office file, or it is damaged", zh), "不是 Office 文件，或文件已损坏");
});
