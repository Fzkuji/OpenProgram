/**
 * The export's source maps leave out/ (what the Worker serves) for out-maps/,
 * each with a copy of its chunk; maps go a week after a build replaced them.
 */
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

const { moveSourceMaps } = await import("../../scripts/runtime/move-source-maps.mjs");

test("maps move out of the export with their chunks; old ones are pruned", () => {
  const root = mkdtempSync(join(tmpdir(), "maps-"));
  const out = join(root, "out");
  const maps = join(root, "out-maps");
  const chunks = join(out, "_next", "static", "chunks");
  mkdirSync(chunks, { recursive: true });
  writeFileSync(join(chunks, "a.js"), "a()");
  writeFileSync(join(chunks, "a.js.map"), "{}");
  writeFileSync(join(out, "index.html"), "<html>");
  mkdirSync(join(maps, "old"), { recursive: true });
  const stale = join(maps, "old", "b.js.map");
  const replaced = join(maps, "old", "served-until-now.js.map");
  const now = Date.now();
  for (const [path, days] of [[stale, 40], [replaced, 20]]) {
    writeFileSync(path, "{}");
    utimesSync(path, now / 1000 - days * 86_400, now / 1000 - days * 86_400);
  }

  assert.deepEqual(moveSourceMaps(out, maps, { now }), { moved: 1, removed: 1 });
  assert.equal(existsSync(join(chunks, "a.js.map")), false, "nothing to fetch beside the chunk");
  assert.equal(readFileSync(join(chunks, "a.js"), "utf8"), "a()", "the chunk stays served");
  assert.equal(readFileSync(join(maps, "_next", "static", "chunks", "a.js.map"), "utf8"), "{}");
  assert.equal(readFileSync(join(maps, "_next", "static", "chunks", "a.js"), "utf8"), "a()");
  assert.equal(existsSync(stale), false);
  assert.ok(existsSync(replaced), "the log of the last days names the chunks of the build that ran in them");
  const build = (days) => {
    writeFileSync(join(chunks, "a.js.map"), "{}");
    return moveSourceMaps(out, maps, { now: now + days * 86_400_000 }).removed;
  };
  assert.deepEqual([build(7), existsSync(replaced)], [0, true]);
  assert.deepEqual([build(9), existsSync(replaced)], [1, false], "its time went on when it was replaced, and not after that");
  assert.ok(existsSync(join(maps, "_next", "static", "chunks", "a.js.map")));
});

test("a map is kept under the name of the file that names it, and nothing served names one", () => {
  const root = mkdtempSync(join(tmpdir(), "maps-"));
  const [out, maps] = [join(root, "out"), join(root, "out-maps")];
  const chunks = join(out, "_next", "static", "chunks");
  mkdirSync(chunks, { recursive: true });
  const files = {
    "a.js": "a()\n\n//# sourceMappingURL=0rs%5Fb.js.map", "0rs_b.js.map": "map of a",
    "b.css": ".b{}\n/*# sourceMappingURL=other.css.map*/", "other.css.map": "map of b",
    "c.js": 'c("//# sourceMappingURL=not-the-last.js.map");c()',
    "polyfill.js": "p()", "polyfill.js.map": "map of p",
    "gone.js": "g()\n//# sourceMappingURL=gone-elsewhere.js.map",
  };
  for (const [name, text] of Object.entries(files)) writeFileSync(join(chunks, name), text);

  assert.equal(moveSourceMaps(out, maps).moved, 3);
  const read = (folder, name) => readFileSync(join(folder, "_next", "static", "chunks", name), "utf8");
  assert.deepEqual(readdirSync(chunks).sort(), ["a.js", "b.css", "c.js", "gone.js", "polyfill.js"]);
  assert.deepEqual([read(out, "a.js"), read(out, "b.css"), read(out, "gone.js")], ["a()\n", ".b{}", "g()"]);
  assert.equal(read(out, "c.js"), files["c.js"]);
  assert.deepEqual(["a.js", "b.css", "polyfill.js"].map((name) => read(maps, `${name}.map`)), ["map of a", "map of b", "map of p"]);
  assert.equal(read(maps, "a.js"), read(out, "a.js"), "the copy has the positions of what was served");
});

test("the absolute path a Windows build leaves in a map becomes the source's name on other systems", () => {
  const moved = (repository, source) => {
    const root = mkdtempSync(join(tmpdir(), "maps-"));
    mkdirSync(join(root, "out"));
    writeFileSync(join(root, "out", "a.js.map"), JSON.stringify({ sources: [source], sourcesContent: [`open("${source}")`] }));
    moveSourceMaps(join(root, "out"), join(root, "out-maps"), { repository });
    return JSON.parse(readFileSync(join(root, "out-maps", "a.js.map"), "utf8"));
  };
  const source = "C:/a (b)/apps/web/components/x.tsx";
  assert.deepEqual(moved("c:\\a (b)\\", source), {
    sources: ["turbopack:///[project]/apps/web/components/x.tsx"], sourcesContent: [`open("${source}")`],
  });
  assert.deepEqual(moved("C:\\a\\", source).sources, [source], "another folder");
  assert.deepEqual(moved("/a/", "/a/apps/web/x.tsx").sources, ["/a/apps/web/x.tsx"], "other systems need no change");
});
