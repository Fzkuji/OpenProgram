import test from "node:test";
import assert from "node:assert/strict";

import { compare, countViolations, formatBaseline, lower, raises } from "../../scripts/lint/ratchet-core.mjs";

const result = (filePath, ...rules) => ({
  filePath,
  messages: rules.map((ruleId) => ({ ruleId, severity: 2, line: 1, column: 1, message: "x" })),
});

test("only error-level messages with a rule are counted, per rule and file", () => {
  const counts = countViolations([
    result("/w/a.tsx", "r1", "r1", "r2"),
    { filePath: "/w/b.tsx", messages: [{ ruleId: "r1", severity: 1 }, { ruleId: null, severity: 2, fatal: true }] },
  ], (path) => path.slice(3));
  assert.deepEqual(counts, { r1: { "a.tsx": 2 }, r2: { "a.tsx": 1 } });
});

test("a count above the baseline, or a new file or rule, is raised", () => {
  const baseline = { r1: { "a.tsx": 2 } };
  const counts = { r1: { "a.tsx": 3, "b.tsx": 1 }, r2: { "a.tsx": 1 } };
  const { raised, lowered } = compare(counts, baseline, ["a.tsx", "b.tsx"]);
  assert.deepEqual(raised, [
    { rule: "r1", path: "a.tsx", count: 3, allowed: 2 },
    { rule: "r1", path: "b.tsx", count: 1, allowed: 0 },
    { rule: "r2", path: "a.tsx", count: 1, allowed: 0 },
  ]);
  assert.deepEqual(lowered, []);
});

test("only files in scope are judged", () => {
  const { raised, lowered } = compare({ r1: { "b.tsx": 5 } }, { r1: { "a.tsx": 4 } }, ["c.tsx"]);
  assert.deepEqual([raised, lowered], [[], []]);
});

test("a count that fell, or a deleted file, is reported and --lower writes it down, never up", () => {
  const baseline = { r1: { "a.tsx": 3, "gone.tsx": 2, "other.tsx": 1 }, r2: { "a.tsx": 1 } };
  const counts = { r1: { "a.tsx": 1 }, r2: { "a.tsx": 4 } };
  const scope = ["a.tsx", "gone.tsx"];
  const { lowered } = compare(counts, baseline, scope);
  assert.deepEqual(lowered.map((entry) => `${entry.rule} ${entry.path} ${entry.count}`),
    ["r1 a.tsx 1", "r1 gone.tsx 0"]);
  assert.deepEqual(lower(baseline, counts, scope), { r1: { "a.tsx": 1, "other.tsx": 1 }, r2: { "a.tsx": 1 } });
});

test("raises lists entries that grew or appeared between two versions", () => {
  const before = { r1: { "a.tsx": 2, "b.tsx": 1 } };
  const after = { r1: { "a.tsx": 3, "b.tsx": 1 }, r2: { "c.tsx": 1 } };
  assert.deepEqual(raises(before, after), [
    { rule: "r1", path: "a.tsx", was: 2, count: 3 },
    { rule: "r2", path: "c.tsx", was: 0, count: 1 },
  ]);
  assert.deepEqual(raises(after, before), []);
});

test("the baseline is written sorted, without empty rules", () => {
  assert.equal(formatBaseline({ z: { "b.ts": 1, "a.ts": 2 }, a: {} }), '{\n  "z": {\n    "a.ts": 2,\n    "b.ts": 1\n  }\n}\n');
});
