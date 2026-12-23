/**
 * The dictation box: what a finished recording hands to the main process,
 * the request that rewrites the selected text, and what the box says when
 * the text is on the clipboard instead.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/fetch-client": "export const jsonFetch = (url, init) => globalThis.__rewrite(url, JSON.parse(init.body));",
    "@/components/chat/composer/voice/use-voice-input": `
      import { useState } from "react";
      export function useVoiceInput(options) {
        const [state, setState] = useState("idle");
        const [sendReady, setSendReady] = useState(null);
        globalThis.__voice = { ...options, state, setState, setSendReady };
        return {
          state, sendReady, levels: [],
          start: async () => setState("recording"),
          stop: () => setState("idle"),
          finishAndSend: () => setState("finishing"),
        };
      }`,
    "@/components/chat/composer/voice/voice-controls": "export const VoiceStrip = () => null;",
    "@/components/solar-icons": "export const SolarIcon = () => null;",
  },
});
installDom({ pathname: "/menu-overlay/dictation" });
const { createElement } = await import("react");
const { default: DictationPage } = await import("../../app/menu-overlay/dictation/page.tsx");

const wait = () => new Promise((resolve) => setTimeout(resolve, 5));

async function openBox(run, answer = null) {
  const calls = [];
  let finish;
  window.openprogramDesktop = {
    dictation: {
      current: async () => ({ id: 1, mode: "dictate", app: "Notepad", selection: "", copied: false, refused: "", ...run }),
      insert: async (payload) => { calls.push(["insert", payload]); return answer; },
      failed: (id) => calls.push(["failed", id]),
      close: () => calls.push(["close"]),
      onRun: () => () => {},
      onFinish: (listener) => { finish = listener; return () => {}; },
    },
  };
  const view = await render(createElement(DictationPage));
  await view.act(wait);
  const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];
  return {
    calls,
    state: () => globalThis.__voice.state,
    says: () => view.container.textContent,
    finish: () => view.act(() => finish()),
    /** The recorder transcribed everything: the words are in the field and it signals. */
    transcribed: (words, seq = 1) => view.act(async () => {
      if (words) globalThis.__voice.setInput(words);
      globalThis.__voice.setSendReady({ seq, mode: "steer", owner: "1" });
      globalThis.__voice.setState("idle");
      await wait();
    }),
    broke: (words) => view.act(async () => {
      if (words) globalThis.__voice.setInput(words);
      globalThis.__voice.setState("idle");
      await wait();
    }),
    type: (value) => view.act(() => props(view.container.querySelector("textarea")).onChange({ target: { value } })),
    enter: () => view.act(async () => {
      props(view.container.querySelector("textarea")).onKeyDown({ key: "Enter", nativeEvent: {}, preventDefault() {} });
      await wait();
    }),
    async close() { await view.unmount(); delete window.openprogramDesktop; },
  };
}

test("the shortcut ends the recording and the words are written once", async () => {
  const box = await openBox();
  assert.equal(box.state(), "recording");
  await box.finish();
  assert.equal(box.state(), "finishing");
  await box.transcribed("hello world");
  assert.deepEqual(box.calls, [["insert", { id: 1, text: "hello world" }]]);
  await box.close();
});

test("a recording that fails keeps the words it has, and says so when it has none", async () => {
  let box = await openBox();
  await box.broke("first phrase");
  assert.deepEqual(box.calls, [["insert", { id: 1, text: "first phrase" }]]);
  await box.close();
  box = await openBox();
  await box.broke("");
  assert.deepEqual(box.calls, [["failed", 1]]);
  await box.close();
});

test("text that could not be written is announced as copied", async () => {
  const box = await openBox({}, "not-text");
  await box.finish();
  await box.transcribed("hello");
  assert.match(box.says(), /Nothing takes text here\. Copied\./);
  await box.close();
});

test("a password field records nothing", async () => {
  const box = await openBox({ refused: "password" });
  assert.equal(box.state(), "idle");
  assert.match(box.says(), /password field/);
  await box.close();
});

test("a typed request rewrites the selection; a failed one stays to try again", async () => {
  const asked = [];
  let fail = true;
  globalThis.__rewrite = async (url, body) => {
    asked.push([url, body]);
    if (fail) throw new Error("no model");
    return { text: "short" };
  };
  const box = await openBox({ mode: "rewrite", selection: "a long text" });
  assert.match(box.says(), /a long text/);
  await box.type("make it short");
  assert.equal(box.state(), "idle", "typing takes over from the microphone");
  await box.enter();
  assert.match(box.says(), /no model/);
  assert.deepEqual(box.calls, []);
  fail = false;
  await box.enter();
  assert.deepEqual(asked.at(-1), ["/api/dictation/rewrite", { text: "a long text", request: "make it short" }]);
  assert.deepEqual(box.calls, [["insert", { id: 1, text: "short" }]]);
  await box.close();
});
