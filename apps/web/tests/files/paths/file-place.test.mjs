/** The place at the end of a file link: written by the search tool, read by the viewer. */
import assert from "node:assert/strict";
import test from "node:test";
import { parsePlace, placeEnd, placeFragment, placeText, withoutPlace } from "../../../lib/files/file-place.ts";
import { codeSpanPath, linkHrefPath, localPathHref } from "../../../lib/files/prose-file-paths.ts";

const en = (text) => text, zh = (_, text) => text;

test("an end names its place, and the path stays the file's", () => {
  assert.deepEqual(parsePlace("page=12"), { page: 12 });
  assert.deepEqual(parsePlace("L40"), { line: 40 });
  assert.deepEqual(parsePlace("sheet=%E8%B4%B9%E7%94%A8%26row%3D3&row=5"), { sheet: "费用&row=3", row: 5 });
  assert.equal(parsePlace("introduction"), null, "a heading of a Markdown file");
  assert.equal(parsePlace("sheet=%E8&row=1"), null, "broken encoding");
  assert.equal(withoutPlace("C:/a b/report.pdf#page=12"), "C:/a b/report.pdf");
  assert.equal(placeEnd("/a/deck.pptx#slide=3"), "slide=3");
  assert.equal(placeEnd("/a/deck.pptx"), undefined);
  assert.equal(linkHrefPath("C:/a%20b/%E8%B4%B9.xlsx#sheet=Kosten%202026&row=5"), "C:/a b/费.xlsx");
});

test("a place written as an end reads back the same", () => {
  for (const place of [{ page: 3 }, { slide: 1 }, { chapter: 4 }, { cell: 2 }, { line: 9 }, { sheet: "Q1 & Q2 #1", row: 7 }]) {
    assert.deepEqual(parsePlace(placeFragment(place)), place);
  }
  assert.equal(placeFragment({}), undefined);
});

test("a place in words", () => {
  assert.equal(placeText({ sheet: "Costs", row: 5, end_row: 20 }, en), "sheet Costs, rows 5–20");
  assert.equal(placeText({ page: 12 }, zh), "第 12 页");
  assert.equal(placeText({}, en), "");
});

test("a link leads to a file in a network folder, and to one with signs a command would have in its name", () => {
  assert.equal(linkHrefPath("%5C%5Csrv/share/a%20b.pdf#page=2"), "\\\\srv/share/a b.pdf");
  assert.equal(localPathHref("%5C%5Csrv/share/a%20b.pdf#page=2"), "\\\\srv/share/a b.pdf");
  assert.equal(localPathHref("//srv/share/a.pdf"), null, "a web address without its scheme");
  assert.equal(linkHrefPath("C:/docs/cost=$5;{a}%20%20b.txt#L1"), "C:/docs/cost=$5;{a}  b.txt");
  assert.equal(codeSpanPath("/bin/x --a=$HOME; ls"), null, "a command in a code span is no path");
});
