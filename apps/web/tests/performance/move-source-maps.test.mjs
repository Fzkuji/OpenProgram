/**
 * The export's source maps leave out/ (what the Worker serves) for out-maps/,
 * each with a copy of its chunk; maps of builds a month old are removed.
 */
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, utimesSync, writeFileSync } from "node:fs";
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
  writeFileSync(stale, "{}");
  const now = Date.now();
  const longAgo = (now - 40 * 86_400_000) / 1000;
  utimesSync(stale, longAgo, longAgo);

  assert.deepEqual(moveSourceMaps(out, maps, { now }), { moved: 1, removed: 1 });
  assert.equal(existsSync(join(chunks, "a.js.map")), false, "nothing to fetch beside the chunk");
  assert.equal(readFileSync(join(chunks, "a.js"), "utf8"), "a()", "the chunk stays served");
  assert.equal(readFileSync(join(maps, "_next", "static", "chunks", "a.js.map"), "utf8"), "{}");
  assert.equal(readFileSync(join(maps, "_next", "static", "chunks", "a.js"), "utf8"), "a()");
  assert.equal(existsSync(stale), false);
});
