/** The export's compressed files: which are made, that they hold the file, and what a second build redoes. */
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, test } from "node:test";
import { brotliDecompressSync, gunzipSync } from "node:zlib";

const { compressStatic } = await import("../../scripts/runtime/compress-static.mjs");

const scratch = realpathSync(mkdtempSync(join(tmpdir(), "compress-")));
after(() => rmSync(scratch, { recursive: true, force: true }));

const cache = join(scratch, "cache");
const long = (text) => `${text}\n`.repeat(200);

function exported(name, main) {
  const out = join(scratch, name), chunks = join(out, "_next/static/chunks");
  mkdirSync(chunks, { recursive: true });
  writeFileSync(join(chunks, "main.js"), long(main));
  writeFileSync(join(chunks, "page.css"), long(".row { color: var(--text); }"));
  writeFileSync(join(chunks, "tiny.js"), "run()");
  writeFileSync(join(chunks, "face.woff2"), long("font"));
  writeFileSync(join(out, "chat.html"), long("<p>chat</p>"));
  writeFileSync(join(out, "icon.svg"), long("<svg/>"));
  return { out, chunks };
}

test("scripts and styles get a Brotli and a gzip file that hold them; pages do not", async () => {
  const { out, chunks } = exported("first", "run()");
  const report = await compressStatic(out, cache);
  assert.deepEqual([report.files, report.compressed], [2, 4]);
  for (const path of [join(chunks, "main.js"), join(chunks, "page.css")]) {
    const body = readFileSync(path);
    assert.deepEqual(brotliDecompressSync(readFileSync(`${path}.br`)), body);
    assert.deepEqual(gunzipSync(readFileSync(`${path}.gz`)), body);
  }
  for (const path of [join(chunks, "tiny.js"), join(chunks, "face.woff2"), join(out, "icon.svg"), join(out, "chat.html")]) {
    assert.ok(!existsSync(`${path}.br`) && !existsSync(`${path}.gz`), path);
  }
});

test("the next build compresses only the scripts that changed, and gives the same files", async () => {
  const { out, chunks } = exported("second", "walk()");
  const report = await compressStatic(out, cache);
  assert.equal(report.compressed, 2, "one script, two files");
  assert.deepEqual(readFileSync(join(chunks, "page.css.br")), readFileSync(join(scratch, "first/_next/static/chunks/page.css.br")));
  assert.deepEqual(brotliDecompressSync(readFileSync(join(chunks, "main.js.br"))), readFileSync(join(chunks, "main.js")));
  assert.equal(readdirSync(cache).length, 4, "what the export no longer holds is not kept");
});

test("files of one content are compressed side by side, also where a file in use cannot be replaced", async () => {
  const out = join(scratch, "same"), files = join(out, "_next/static"), kept = join(scratch, "same-cache");
  mkdirSync(files, { recursive: true });
  const names = Array.from({ length: 60 }, (_, at) => join(files, `part-${at}.js`));
  for (const name of names) writeFileSync(name, "var run = 1;".repeat(3000));
  await compressStatic(out, kept, { jobs: 32 });
  for (const name of names) {
    assert.deepEqual(brotliDecompressSync(readFileSync(`${name}.br`)), readFileSync(name));
    assert.deepEqual(gunzipSync(readFileSync(`${name}.gz`)), readFileSync(name));
  }
  assert.equal(readdirSync(kept).length, 2);
});
