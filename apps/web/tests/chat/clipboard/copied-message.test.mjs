import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import {
  copiedFilesFor, copiedParts, loadCopiedFiles, rememberCopiedMessage,
} from "../../../lib/chat/clipboard/copied-message.ts";
import { setPrivateChat } from "../../../lib/chat/private-chats.ts";

const stored = new Map();
globalThis.localStorage = {
  getItem: (key) => (stored.has(key) ? stored.get(key) : null),
  setItem: (key, value) => { stored.set(key, String(value)); },
  removeItem: (key) => { stored.delete(key); },
};
beforeEach(() => stored.clear());

test("the images a message shows are copied with its text", () => {
  const parts = copiedParts('Look:\n\n![chart](/work/out/chart.png)\n\n<img src="https://example.com/a%20b.jpg">\n\n![rel](figs/x.png)');
  assert.equal(parts.text.startsWith("Look:"), true);
  assert.deepEqual(parts.files, [
    { filename: "chart.png", source: "/work/out/chart.png" },
    { filename: "a b.jpg", source: "https://example.com/a%20b.jpg" },
  ]);
});

test("an image on a Windows drive is copied too", () => {
  assert.deepEqual(copiedParts("![chart](C:\\work\\out\\chart.png)").files, [{ filename: "chart.png", source: "C:\\work\\out\\chart.png" }]);
});

test("pasting the copied text gives its files back; other text gives none", () => {
  const files = [{ filename: "chart.png", source: "/work/out/chart.png" }];
  rememberCopiedMessage("Look at this\n", "s1", files);
  assert.deepEqual(copiedFilesFor("Look at this")?.files, files);
  assert.equal(copiedFilesFor("Look at this")?.sessionId, "s1");
  assert.equal(copiedFilesFor("something else"), null);
  assert.equal(copiedFilesFor("Look at this", Date.now() + 25 * 60 * 60 * 1000), null);
  rememberCopiedMessage("plain", "s1", []);
  assert.equal(copiedFilesFor("Look at this"), null);
});

test("a copy from a private chat is not stored, and still pastes in this window", () => {
  const files = [{ filename: "chart.png", source: "/work/out/chart.png" }];
  setPrivateChat("p1", true);
  rememberCopiedMessage("Said in private", "p1", files);
  assert.equal([...stored.values()].some((value) => value.includes("Said in private")), false);
  assert.deepEqual(copiedFilesFor("Said in private")?.files, files);
  rememberCopiedMessage("Said openly", "s1", files);
  assert.equal(copiedFilesFor("Said in private"), null);
  assert.deepEqual(copiedFilesFor("Said openly")?.files, files);
  setPrivateChat("p1", false);
});

test("files are read from the conversation they were copied in; a lost one is counted", async () => {
  const asked = [];
  globalThis.fetch = async (url) => {
    asked.push(String(url));
    if (String(url).includes("gone")) return { ok: false };
    return { ok: true, blob: async () => new Blob(["x"], { type: "image/png" }) };
  };
  const { files, missing } = await loadCopiedFiles({ text: "t", sessionId: "s 1", at: Date.now(), files: [
    { filename: "chart.png", source: "/work/out/chart.png" },
    { filename: "gone.png", source: "/work/gone.png" },
  ] });
  assert.equal(missing, 1);
  assert.deepEqual(files.map((file) => [file.name, file.type]), [["chart.png", "image/png"]]);
  assert.equal(asked[0], "/api/file-raw?path=%2Fwork%2Fout%2Fchart.png&session_id=s%201");
});

test("attached files leave the copied text and come along as files", () => {
  const path = "/Users/test/shots/screen 1.png";
  const parts = copiedParts(`[attachment: screen 1.png (png, 2 KB) @json ${JSON.stringify(path)}]\n\nWhat is this?`);
  assert.equal(parts.text, "What is this?");
  assert.deepEqual(parts.files, [{ filename: "screen 1.png", source: path }]);
  const only = copiedParts(`[attachment: screen 1.png (png, 2 KB) @json ${JSON.stringify(path)}]`);
  assert.equal(only.text, "screen 1.png");
});
