import assert from "node:assert/strict";
import test from "node:test";
import { delimiterForPath, parseDelimited, serializeDelimited } from "../../../lib/documents/tabular.ts";

test("delimiterForPath detects csv and tsv", () => {
  assert.equal(delimiterForPath("data/metrics.csv"), ",");
  assert.equal(delimiterForPath("data/metrics.TSV"), "\t");
});

test("parseDelimited and serializeDelimited handle quotes, commas, and newlines", () => {
  const input = 'name,note,score\n"Alice, A.","line 1\nline 2",95\n"Bob ""B""",ok,88\n';
  const rows = parseDelimited(input, ",");
  assert.deepEqual(rows, [
    ["name", "note", "score"],
    ["Alice, A.", "line 1\nline 2", "95"],
    ['Bob "B"', "ok", "88"],
  ]);
  assert.equal(serializeDelimited(rows, ","), input);
});

test("parseDelimited supports TSV round-trip", () => {
  const rows = [["a", "b"], ["1", "2\t3"]];
  const tsv = serializeDelimited(rows, "\t");
  assert.deepEqual(parseDelimited(tsv, "\t"), rows);
});
