import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

// Chromium runs an animation on an SVG element on the main thread: a turning
// svg restyles and repaints the page every frame (a running conversation's
// sidebar marker kept each window near 35% CPU). What turns is an HTML
// element around the drawing.
const web = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");

function* sources(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) yield* sources(full);
    else if (entry.name.endsWith(".tsx")) yield full;
  }
}

test("no svg or icon component carries animate-spin", () => {
  const found = [];
  for (const dir of ["app", "components", "lib"]) {
    for (const file of sources(path.join(web, dir))) {
      const text = readFileSync(file, "utf8");
      // An opening tag of an svg or of a capitalised icon component, up to its end.
      for (const match of text.matchAll(/<(svg|[A-Z][A-Za-z0-9]*(?:Icon|Circle|Loader2?))\b[^>]*?animate-spin/gs)) {
        found.push(`${path.relative(web, file)}: <${match[1]}>`);
      }
    }
  }
  assert.deepEqual(found, []);
});
