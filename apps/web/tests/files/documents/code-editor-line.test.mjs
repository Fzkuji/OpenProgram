/**
 * The line a code editor opens at: the editor's cursor once it was moved,
 * else the line the selection begins on; and a hunk's first change.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });

const { lineInView } = await import("../../../lib/files/code-editors.ts");
const { hunkFirstChange, reviewRows, workingLine } = await import("../../../components/center-tabs/review/review-diff-rows.ts");

function host(html) {
  const element = document.createElement("div");
  element.innerHTML = html;
  document.body.append(element);
  return element;
}

test("the moved cursor of the text editor names the line, a hidden editor does not", () => {
  window.getSelection = () => null;
  assert.equal(lineInView(host('<div data-cursor-line="7"></div>')), 7);
  assert.equal(lineInView(host('<div hidden><div data-cursor-line="7"></div></div>')), undefined);
  assert.equal(lineInView(null), undefined);
});

test("the line the selection begins on is used in the read-only view", () => {
  const view = host('<div data-line="3"><span>a</span></div><div data-line="4"><span>b</span></div>');
  const select = (node) => { window.getSelection = () => ({ rangeCount: 1, getRangeAt: () => ({ startContainer: node }) }); };
  select(view.querySelector('[data-line="4"] span').firstChild);
  assert.equal(lineInView(view), 4);
  select(document.body);
  assert.equal(lineInView(view), undefined);
});

test("a hunk opens at its first change", () => {
  assert.equal(hunkFirstChange({ new_start: 10, lines: [" a", " b", "-c", "+d"] }), 12);
  assert.equal(hunkFirstChange({ new_start: 1, lines: ["+a"] }), 1);
  assert.equal(hunkFirstChange({ new_start: 0, lines: ["-a"] }), 1);
});

test("each row of a diff names its line in the working file", () => {
  const rows = reviewRows("@@ -10,4 +10,3 @@\n a\n-b\n-c\n+d\n e\n@@ -40,2 +39,1 @@\n f\n-g\n@@ -1,1 +0,0 @@\n-h\n");
  assert.deepEqual(rows.map((row, index) => (row.kind === "hunk" ? "@" : workingLine(rows, index))), ["@", 10, 11, 11, 11, 12, "@", 39, 40, "@", 1]);
});
