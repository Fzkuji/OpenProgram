import assert from "node:assert/strict";
import { test } from "node:test";
import {
  BOARD_COLUMNS, actionLabel, matchesBoardSearch, moveTarget, possibleDependencies, problemText, refusalText, stateLabel, taskActions,
} from "../../lib/projects/project-board.ts";
import { HttpError } from "../../lib/net/fetch-client.ts";

const en = (a) => a;
const zh = (_a, b) => b;
const task = (id, over = {}) => ({
  id, title: `Task ${id}`, description: "", state: "ready", group: "todo", agent: "", worktree: true, depends_on: [], waiting_for: [],
  parent_id: null, parts: null, session_id: null, agent_name: null, owner: null, started_at: null, ended_at: null, problem_text: "",
  changes: null, result: "", cost_usd: 0, from_agent: false, ...over,
});

test("a state offers what can be done in it", () => {
  assert.deepEqual(taskActions(task("a")).shown, ["start"]);
  assert.deepEqual(taskActions(task("a", { state: "waiting" })).shown, []);
  assert.deepEqual(taskActions(task("a", { state: "working", group: "working", session_id: "s" })), { shown: ["stop"], more: ["open"] });
  assert.deepEqual(taskActions(task("a", { state: "needs_input", group: "attention", session_id: "s" })).shown, ["stop", "open"]);
  const review = task("a", { state: "review", group: "attention", session_id: "s", changes: { files: 2, worktree_status: "active" } });
  assert.deepEqual(taskActions(review).shown, ["accept", "send_back"]);
  assert.ok(taskActions(review).more.includes("accept_unmerged"));
  assert.equal(actionLabel("accept", review, en), "Accept and merge");
  assert.equal(actionLabel("accept", { ...review, changes: null }, en), "Accept");
  // Without its conversation an interrupted task can only start again.
  assert.deepEqual(taskActions(task("a", { state: "interrupted", group: "attention", session_id: "s" })).shown, ["continue"]);
  assert.deepEqual(taskActions(task("a", { state: "conversation_deleted", group: "attention" })).shown, ["start"]);
  assert.deepEqual(taskActions(task("a", { state: "removed", group: "removed" })), { shown: ["restore"], more: ["delete"] });
});

test("moving names the task it goes before", () => {
  const items = [task("a"), task("x", { group: "done", state: "done" }), task("b"), task("c")];
  assert.equal(moveTarget(items, "b", -1), "a");
  assert.equal(moveTarget(items, "a", 1), "c");
  assert.equal(moveTarget(items, "b", 1), null);
  assert.equal(moveTarget(items, "a", -1), undefined);
  assert.equal(moveTarget(items, "c", 1), undefined);
});

test("a task is not offered one that waits for it", () => {
  const items = [task("a"), task("b", { depends_on: ["a"] }), task("c", { depends_on: ["b"] }), task("d"), task("e", { state: "done", group: "done" }),
    task("p", { parent_id: "a" })];
  assert.deepEqual(possibleDependencies(items, items[0]).map((one) => one.id), ["d"]);
  assert.deepEqual(possibleDependencies(items, null).map((one) => one.id), ["a", "b", "c", "d", "p"]);
  assert.deepEqual(possibleDependencies(items, items[1]).map((one) => one.id), ["a", "d", "p"]);
});

test("a part is not offered what waits for its whole", () => {
  const items = [task("w", { state: "split" }), task("p", { parent_id: "w" }), task("q", { parent_id: "w" }), task("after", { depends_on: ["w"] }), task("d")];
  assert.deepEqual(possibleDependencies(items, items[1]).map((one) => one.id), ["q", "d"]);
});

test("work a person did after a failure can be marked as done", () => {
  for (const state of ["ready", "failed", "stopped", "not_started"]) assert.ok(taskActions(task("a", { state, group: "attention" })).more.includes("complete"), state);
  assert.ok(!taskActions(task("a", { state: "waiting" })).more.includes("complete"));
});

test("a refusal and a problem are said in the language of the page", () => {
  const refused = new HttpError("Say what is missing.", 400, "note_missing", JSON.stringify({ error: "Say what is missing.", message_zh: "请说明还缺什么。" }));
  assert.equal(refusalText(refused, en), "Say what is missing.");
  assert.equal(refusalText(refused, zh), "请说明还缺什么。");
  assert.equal(refusalText(new HttpError("HTTP 502", 502, undefined, "<html>"), zh), "HTTP 502");
  assert.equal(refusalText(new TypeError("Failed to fetch"), zh), "Failed to fetch");
  assert.equal(problemText(task("a", { problem_text: "Gone.", problem_text_zh: "不在了。" }), zh), "不在了。");
  assert.equal(problemText(task("a", { problem_text: "Gone." }), zh), "Gone.");
});

test("every state has a word in both languages, and the search looks at the text", () => {
  const states = ["ready", "waiting", "queued", "split", "sent_back", "starting", "working", "claimed", "needs_input", "review", "failed", "stopped",
    "interrupted", "budget", "not_started", "conversation_deleted", "blocked", "done", "removed"];
  for (const state of states) assert.ok(stateLabel(state, en) && /[一-鿿]/.test(stateLabel(state, zh)), state);
  assert.equal(BOARD_COLUMNS.length, 4);
  assert.ok(matchesBoardSearch(task("a", { description: "Fix the Cart" }), "cart"));
  assert.ok(!matchesBoardSearch(task("a"), "cart"));
});
