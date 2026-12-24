/**
 * Move the export's source maps out of what the Worker serves.
 *
 * Turbopack ends each script and style with a comment that names its map,
 * whose file name is another one than the script's. After `next build` this
 * step removes the comment, so the browser never asks for a map, and moves
 * each `out/**\/*.map` below `out-maps/` under the name of its file plus
 * `.map`, with a copy of the file. A character position a long frame reports
 * can then be mapped (`openprogram performance report`). Release packages
 * copy only `out/`, so they carry no maps. Chunks are named by their
 * content, so maps of earlier builds stay for {@link KEEP_DAYS} days after a
 * build replaced them: a week's log still finds its maps. The time of a file is
 * the last moment its chunk belonged to the newest build.
 *
 * On Windows, Turbopack leaves the absolute path of a module the React Compiler
 * changed as it is. Such a source gets the name it has on other systems:
 * `turbopack:///[project]/` and its path in the repository.
 */
import { copyFileSync, existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

export const KEEP_DAYS = 8;

/** The last line of a script or a style that has a map. */
const MAP_COMMENT = /\n(?:\/\/# sourceMappingURL=([^\s*]+)|\/\*# sourceMappingURL=([^\s*]+)\s*\*\/)\s*$/;

function walk(directory) {
  if (!existsSync(directory)) return [];
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    return entry.isDirectory() ? walk(path) : entry.isFile() ? [path] : [];
  });
}

/** Take the comment off the end of `file`; returns the map it named. */
function detachMap(file) {
  const text = readFileSync(file, "utf8");
  const comment = MAP_COMMENT.exec(text.slice(-512));
  if (!comment) return null;
  writeFileSync(file, text.slice(0, text.length - comment[0].length));
  return join(dirname(file), decodeURIComponent(comment[1] ?? comment[2]));
}

/** Finds `repository` at the start of a JSON string, or null on systems whose maps hold no absolute path. */
function absoluteSources(repository) {
  if (!/^[A-Za-z]:/.test(repository)) return null;
  const folder = repository.replaceAll("\\", "/").replace(/\/*$/, "/");
  return new RegExp(`(?<!\\\\)"${folder.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`, "gi");
}

/** Move maps from `out` to `maps`; returns how many moved and how many old files were removed. */
export function moveSourceMaps(out, maps, { now = Date.now(), keepDays = KEEP_DAYS, repository = "" } = {}) {
  const absolute = absoluteSources(repository);
  let moved = 0;
  const seconds = now / 1000;
  const kept = walk(maps).map((path) => ({ path, at: statSync(path).mtimeMs }));
  const newest = kept.reduce((latest, { at }) => Math.max(latest, at), 0);
  const move = (map, file) => {
    const copy = join(maps, relative(out, file));
    const target = `${copy}.map`;
    mkdirSync(dirname(target), { recursive: true });
    rmSync(target, { force: true });
    renameSync(map, target);
    if (absolute) writeFileSync(target, readFileSync(target, "utf8").replace(absolute, '"turbopack:///[project]/'));
    if (existsSync(file)) copyFileSync(file, copy);
    for (const path of [target, copy]) if (existsSync(path)) utimesSync(path, seconds, seconds);
    moved += 1;
  };
  for (const file of walk(join(out, "_next", "static"))) {
    const map = /\.(js|css)$/.test(file) ? detachMap(file) : null;
    if (map && existsSync(map)) move(map, file);
  }
  // A script that names no map (Next's polyfills for old browsers).
  for (const map of walk(out)) if (map.endsWith(".map")) move(map, map.slice(0, -".map".length));
  // What the build before this one made was served until now. A second less keeps the two builds apart.
  if (moved) {
    for (const { path, at } of kept) {
      if (at === newest && statSync(path).mtimeMs < now - 1000) utimesSync(path, seconds - 1, seconds - 1);
    }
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
  const { moved, removed } = moveSourceMaps(join(web, "out"), join(web, "out-maps"), { repository: join(web, "../../") });
  console.log(`source maps: ${moved} moved to out-maps/, ${removed} older files removed`);
}
