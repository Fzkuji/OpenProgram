import assert from "node:assert/strict";
import test from "node:test";

const { buildTopicTree } = await import("../../../components/memory/markdown/format.ts");

const page = (path) => ({ path, title: "", type: "", size: 1, mtime: 0 });

test("Topics are shown in the folders they are filed in, at every depth", () => {
  const tree = buildTopicTree([
    page("projects/gui-lens/model-analysis.md"),
    page("projects/gui-lens/overview.md"),
    page("projects/seaflow.md"),
    page("core.md"),
    page("academic-service/aaai-27/notes.md"),
  ]);
  assert.equal(tree.count, 5);
  assert.deepEqual(tree.pages.map((p) => p.path), ["core.md"]);
  assert.deepEqual(tree.folders.map((f) => f.name), ["academic-service", "projects"]);
  const projects = tree.folders[1];
  assert.equal(projects.count, 3);
  assert.deepEqual(projects.pages.map((p) => p.path), ["projects/seaflow.md"]);
  const guiLens = projects.folders[0];
  assert.equal(guiLens.path, "projects/gui-lens");
  assert.deepEqual(guiLens.pages.map((p) => p.path),
    ["projects/gui-lens/model-analysis.md", "projects/gui-lens/overview.md"]);
});
