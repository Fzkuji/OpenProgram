/**
 * Decide, before a build, whether the bundler's cache may be used.
 *
 * Turbopack keeps what it computed in `.next/cache/turbopack` and checks every
 * source it read when it starts again. Four things it does not do, done here:
 *
 * - It does not notice another version of the tools a module goes through: the
 *   code of a loader (scripts/runtime/bot-frame-clock.cjs), the packages that
 *   Babel, PostCSS and Tailwind are, or Node. A cache made with others is removed.
 * - It holds one configuration. The profiling build (next.config.mjs) in the
 *   same folder made the next production build compute everything again, so
 *   each kind has a folder, and the one that builds next is moved into place.
 * - It keeps a failure. A style sheet that PostCSS refused is not known to have
 *   been read, so the same error came back after it was corrected. A cache is
 *   used only when the bundle it was last used for was made ({@link bundleMade}).
 * - It has no size limit. Past {@link MAX_BYTES} the cache is removed.
 *
 * A build without a cache gives the same files, only later.
 *
 * It takes the lock of `next build` meanwhile: a second build started in the
 * same folder must not remove the cache the first one is reading.
 */
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

/** Several times what one kind of build writes (about 360 MB). */
export const MAX_BYTES = 1500 * 1024 * 1024;

/** What a cached result depends on and Turbopack does not check, relative to the Web's folder. */
export const TOOLS = [
  "../../package-lock.json",
  "../../.gitignore",
  ".gitignore",
  "next.config.mjs",
  "postcss.config.mjs",
  "scripts/postcss-framework7-scope.cjs",
  "scripts/postcss-has-ancestor.cjs",
  "scripts/postcss-katex-fonts.cjs",
  "scripts/runtime/bot-frame-clock.cjs",
];

function toolsStamp(web) {
  const hash = createHash("sha256").update(process.version);
  for (const name of TOOLS) {
    const path = join(web, name);
    hash.update(`\0${name}\0`).update(existsSync(path) ? readFileSync(path) : "");
  }
  return hash.digest("hex");
}

function bytesIn(directory) {
  return readdirSync(directory, { withFileTypes: true }).reduce((total, entry) => {
    const path = join(directory, entry.name);
    return total + (entry.isDirectory() ? bytesIn(path) : statSync(path).size);
  }, 0);
}

function readRecord(path) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return null;
  }
}

/** Put the cache of `kind` in place, if it can be used; says what was done and why. */
export function useBundlerCache(web, kind, { maxBytes = MAX_BYTES } = {}) {
  const cache = join(web, ".next", "cache");
  mkdirSync(cache, { recursive: true });
  // What webpack left there (2 GB a build) before Turbopack made the bundle.
  rmSync(join(cache, "webpack"), { recursive: true, force: true });
  const inUse = join(cache, "turbopack");
  const record = join(cache, "turbopack.json");
  const tools = toolsStamp(web);
  const before = readRecord(record);
  if (before?.building) rmSync(inUse, { recursive: true, force: true });
  const aside = (name) => join(cache, `turbopack-${name}`);

  // Without the record nothing says what a folder holds, so it goes first: a
  // step that ends in between leaves a cache that is removed, not a wrong one.
  rmSync(record, { force: true });
  if (existsSync(inUse) && before?.kind && before.kind !== kind) {
    rmSync(aside(before.kind), { recursive: true, force: true });
    renameSync(inUse, aside(before.kind));
  } else if (!before?.kind) {
    rmSync(inUse, { recursive: true, force: true });
  }
  if (!existsSync(inUse) && existsSync(aside(kind))) renameSync(aside(kind), inUse);

  let said = existsSync(inUse) ? "used" : before?.building ? "removed: the last bundle was not made" : "none yet";
  if (before?.tools !== tools) {
    for (const name of readdirSync(cache)) {
      if (/^turbopack(-|$)/.test(name)) rmSync(join(cache, name), { recursive: true, force: true });
    }
    if (said === "used") said = "removed: it was made with other tools or settings";
  } else if (said === "used") {
    const size = bytesIn(inUse);
    if (size > maxBytes) {
      rmSync(inUse, { recursive: true, force: true });
      said = `removed: ${Math.round(size / 2 ** 20)} MB is past its limit`;
    }
  }
  writeFileSync(record, JSON.stringify({ kind, tools, building: true }));
  return said;
}

/** The bundle is made, so what the cache holds is right. Next calls it before the type check (next.config.mjs). */
export function bundleMade(web) {
  const record = join(web, ".next", "cache", "turbopack.json");
  const { building, ...rest } = readRecord(record) ?? {};
  if (building) writeFileSync(record, JSON.stringify(rest));
}

/** Run `step` under the lock `next build` holds while it runs (`.next/lock`); false when a build has it. */
export async function withBuildLock(web, step) {
  const require = createRequire(import.meta.url);
  await require("next/dist/build/swc").loadBindings();
  mkdirSync(join(web, ".next"), { recursive: true });
  const lock = require("next/dist/build/lockfile").Lockfile.tryAcquire(join(web, ".next", "lock"));
  if (!lock) return false;
  try {
    step();
  } finally {
    lock.unlockSync();
  }
  return true;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const kind = process.env.OPENPROGRAM_WEB_PROFILING === "1" ? "profiling" : "production";
  const web = fileURLToPath(new URL("../../", import.meta.url));
  const free = await withBuildLock(web, () => console.log(`bundler cache (${kind}): ${useBundlerCache(web, kind)}`));
  if (!free) {
    console.error("another build of the Web runs in this folder; wait for it to end");
    process.exitCode = 1;
  }
}
