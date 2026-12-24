// The form of an added ACP agent: a stored value is never shown and stays when it is left alone.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader();
const A = await import("../../lib/settings/acp-agents.ts");

const agent = { id: "acp-qwen", name: "Qwen", command: ["qwen"], command_text: "qwen", env: ["KEY", "LOST"],
  missing_env: ["LOST"], installed: true };

test("a stored value is kept unless another is typed", () => {
  const rows = A.variablesOf(agent);
  assert.deepEqual(rows.map((row) => [row.name, row.value, row.kept]), [["KEY", "", true], ["LOST", "", false]]);
  assert.deepEqual(A.sentVariables([rows[0]], agent.env), { env: { KEY: null } });
  assert.deepEqual(A.sentVariables([{ ...rows[0], value: "new" }], agent.env), { env: { KEY: "new" } });
});

test("a value that is not on this computer has to be entered", () => {
  assert.deepEqual(A.sentVariables(A.variablesOf(agent), agent.env).wrong, { name: "LOST", why: "value" });
});

test("a kept value does not move to another name", () => {
  const [row] = A.variablesOf(agent);
  assert.deepEqual(A.sentVariables([{ ...row, name: "OTHER" }], agent.env).wrong, { name: "OTHER", why: "value" });
});

test("an empty row is nothing; a wrong or repeated name is named without its value", () => {
  const row = (name, value, key = 0) => ({ key, name, value, kept: false });
  assert.deepEqual(A.sentVariables([row("", "")]), { env: {} });
  assert.deepEqual(A.sentVariables([row("a b", "x")]).wrong, { name: "a b", why: "name" });
  assert.equal(A.sentVariables([row("", "secret-value")]).wrong.name, "sec…");
  assert.deepEqual(A.sentVariables([row("A", "1"), row("A", "2", 1)]).wrong, { name: "A", why: "twice" });
});
