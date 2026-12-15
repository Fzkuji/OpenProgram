import assert from "node:assert/strict";
import test from "node:test";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const web = fileURLToPath(new URL("../../../", import.meta.url));
const sources = (dir) => readdirSync(join(web, dir)).flatMap((name) => {
  const path = join(dir, name);
  return statSync(join(web, path)).isDirectory() ? sources(path) : /\.tsx?$/.test(name) ? [path] : [];
});

// Framed inside a toolbar the capsule never lines up with the buttons
// beside it: a choice of modes is a row of toolbar buttons, the chosen one pressed.
test("file previews and the workbench use no capsule switch", () => {
  const offenders = [...sources("components/files/preview"), ...sources("components/workbench")]
    .filter((path) => /CAPSULE_GROOVE|SlidingThumb/.test(readFileSync(join(web, path), "utf8")));
  assert.deepEqual(offenders, []);
  const toolbar = readFileSync(join(web, "components/files/preview/toolbar/preview-toolbar.tsx"), "utf8");
  assert.match(toolbar, /<ToolbarButton key=\{String\(option\.value\)\}[\s\S]*?pressed=\{option\.value === value\}/);
});
