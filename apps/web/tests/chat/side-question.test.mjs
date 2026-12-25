// Side questions: what the page sends, what it keeps, and where the button and the card are.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/net/ws/ws-request.ts": "export const wsRequest = (...args) => globalThis.__ask(...args);",
  },
});
// One question of an earlier load was answered, one was not.
const kept = new Map([["openprogram.side-questions", JSON.stringify({ old: [
  { id: 7, question: "a", answer: "b" }, { id: 8, question: "c" }] })]]);
const storage = (held) => ({ getItem: (key) => held.get(key) ?? null, setItem: (key, value) => { held.set(key, value); }, removeItem: (key) => { held.delete(key); } });
globalThis.window = { sessionStorage: storage(kept), addEventListener() {}, dispatchEvent() {} };
globalThis.localStorage = storage(new Map());
const { setPrivateChat } = await import("../../lib/chat/private-chats.ts");
const { askSideQuestion, askSideQuestionAgain, stopSideQuestion } = await import("../../lib/chat/side-question.ts");
const { clearSideQuestions, forgetSideQuestions, setSideQuestionDraft, toggleSideQuestions, useSideQuestions } =
  await import("../../lib/chat/side-question-state.ts");

const { setSocket } = await import("../../lib/net/ws/socket.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

test("a question goes out with the answered ones before it and keeps its answer", async () => {
  const sent = [];
  globalThis.__ask = async (...args) => { sent.push(args); return { text: `answer ${sent.length}` }; };
  assert.equal(askSideQuestion("s", "  why? "), true);
  assert.equal(useSideQuestions.getState().open.s, true);
  assert.equal(useSideQuestions.getState().asked.s[0].answer, undefined, "shown while it is waited for");
  await settle();
  askSideQuestion("s", "and then?");
  await settle();
  assert.deepEqual(sent.map(([action, payload, type]) => [action, payload.question, type]), [
    ["side_question", "why?", "side_question_answer"], ["side_question", "and then?", "side_question_answer"],
  ]);
  assert.deepEqual(sent[1][1].earlier, [{ question: "why?", answer: "answer 1" }]);
  assert.deepEqual(useSideQuestions.getState().asked.s.map((item) => item.answer), ["answer 1", "answer 2"]);
  assert.equal(useSideQuestions.getState().asked.other, undefined);
  clearSideQuestions("s");
  assert.deepEqual(useSideQuestions.getState().asked.s, []);
});

test("they stay over a reload, except those of a private chat", async () => {
  const { old } = useSideQuestions.getState().asked;
  assert.equal(old[0].answer, "b");
  assert.match(old[1].error, /reloaded before the answer/);
  globalThis.__ask = async () => ({ text: "x" });
  setPrivateChat("p", true);
  askSideQuestion("p", "secret");
  askSideQuestion("old", "next");
  await settle();
  const stored = JSON.parse(kept.get("openprogram.side-questions"));
  assert.deepEqual(stored.old.map((item) => [item.id > 8, item.answer]), [[false, "b"], [false, undefined], [true, "x"]]);
  assert.equal(stored.p, undefined);
  assert.equal(useSideQuestions.getState().asked.p.length, 1);
});

test("a refusal, a lost connection and an empty question", async () => {
  globalThis.__ask = async () => ({ error_code: "no_model" });
  askSideQuestion("r", "a");
  await settle();
  assert.match(useSideQuestions.getState().asked.r[0].error, /No model/);
  globalThis.__ask = async () => null;
  askSideQuestion("r", "b");
  await settle();
  assert.match(useSideQuestions.getState().asked.r[1].error, /Not connected/);
  assert.equal(askSideQuestion("r", "   "), false);
  assert.equal(useSideQuestions.getState().asked.r.length, 2);
  toggleSideQuestions("r");
  assert.equal(useSideQuestions.getState().open.r, false);
});

test("one that is waited for can be stopped, and one that failed asked again", async () => {
  const frames = [];
  globalThis.WebSocket = { OPEN: 1, CONNECTING: 0 };
  setSocket({ readyState: 1, send: (text) => frames.push(JSON.parse(text)) });
  let reply;
  const asked = [];
  globalThis.__ask = (_action, payload) => { asked.push(payload); return new Promise((resolve) => { reply = resolve; }); };
  askSideQuestion("w", "slow?");
  const { id } = useSideQuestions.getState().asked.w[0];
  stopSideQuestion("w", id);
  assert.deepEqual(frames, [{ action: "side_question", session_id: "w", stop: asked[0].question_id }]);
  reply({ text: "too late" });
  await settle();
  assert.match(useSideQuestions.getState().asked.w[0].error, /Stopped/);
  assert.equal(useSideQuestions.getState().asked.w[0].answer, undefined);
  stopSideQuestion("w", id);
  assert.equal(frames.length, 1, "nothing is left to stop");

  askSideQuestionAgain("w", id);
  assert.equal(useSideQuestions.getState().asked.w.length, 1, "the failed one gives its place");
  reply({ text: "yes", model: "openai/gpt-6" });
  await settle();
  assert.deepEqual([asked[1].question, useSideQuestions.getState().asked.w[0].answer, useSideQuestions.getState().asked.w[0].model],
    ["slow?", "yes", "openai/gpt-6"]);
  assert.notEqual(asked[0].question_id, asked[1].question_id);

  askSideQuestion("w", "and?");
  reply({ error_code: "failed", model: "openai/gpt-6", error_reason: "rate_limit" });
  await settle();
  assert.equal(useSideQuestions.getState().asked.w[1].error, "No answer: gpt-6 hit a limit.");
  setSideQuestionDraft("w", "half");
  forgetSideQuestions("w");
  const { asked: left, drafts } = useSideQuestions.getState();
  assert.deepEqual([left.w, drafts.w], [undefined, undefined]);
  setSocket(null);
});

test("the shortcut, the command and the button are wired", () => {
  const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
  const table = JSON.parse(readFileSync(new URL("../../../../openprogram/state/user/keybinding_actions.json", import.meta.url), "utf8"));
  assert.deepEqual(table.actions.find((action) => action.id === "chat.sideQuestion")?.keys, ["mod+;"]);
  assert.match(read("components/chat/composer/slash/slash-commands.ts"), /name: "\/btw"/);
  const composer = read("components/chat/composer/index.tsx");
  assert.match(read("components/chat/composer/composer-cards.tsx"), /<SideQuestionPanel /);
  assert.match(composer, /sideQuestionShown = \(isRunning \|\| sideQuestionsAsked\)/);
});
