/**
 * Move the export's source maps out of what the Worker serves.
 *
 * The browser bundle is built with hidden source maps (next.config.mjs).
 * After `next build` each `out/**\/*.map` moves to the same path under
 * `out-maps/`, with a copy of its chunk, so a character position a long
 * frame reports can be mapped (`openprogram performance report`). Release packages
 * copy only `out/`, so they carry no maps. Chunks are named by their
 * content, so maps of earlier builds stay until they are
 * {@link KEEP_DAYS} days old: a week's log still finds its maps.
 */
import { copyFileSync, existsSync, mkdirSync, readdirSync, renameSync, rmSync, statSync, utimesSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

export const KEEP_DAYS = 30;

function walk(directory) {
  if (!existsSync(directory)) return [];
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    return entry.isDirectory() ? walk(path) : entry.isFile() ? [path] : [];
  });
}

/** Move maps from `out` to `maps`; returns how many moved and how many old files were removed. */
export function moveSourceMaps(out, maps, { now = Date.now(), keepDays = KEEP_DAYS } = {}) {
  let moved = 0;
  const seconds = now / 1000;
  for (const path of walk(out)) {
    if (!path.endsWith(".map")) continue;
    const target = join(maps, relative(out, path));
    mkdirSync(dirname(target), { recursive: true });
    rmSync(target, { force: true });
    renameSync(path, target);
    utimesSync(target, seconds, seconds);
    const chunk = path.slice(0, -".map".length);
    if (existsSync(chunk)) {
      const copy = target.slice(0, -".map".length);
      copyFileSync(chunk, copy);
      utimesSync(copy, seconds, seconds);
    }
    moved += 1;
  }
  let removed = 0;
  const oldest = now - keepDays * 86_400_000;
  for (const path of walk(maps)) {
    if (statSync(path).mtimeMs < oldest) {
      rmSync(path, { force: true });
      removed += 1;
    }
  }
  return { moved, removed };
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const web = fileURLToPath(new URL("../../", import.meta.url));
  const { moved, removed } = moveSourceMaps(join(web, "out"), join(web, "out-maps"));
  console.log(`source maps: ${moved} moved to out-maps/, ${removed} older files removed`);
}
