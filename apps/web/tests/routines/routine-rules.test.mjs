// A routine's schedule in words and as cron, and the routines a reply saved.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader();
const { cronOf, ruleOf, ruleText } = await import("../../lib/routines/schedule-rule.ts");
const { savedRoutine, savedRoutines } = await import("../../lib/routines/saved-routines.ts");
const en = (text) => text;
const zh = (_text, text) => text;

test("a schedule reads back as it was set", () => {
  for (const [cron, repeat, words, chinese] of [
    ["0 9 * * *", "day", "Every day at 09:00", "每天 09:00"],
    ["30 8 * * 1-5", "weekday", "Every weekday at 08:30", "每个工作日 08:30"],
    ["5 17 * * 0", "week", "Every Sunday at 17:05", "每星期日 17:05"],
    ["0 7 15 * *", "month", "Day 15 of every month at 07:00", "每月 15 日 07:00"],
  ]) {
    const rule = ruleOf(cron);
    assert.equal(rule.repeat, repeat);
    assert.equal(cronOf(rule), cron);
    assert.equal(ruleText(cron, en), words);
    assert.equal(ruleText(cron, zh), chinese);
  }
  assert.equal(ruleOf("0 9 * * 7").weekday, 0, "7 is Sunday too");
});

test("an expression without a simpler form stays one", () => {
  for (const cron of ["*/5 * * * *", "0 9 1 1 *", "0 9 1 * 1", "61 9 * * *", "0 24 * * *", "0 9 * * 1,3"]) {
    assert.equal(ruleOf(cron).repeat, "cron");
    assert.equal(cronOf(ruleOf(cron)), cron);
    assert.equal(ruleText(cron, en), cron);
  }
});

test("a reply shows each routine it saved once", () => {
  assert.equal(savedRoutine("No routine was saved: the steps are empty."), null);
  const call = (result, more = {}) => ({ type: "tool", tool: "save_routine", state: "done", result, ...more });
  assert.deepEqual(savedRoutines([
    { type: "text", text: "Saved routine `routines/fake`" },
    call("Saved routine `routines/weekly-report` with 3 steps."),
    call("Updated routine `routines/weekly-report` with 4 steps."),
    call("Updated routine `routines/invoice` with 2 steps."),
    call("Saved routine `routines/broken`", { state: "failed" }),
    { type: "tool", tool: "write", result: "Saved routine `routines/other`" },
  ]), [{ slug: "weekly-report", updated: false }, { slug: "invoice", updated: true }]);
  assert.deepEqual(savedRoutines(undefined), []);
});
