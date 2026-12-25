import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { thumbnailRects } from "../../lib/workbench/workbench-thumbnail.ts";

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");

test("a workbench thumbnail keeps its layout's proportions, centred, groups under cards", () => {
  const rects = thumbnailRects([
    { type: "text", x: 100, y: 100, w: 100, h: 50, color: null },
    { type: "group", x: 0, y: 0, w: 400, h: 200, color: "4" },
  ], 280, 168, 14);
  assert.equal(rects[0].type, "group", "groups are drawn first");
  const group = rects[0];
  assert.ok(Math.abs(group.w / group.h - 2) < 1e-9, "same aspect as the layout");
  assert.ok(Math.abs(group.x - (280 - group.w) / 2) < 1e-9 && Math.abs(group.y - (168 - group.h) / 2) < 1e-9, "centred");
  assert.ok(group.x >= 14 - 1e-9 && group.y >= 14 - 1e-9, "inside the padding");
  assert.deepEqual(thumbnailRects([], 280, 168), []);
});

test("History lists each project's workbenches in a tab of their own", () => {
  const page = read("components/projects/projects-page.tsx");
  assert.match(page, /PROJECT_TABS: ProjectTab\[\] = \["chats", "board", "workbenches",/);
  assert.match(page, /<ProjectWorkbenches key=\{selected\.id\} projectId=\{selected\.id\} query=\{query\} \/>/);
  const tab = read("components/workbench/project-workbenches.tsx");
  assert.match(tab, /\/api\/projects\/\$\{encodeURIComponent\(projectId\)\}\/workbenches/);
  assert.match(tab, /openFileTab\(projectId, path\)/);
});
