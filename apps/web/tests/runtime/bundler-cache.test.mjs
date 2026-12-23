/**
 * The bundler's cache is used by the next build of the same kind and dropped
 * when Turbopack would not notice that what it holds is wrong, or is too much.
 */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";

import { bundleMade, TOOLS, useBundlerCache, withBuildLock } from "../../scripts/runtime/bundler-cache.mjs";

const WEB = fileURLToPath(new URL("../../", import.meta.url));
const root = mkdtempSync(join(tmpdir(), "cache-"));
after(() => rmSync(root, { recursive: true, force: true }));

let web;
let cache;
beforeEach(() => {
  web = join(mkdtempSync(join(root, "repo-")), "apps", "web");
  cache = join(web, ".next", "cache");
  for (const name of TOOLS) {
    mkdirSync(dirname(join(web, name)), { recursive: true });
    writeFileSync(join(web, name), name);
  }
});

/** What a build does: takes the cache that is there, or fills one, and says so when the bundle is made. */
function build(kind, { fails = false, ...options } = {}) {
  const said = useBundlerCache(web, kind, options);
  const file = join(cache, "turbopack", "v1", "data");
  const found = existsSync(file) ? readFileSync(file, "utf8") : null;
  mkdirSync(dirname(file), { recursive: true });
  writeFileSync(file, found ?? kind);
  if (!fails) bundleMade(web);
  return [said.split(":")[0], found];
}

test("a build finds the cache of the one before, also after a build of the other kind", () => {
  assert.deepEqual(build("production"), ["none yet", null]);
  assert.deepEqual(build("production"), ["used", "production"]);
  assert.deepEqual(build("profiling"), ["none yet", null]);
  assert.deepEqual(build("production"), ["used", "production"]);
  assert.deepEqual(build("profiling"), ["used", "profiling"]);
});

test("another version of a tool or a setting leaves no cache of either kind", () => {
  for (const name of TOOLS) {
    build("profiling");
    build("production");
    writeFileSync(join(web, name), `${name} changed again`);
    assert.deepEqual(build("production"), ["removed", null], name);
    assert.deepEqual(build("profiling"), ["none yet", null], name);
  }
});

test("a cache past the limit is removed, and so is what webpack left", () => {
  build("production");
  writeFileSync(join(cache, "turbopack", "v1", "data"), "x".repeat(2000));
  assert.deepEqual(build("production", { maxBytes: 2000 }), ["used", "x".repeat(2000)]);
  assert.deepEqual(build("production", { maxBytes: 1999 }), ["removed", null]);
  mkdirSync(join(cache, "webpack", "client-production"), { recursive: true });
  build("production");
  assert.deepEqual(readdirSync(cache).sort(), ["turbopack", "turbopack.json"]);
});

test("the cache of a bundle that failed is not used, and the other kind's still is", () => {
  build("profiling");
  build("production");
  build("production", { fails: true });
  assert.deepEqual(build("production"), ["removed", null]);
  assert.deepEqual(build("production"), ["used", "production"]);
  build("production", { fails: true });
  assert.deepEqual(build("profiling"), ["used", "profiling"]);
  assert.deepEqual(build("production"), ["none yet", null]);
});

test("a cache that nothing says the origin of is not used", () => {
  build("production");
  rmSync(join(cache, "turbopack.json"));
  assert.deepEqual(build("production"), ["none yet", null]);
  writeFileSync(join(cache, "turbopack.json"), "{");
  assert.deepEqual(build("production"), ["none yet", null]);
});

test("a second build in the same folder leaves the cache to the one that runs", async () => {
  build("production");
  // Another process, as another build is: it holds the lock until its input ends.
  const first = spawn(process.execPath, ["--input-type=module", "-e", `
    import { createRequire } from "node:module";
    const require = createRequire(${JSON.stringify(join(WEB, "package.json"))});
    await require("next/dist/build/swc").loadBindings();
    const lock = require("next/dist/build/lockfile").Lockfile.tryAcquire(${JSON.stringify(join(web, ".next", "lock"))});
    console.log(lock ? "held" : "refused");
    process.stdin.resume();
  `], { stdio: ["pipe", "pipe", "inherit"] });
  try {
    assert.equal(String((await once(first.stdout, "data"))[0]).trim(), "held");
    assert.equal(await withBuildLock(web, () => assert.fail("the cache is in use")), false);
  } finally {
    const ended = once(first, "close");
    first.stdin.end();
    await ended;
  }
  let said;
  assert.equal(await withBuildLock(web, () => { said = build("production"); }), true);
  assert.deepEqual(said, ["used", "production"]);
});

test("every build of the Web takes this step first, and every tool it names is there", () => {
  const { scripts } = JSON.parse(readFileSync(join(WEB, "package.json"), "utf8"));
  assert.match(scripts.prebuild, /node scripts\/runtime\/bundler-cache\.mjs$/);
  assert.match(scripts.build, /^next build --turbopack$/);
  assert.deepEqual(TOOLS.filter((name) => !existsSync(join(WEB, name))), []);
  const postcss = readFileSync(join(WEB, "postcss.config.mjs"), "utf8");
  for (const [, plugin] of postcss.matchAll(/"\.\/(scripts\/[^"]+)"/g)) assert.ok(TOOLS.includes(plugin), plugin);
});
