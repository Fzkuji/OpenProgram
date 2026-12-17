/**
 * Name the export's build by what is in it.
 *
 * Next picks a random build id and writes it into every page and payload. The
 * client router loads a page in full when the payload it fetched has another
 * id than the one it runs, since the chunks it holds may not fit. So the id
 * has to change with the chunks, and only with them: this step replaces it by
 * a hash of `_next/static/`. Two builds of one commit get the same id, and a
 * change that leaves every chunk alone leaves every other page alone.
 *
 * A build that skips this step (`next build` by hand, the profiling build)
 * keeps Next's random id, which is safe.
 */
import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync, renameSync, writeFileSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";

function walk(directory) {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    return entry.isDirectory() ? walk(path) : entry.isFile() ? [path] : [];
  });
}

/** Give the export in `out` its content's id; returns the id and how many pages carry it. */
export function nameBuildByContent(out) {
  const files = join(out, "_next", "static");
  const folders = readdirSync(files).filter((name) => existsSync(join(files, name, "_buildManifest.js")));
  if (folders.length !== 1) throw new Error(`expected one build folder in ${files}, found ${folders.length}`);
  const [current] = folders;

  const hash = createHash("sha256");
  const entries = walk(files).map((path) => {
    const name = relative(files, path).split(sep).join("/");
    return [name.startsWith(`${current}/`) ? name.slice(current.length) : name, path];
  });
  for (const [name, path] of entries.sort(([a], [b]) => (a < b ? -1 : 1))) {
    hash.update(`${name}\0${createHash("sha256").update(readFileSync(path)).digest("hex")}\n`);
  }
  // Digits only, as long as Next's own: an ad blocker may drop a path with "ad" in it.
  const id = (BigInt(`0x${hash.digest("hex")}`) % 10n ** 21n).toString().padStart(21, "0");

  let pages = 0;
  for (const path of walk(out)) {
    if (!/\.(html|txt)$/.test(path)) continue;
    const text = readFileSync(path, "utf8");
    if (!text.includes(current)) continue;
    pages += 1;
    if (id !== current) writeFileSync(path, text.replaceAll(current, id));
  }
  if (!pages) throw new Error(`no page carries the build id ${current}: Next writes it somewhere else now`);
  // Next also leaves an empty folder of that name in _next/.
  for (const parent of id === current ? [] : [files, join(out, "_next")]) {
    if (existsSync(join(parent, current))) renameSync(join(parent, current), join(parent, id));
  }
  return { id, pages };
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const { id, pages } = nameBuildByContent(fileURLToPath(new URL("../../out/", import.meta.url)));
  console.log(`build id: ${id}, from the content of _next/static/, in ${pages} pages`);
}
