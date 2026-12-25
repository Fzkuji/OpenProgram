// Reading an answer aloud: the words said, the pieces, and which engine says them.
import assert from "node:assert/strict";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/prefs/settings-cache.ts": "export const cachedFetch = async () => ({ speech: { provider: globalThis.__provider } }); export const prefetchSettings = async () => {};",
    "/lib/format-utils/toast.ts": "export const showToast = (message) => { (globalThis.__toasts ??= []).push(message); };",
  },
});
const { speakableText, splitForSpeech, speechLanguage } = await import("../../lib/voice/speakable-text.ts");
const { stopReading, toggleReading } = await import("../../lib/voice/read-aloud.ts");
const { useReadAloud } = await import("../../lib/voice/on-demand.ts");
const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((resolve) => setTimeout(resolve, 0)); };

test("code, marks and addresses are not said", () => {
  assert.equal(
    speakableText("# Title\n\nHello **bold** `x_y`. See [docs](https://a.b/c).\n\n```js\nconst a = 1;\n```\n\n- [x] two\n\n| a | b |\n|---|:-:|\n| 1 | 2 |\n\n> quote\n```\nstill open"),
    "Title\nHello bold x_y. See docs.\ntwo\na, b\n1, 2\nquote",
  );
  assert.equal(speakableText("snake_case_name 3 * 4 * 5"), "snake_case_name 3 * 4 * 5");
  assert.equal(speakableText("```\nonly code\n```"), "");
});

test("pieces end after a sentence, and never hold more than the limit", () => {
  assert.deepEqual(splitForSpeech("第一句话。第二句话很长很长。Third one.", 12), ["第一句话。", "第二句话很长很长。", "Third one."]);
  const long = "x".repeat(50);
  assert.equal(splitForSpeech(long, 12).join(""), long);
  assert.ok(splitForSpeech("😀".repeat(20), 11).every((piece) => piece.length <= 11 && !/[\ud800-\udbff]$/.test(piece)));
});

test("a system voice is chosen by the language of the text", () => {
  assert.equal(speechLanguage("你好", "en-US"), "zh-CN");
  assert.equal(speechLanguage("你好", "zh-TW"), "zh-TW");
  assert.equal(speechLanguage("こんにちは", "en-US"), "ja-JP");
  assert.equal(speechLanguage("hello", "zh-CN"), "en-US");
  assert.equal(speechLanguage("bonjour", "fr-FR"), "fr-FR");
});

test("without an engine the system voice reads, and pressing again stops", async () => {
  globalThis.__provider = "none";
  const spoken = [];
  let cancelled = 0;
  globalThis.window = globalThis.window ?? globalThis;
  globalThis.SpeechSynthesisUtterance = class { constructor(text) { this.text = text; } };
  window.speechSynthesis = { speak: (utterance) => spoken.push(utterance), cancel: () => { cancelled += 1; } };
  globalThis.fetch = async () => { throw new Error("nothing may be sent"); };
  void toggleReading("m1", "Hello there.");
  await settle();
  assert.equal(useReadAloud.getState().id, "m1");
  assert.deepEqual(spoken.map((utterance) => utterance.text), ["Hello there."]);
  const before = cancelled;
  await toggleReading("m1", "Hello there.");
  assert.equal(useReadAloud.getState().id, null);
  assert.ok(cancelled > before);
  void toggleReading("m2", "Again.");
  await settle();
  spoken.at(-1).onend();
  await settle();
  assert.equal(useReadAloud.getState().id, null, "ends by itself");
});

test("a chosen engine is asked for audio, and its refusal is shown", async () => {
  globalThis.__provider = "openai";
  globalThis.__toasts = [];
  const asked = [];
  globalThis.fetch = async (url, init) => {
    asked.push([url, JSON.parse(init.body)]);
    return { ok: false, status: 422, json: async () => ({ error: "no key" }) };
  };
  await toggleReading("m3", "Hello.");
  assert.deepEqual(asked, [["/api/voice/speak", { text: "Hello." }]]);
  assert.match(globalThis.__toasts[0], /no key/);
  assert.equal(useReadAloud.getState().id, null);
  stopReading();
});
