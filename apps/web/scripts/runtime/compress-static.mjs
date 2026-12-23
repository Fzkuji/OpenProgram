/**
 * Write the export's scripts and styles a second and a third time,
 * compressed, for browsers on another computer: `app.js.br` and `app.js.gz`
 * beside `app.js`. The Worker sends them as they are
 * (openprogram/interfaces/server/frontend.py), so no request waits for a
 * compression. Browsers accept Brotli only over HTTPS; over plain HTTP they
 * take the gzip file.
 *
 * Runs last in `postbuild`, on the files as they are served. Scripts and
 * styles are compressed as far as Brotli goes, which takes about a minute of
 * processor time for the whole export: the results are kept in
 * `.next/cache/compressed` by content, so the next build compresses only the
 * files that changed. Pages are compressed when they are sent: the Worker reads
 * their text for the content security policy (owner_auth.py).
 */
import { createHash } from "node:crypto";
import { constants as fsConstants, existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { copyFile } from "node:fs/promises";
import { availableParallelism } from "node:os";
import { extname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { brotliCompress, constants, gzip } from "node:zlib";

/** Below this a compressed file saves nothing worth a second one. */
export const MINIMUM_BYTES = 500;
const KINDS = new Set([".js", ".css", ".json", ".svg"]);
/** Part of a kept result's name: raise it when the settings below change. */
const SETTINGS = "1";

const brotli = promisify(brotliCompress), gzipped = promisify(gzip);
const CODINGS = [
  { suffix: ".br", encode: (body) => brotli(body, { params: {
    [constants.BROTLI_PARAM_QUALITY]: 11,
    [constants.BROTLI_PARAM_SIZE_HINT]: body.length,
  } }) },
  { suffix: ".gz", encode: (body) => gzipped(body, { level: 9 }) },
];

function walk(directory) {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    return entry.isDirectory() ? walk(path) : entry.isFile() ? [path] : [];
  });
}

/** The files of the export in `out` that are also kept compressed. */
export function compressible(out) {
  const files = join(out, "_next", "static");
  return existsSync(files)
    ? walk(files).filter((path) => KINDS.has(extname(path)) && statSync(path).size >= MINIMUM_BYTES) : [];
}

/** Compress the export in `out`; the results are kept in `cache`. */
export async function compressStatic(out, cache, { jobs = Math.max(1, availableParallelism() - 1) } = {}) {
  mkdirSync(cache, { recursive: true });
  const used = new Set();
  const report = { files: 0, compressed: 0, bytes: 0, br: 0, gz: 0 };
  const work = compressible(out).flatMap((path) => CODINGS.map((coding) => ({ path, ...coding })));
  report.files = work.length / CODINGS.length;

  const one = async ({ path, suffix, encode }) => {
    const body = readFileSync(path);
    if (suffix === ".br") report.bytes += body.length;
    const target = path + suffix;
    const name = `${createHash("sha256").update(SETTINGS).update(body).digest("hex")}${suffix}`;
    const kept = join(cache, name);
    used.add(name);
    if (existsSync(kept)) await copyFile(kept, target, fsConstants.COPYFILE_FICLONE);
    else {
      const encoded = await encode(body);
      writeFileSync(target, encoded);
      report.compressed += 1;
      // Under its name only when whole: an interrupted build leaves no half of one.
      // Another file with the same content may have kept it meanwhile, and Windows
      // replaces no file that a third one is copied from.
      if (!existsSync(kept)) {
        writeFileSync(`${kept}.tmp`, encoded);
        renameSync(`${kept}.tmp`, kept);
      }
    }
    report[suffix.slice(1)] += statSync(target).size;
  };
  let next = 0;
  await Promise.all(Array.from({ length: jobs }, async () => {
    while (next < work.length) await one(work[next++]);
  }));
  // What this export does not hold goes: the cache is as large as one export.
  for (const name of readdirSync(cache)) if (!used.has(name)) rmSync(join(cache, name), { force: true });
  return report;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  // zlib works on libuv's threads, four unless told otherwise before the first use.
  process.env.UV_THREADPOOL_SIZE ??= String(Math.max(4, availableParallelism() - 1));
  const web = fileURLToPath(new URL("../../", import.meta.url));
  const started = performance.now(), before = process.cpuUsage();
  const { files, compressed, bytes, br, gz } = await compressStatic(join(web, "out"), join(web, ".next", "cache", "compressed"));
  const cpu = process.cpuUsage(before);
  const mb = (count) => `${(count / 1e6).toFixed(1)} MB`;
  console.log(`compressed files: ${files} files of ${mb(bytes)} as ${mb(br)} (br) and ${mb(gz)} (gz); `
    + `${compressed} written anew in ${((performance.now() - started) / 1000).toFixed(1)} s, `
    + `${((cpu.user + cpu.system) / 1e6).toFixed(1)} s of processor time`);
}
