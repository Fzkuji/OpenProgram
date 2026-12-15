import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { folderPath, isFolderPath, nodeTitle } from "../../lib/workbench/json-canvas.ts";

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");

test("a folder is a file node whose path ends in a slash", () => {
  assert.equal(folderPath("plans"), "plans/");
  assert.equal(folderPath("plans/"), "plans/");
  assert.equal(folderPath("a/b//"), "a/b/");
  assert.equal(isFolderPath("plans/"), true);
  assert.equal(isFolderPath("plans"), false);
  assert.equal(isFolderPath("Makefile"), false);
  assert.equal(nodeTitle({ id: "a", type: "file", file: "docs/design/", x: 0, y: 0, width: 1, height: 1 }), "design");
  assert.equal(nodeTitle({ id: "b", type: "file", file: "docs/readme.md", x: 0, y: 0, width: 1, height: 1 }), "readme.md");
});

test("a typed folder path is offered only when it ends in a slash and stays in the project", async () => {
  // The hook module imports React and the socket client; read the helper's rule from source.
  const source = read("lib/files/use-project-file-search.ts");
  const body = source.match(/export function typedFolderPath\(query: string\): string \| null \{([\s\S]*?)\n\}/)[1];
  const typedFolderPath = new Function("query", body);
  assert.equal(typedFolderPath("plans/"), "plans/");
  assert.equal(typedFolderPath("./docs/design/"), "docs/design/");
  assert.equal(typedFolderPath("plans"), null);
  assert.equal(typedFolderPath("/etc/"), null);
  assert.equal(typedFolderPath("../up/"), null);
  assert.equal(typedFolderPath("/"), null);
  assert.match(source, /type: folders \? "all" : "file"/);
});

test("folders dropped from this project become folder cards; the root and other projects' folders do not", () => {
  const host = read("components/workbench/workbench-preview.tsx");
  assert.match(host, /if \(item\.type !== "dir"\) paths\.push\(item\.path\);\n\s*else if \(item\.path\.replace\(\/\\\/\+\$\/, ""\)\) paths\.push\(folderPath\(item\.path\)\);/);
  assert.match(host, /if \(dragged\.projectId === projectId\) \{[\s\S]*?continue;\n\s*\}\n\s*if \(item\.type === "dir"\) continue;/);
  assert.match(host, /if \(isFolderPath\(node\.file\)\) return <FolderCard/);
  assert.match(host, /useProjectFileSearch\(projectId, query, open, \{ folders: true \}\)/);
  const card = read("components/workbench/folder-card.tsx");
  assert.match(card, /"project_file_tree"/);
  assert.match(card, /writeProjectPaths\(event\.dataTransfer/);
});

test("a folder card's title bar says it is a folder, not a made-up extension", () => {
  const board = read("components/workbench/workbench.tsx");
  assert.match(board, /isFolderPath\(node\.file\) \? text\("FOLDER", "文件夹"\)/);
});
