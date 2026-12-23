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
const { askSideQuestion, clearSideQuestions, toggleSideQuestions, useSideQuestions } =
  await import("../../lib/chat/side-question.ts");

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

test("the shortcut, the command and the button are wired", () => {
  const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
  const table = JSON.parse(readFileSync(new URL("../../../../openprogram/state/user/keybinding_actions.json", import.meta.url), "utf8"));
  assert.deepEqual(table.actions.find((action) => action.id === "chat.sideQuestion")?.keys, ["mod+;"]);
  assert.match(read("components/chat/composer/slash/slash-commands.ts"), /name: "\/btw"/);
  const composer = read("components/chat/composer/index.tsx");
  assert.match(composer, /<SideQuestionPanel /);
  assert.match(composer, /sideQuestionShown = isRunning/);
});
