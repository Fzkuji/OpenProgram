import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";
import { MINIMUM_BYTES } from "./compress-static.mjs";

const webRoot = fileURLToPath(new URL("../../", import.meta.url));
const outRoot = join(webRoot, "out");
const entry = join(outRoot, "chat.html");
const TRANSFER_BUDGET = 2 * 1024 * 1024;
const INITIAL_SCRIPT_BUDGET = 650 * 1024;
const CHUNK_BUDGET = 350 * 1024;
// Third-party libraries that load only on demand and cannot be split
// further. Each gets its own cap, so it may not grow unnoticed either,
// while every other chunk keeps CHUNK_BUDGET.
const ON_DEMAND_CHUNKS = [
  {
    // elkjs, mermaid's ELK layout engine: one prebuilt GWT bundle,
    // fetched only when a diagram asks for `layout: elk`.
    name: "elkjs",
    signature: /sporeCompaction/,
    budget: 460 * 1024,
  },
  {
    // @sparkjsdev/spark, the Gaussian-splat renderer: one prebuilt module
    // with its WebAssembly decoder inlined as base64 (about 2.4 MB of its
    // 2.7 MB), imported only when a model preview opens a splat file.
    name: "@sparkjsdev/spark",
    signature: /SparkRenderer/,
    budget: 960 * 1024,
  },
];

assert.ok(existsSync(entry), "apps/web/out/chat.html is missing; run the production build first");

function* files(dir) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) yield* files(path);
    else yield path;
  }
}

function localPath(raw) {
  const value = raw.replace(/&amp;/g, "&").split("?", 1)[0].split("#", 1)[0];
  if (!value || /^(?:data:|blob:|#)/i.test(value)) return null;
  assert.doesNotMatch(value, /^https?:\/\//i, `external runtime asset found in build output: ${raw}`);
  if (!value.startsWith("/")) return null;
  const path = resolve(outRoot, `.${value}`);
  assert.ok(path.startsWith(resolve(outRoot) + "/"), `asset escapes out/: ${raw}`);
  return path;
}

/** The size as sent over plain HTTP: a page as the Worker compresses it, any other file
 *  as the gzip file a build leaves beside it. */
function encodedBytes(path) {
  if (extname(path) === ".html") return gzipSync(readFileSync(path), { level: 1 }).length;
  if (existsSync(`${path}.gz`)) return statSync(`${path}.gz`).size;
  const { size } = statSync(path);
  assert.ok(![".js", ".css"].includes(extname(path)) || size < MINIMUM_BYTES,
    `${path} has no compressed file; run the production build`);
  return size;
}

const html = readFileSync(entry, "utf8");
assert.doesNotMatch(
  html,
  /<(?:script|link)[^>]+(?:src|href)=["']https?:\/\//i,
  "chat build output must not reference external runtime scripts or styles",
);

const initial = new Set([entry]);
for (const match of html.matchAll(/<(?:script|link|img)\b[^>]+(?:src|href)=["']([^"']+)["'][^>]*>/gi)) {
  const path = localPath(match[1]);
  if (path && existsSync(path) && statSync(path).isFile()) initial.add(path);
}

for (const path of [...initial]) {
  if (extname(path) !== ".css") continue;
  const css = readFileSync(path, "utf8");
  for (const match of css.matchAll(/url\(["']?([^"')]+)["']?\)/g)) {
    const raw = match[1];
    if (/^(?:data:|https?:)/i.test(raw)) continue;
    const asset = raw.startsWith("/")
      ? localPath(raw)
      : resolve(path, "..", raw.split("?", 1)[0]);
    if (asset && existsSync(asset) && statSync(asset).isFile()) initial.add(asset);
  }
}

const transferBytes = [...initial].reduce((total, path) => total + encodedBytes(path), 0);
const scriptBytes = [...initial].filter(path => extname(path) === ".js").reduce((total, path) => total + encodedBytes(path), 0);
assert.ok(scriptBytes <= INITIAL_SCRIPT_BUDGET, `initial JavaScript ${scriptBytes} exceeds ${INITIAL_SCRIPT_BUDGET}`);
const chunks = [...files(join(outRoot, "_next", "static", "chunks"))]
  .filter((path) => path.endsWith(".js"));
const sized = chunks.map((path) => ({ path, bytes: encodedBytes(path) }));
const onDemand = (path) => ON_DEMAND_CHUNKS.find(({ signature }) => signature.test(readFileSync(path, "utf8")));
for (const { path, bytes } of sized) {
  const library = bytes > CHUNK_BUDGET ? onDemand(path) : undefined;
  if (library) assert.ok(bytes <= library.budget, `${library.name} chunk ${bytes} exceeds ${library.budget}: ${path}`);
}
const largest = sized
  .filter(({ path, bytes }) => bytes <= CHUNK_BUDGET || !onDemand(path))
  .sort((a, b) => b.bytes - a.bytes)[0];

assert.ok(transferBytes <= TRANSFER_BUDGET, `initial encoded transfer ${transferBytes} exceeds ${TRANSFER_BUDGET}`);
assert.ok(largest, "no production JavaScript chunks found");
assert.ok(largest.bytes <= CHUNK_BUDGET, `largest encoded chunk ${largest.bytes} exceeds ${CHUNK_BUDGET}: ${largest.path}`);

console.log(JSON.stringify({
  entry: "chat.html",
  initial_resource_count: initial.size,
  initial_encoded_bytes: transferBytes,
  initial_script_encoded_bytes: scriptBytes,
  largest_chunk: largest.path.slice(outRoot.length + 1),
  largest_chunk_encoded_bytes: largest.bytes,
}));
