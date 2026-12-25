// A conversation shown is written to the store once, however many name it; one
// that is gone leaves nothing of its own behind.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installDom } from "../_support/dom.mjs";
import { installLoader } from "../_support/load.mjs";

installLoader();
installDom({ pathname: "/s/one" });
globalThis.WebSocket ??= { OPEN: 1 };
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const { branchRows, currentBranchLists, setBranchRows, useBranchLists } = await import("../../lib/chat/branch-lists.ts");
const { forgetMissingSession, forgetSessionAndRefocus } = await import("../../lib/tabs/navigation/open-session.ts");
const { useSideQuestions } = await import("../../lib/chat/side-question-state.ts");
const store = () => useSessionStore.getState();

beforeEach(() => {
  store().upsertConversation({ id: "one", title: "One" });
  store().setCurrentConv(null);
});

test("naming the shown conversation again tells no reader", () => {
  let told = 0;
  const off = useSessionStore.subscribe(() => { told += 1; });
  store().setCurrentConv("one");
  store().setCurrentConv("one");
  store().setCurrentConv("one");
  assert.equal(told, 1);
  store().setCurrentConv(null);
  store().setCurrentConv(null);
  assert.equal(told, 2);
  off();
  assert.equal(store().lastSessionId, "one");
});

test("naming the shown conversation again still closes a function's form", () => {
  store().setCurrentConv("one");
  useSessionStore.setState({ fnFormFunction: { name: "f" } });
  store().setCurrentConv("one");
  assert.equal(store().fnFormFunction, null);
});

for (const [name, forget] of [["deleted", forgetSessionAndRefocus], ["unknown to the server", forgetMissingSession]]) {
  test(`a conversation ${name} takes its branches with it, and its side questions only when it was deleted`, () => {
    setBranchRows("one", [{ head_msg_id: "a" }], "a");
    setBranchRows("two", [{ head_msg_id: "b" }], "b");
    useSideQuestions.setState({ drafts: { one: "And why?", two: "How?" } });
    forget("one");
    assert.deepEqual(Object.keys(useBranchLists.getState().lists), ["two"]);
    assert.deepEqual(currentBranchLists(), ["two"]);
    assert.deepEqual(branchRows("one"), []);
    assert.deepEqual(useSideQuestions.getState().drafts, name === "deleted" ? { two: "How?" } : { one: "And why?", two: "How?" });
  });
}
