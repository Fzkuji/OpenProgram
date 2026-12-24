import assert from "node:assert/strict";
import test from "node:test";
import { matchPieces, matchRanges } from "../../../components/files/explorer/text-search-match.ts";

const plain = { regex: false, matchCase: false };

test("the matching parts of a line are found as the search reads the query", () => {
  assert.deepEqual(matchRanges("a.b A.B axb", "a.b", plain), [[0, 3], [4, 7]]);
  assert.deepEqual(matchRanges("a.b A.B axb", "a.b", { regex: false, matchCase: true }), [[0, 3]]);
  assert.deepEqual(matchRanges("a.b axb", "a.b", { regex: true, matchCase: false }), [[0, 3], [4, 7]]);
  assert.deepEqual(matchRanges("第一行 单位", "单位", plain), [[4, 6]]);
  assert.deepEqual(matchRanges("C:\\a/b [x] {y}", "\\a/b [x] {y}", plain), [[2, 14]]);
});

test("a pattern JavaScript cannot read, or would take long for, marks nothing", () => {
  assert.deepEqual(matchRanges("abc", "(?P<x>a)", { regex: true, matchCase: false }), []);
  assert.deepEqual(matchRanges("a".repeat(500) + "!", "(a+)+$", { regex: true, matchCase: false }), []);
  assert.deepEqual(matchRanges("abc", "x*", { regex: true, matchCase: false }), []);
});

test("a row shows the match without the indentation, also one far to the right", () => {
  assert.deepEqual(matchPieces("    x = apple;", [[8, 13]]), [{ text: "x = ", match: false }, { text: "apple", match: true }, { text: ";", match: false }]);
  const far = matchPieces("  " + "x".repeat(300) + "apple", [[302, 307]]);
  assert.equal(far[0].text, "…");
  assert.deepEqual(far.at(-1), { text: "apple", match: true });
  assert.ok(far[1].text.length < 60);
  assert.deepEqual(matchPieces("  plain", []), [{ text: "plain", match: false }]);
});
