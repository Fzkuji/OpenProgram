import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { fittedSize, resizedRect } from "../../lib/workbench/json-canvas.ts";
import { carriesProjectPaths, draggedRows, readProjectPaths, writeProjectPaths, PROJECT_PATHS_TYPE } from "../../lib/files/project-path-drag.ts";

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");

function transfer() {
  const store = new Map();
  return {
    get types() { return [...store.keys()]; },
    setData: (type, value) => store.set(type, value),
    getData: (type) => store.get(type) ?? "",
  };
}

test("rows dragged out of a file tree carry their project and paths", () => {
  const data = transfer();
  assert.equal(carriesProjectPaths(data), false);
  writeProjectPaths(data, { projectId: "p1", items: [{ path: "docs/a.png", type: "file" }, { path: "docs", type: "dir" }] });
  assert.equal(carriesProjectPaths(data), true);
  assert.deepEqual(readProjectPaths(data), { projectId: "p1", items: [{ path: "docs/a.png", type: "file" }, { path: "docs", type: "dir" }] });
});

test("a dragged path that leaves the project, or a broken payload, is not read", () => {
  const data = transfer();
  data.setData(PROJECT_PATHS_TYPE, JSON.stringify({ projectId: "p1", items: [{ path: "../secret", type: "file" }, { path: "/etc/passwd" }] }));
  assert.equal(readProjectPaths(data), null);
  data.setData(PROJECT_PATHS_TYPE, "{not json");
  assert.equal(readProjectPaths(data), null);
});

test("dragging a selected row takes the whole selection; any other row goes alone", () => {
  assert.deepEqual(draggedRows("b", ["a", "b"]), ["a", "b"]);
  assert.deepEqual(draggedRows("c", ["a", "b"]), ["c"]);
});

test("a resize that keeps the shape follows the side dragged further", () => {
  const rect = { x: 0, y: 0, width: 400, height: 200 };
  assert.deepEqual(resizedRect(rect, "se", 200, 0, true), { x: 0, y: 0, width: 600, height: 300 });
  assert.deepEqual(resizedRect(rect, "se", 0, 100, true), { x: 0, y: 0, width: 600, height: 300 });
  // Dragging the top-left corner keeps the bottom-right one where it is.
  assert.deepEqual(resizedRect(rect, "nw", 200, 0, true), { x: 200, y: 100, width: 200, height: 100 });
  // Free resizing is unchanged.
  assert.deepEqual(resizedRect(rect, "se", 200, 0), { x: 0, y: 0, width: 600, height: 200 });
});

test("a kept shape never shrinks a card under the smallest size", () => {
  const next = resizedRect({ x: 0, y: 0, width: 400, height: 200 }, "se", -1000, -1000, true);
  assert.ok(next.width >= 80 && next.height >= 48);
  assert.ok(Math.abs(next.width / next.height - 2) < 0.05);
});

test("a picture's card takes the picture's shape", () => {
  assert.deepEqual(fittedSize({ width: 1600, height: 900 }, 420), { width: 420, height: 236 });
  assert.deepEqual(fittedSize({ width: 300, height: 600 }, 420), { width: 210, height: 420 });
  assert.deepEqual(fittedSize({ width: 100, height: 50 }, 420), { width: 100, height: 50 }, "a small picture keeps its size");
  assert.deepEqual(fittedSize({ width: 0, height: 0 }, 420), { width: 420, height: 420 });
});

test("a card shows its chrome only when selected, its controls only in use", () => {
  const css = read("components/workbench/workbench.module.css");
  assert.match(css, /\.card\[data-selected\] \.cardHeader,\n\.card\[data-live\] \.cardHeader \{ visibility: visible; \}/);
  assert.match(css, /\.card:not\(\[data-live\]\) \.cardBody :global\(\[role="toolbar"\]\) \{ display: none; \}/);
  assert.match(css, /\.root:not\(:hover\):not\(:focus-within\) \[data-quiet\]/);
  // The board's controls are the graph view's own: its rails and selection bar.
  const boardSource = read('components/workbench/workbench.tsx');
  for (const control of ['dag-tool-rail', 'dag-tool-btn', 'dag-zoom-readout', 'dag-select-bar', 'dag-select-act', 'dag-select-danger']) assert.ok(boardSource.includes(control), control);
  assert.doesNotMatch(boardSource, /styles\.bar\b/);
  const board = read("components/workbench/workbench.tsx");
  assert.match(board, /resizedRect\(g\.rect, g\.corner, (?:dx \/ v\.zoom|nextDx), (?:dy \/ v\.zoom|nextDy), g\.keepsRatio !== event\.shiftKey\)/);
  assert.match(board, /snapToGrid && !event\.altKey/);
  assert.match(board, /event\.dataTransfer\.dropEffect = allowed === "move" \? "move"/);
  const tree = read("components/files/explorer/pierre-file-tree.tsx");
  assert.match(tree, /writeProjectPaths\(event\.dataTransfer, \{ projectId, items \}\)/);
});
