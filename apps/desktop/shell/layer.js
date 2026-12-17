"use strict";
// The update format, read by the App shell: the signed pointer, a layer's
// tree objects and the objects themselves, fetched as byte ranges of packs.
//
// The same format the versions' updater reads
// (openprogram/operations/self_update/official/channel.py and objects.py):
//
//   pointer  channel.json or latest.json on the `updates` release:
//            {"signed": "<JSON text>", "signature": "<hex Ed25519>"}
//   object   one file's bytes, or one 256 KiB piece of a file of 1 MiB or
//            more, named by its sha256 and kept as a zstd frame in a pack
//   tree     one directory: {"entries": [{name, mode, size, sha256, at} |
//            {name, ..., chunks: [[sha256, size, at]]} | {name, symlink} |
//            {name, tree, at}]}, `at` = [pack, offset, length], "" = the
//            tree's own pack; the root tree adds schema, layer and meta
//
// Only what this computer lacks is fetched: objects already in
// <runtime>/objects, and files or pieces the running App already has. This
// file is the shell's own copy of that reader, so an update still arrives
// when a version's updater is broken.

const crypto = require("node:crypto");
// Bypass Electron's ASAR fs patch so app.asar objects are hashed/stored as raw bytes.
const fs = process.versions.electron ? require("original-fs") : require("node:fs");
const path = require("node:path");
const zlib = require("node:zlib");

const UPDATES_URL = "https://github.com/Fzkuji/OpenProgram/releases/download/updates";
// The same keys as RELEASE_PUBLIC_KEYS in official/signing.py.
const RELEASE_PUBLIC_KEYS = ["e40d13b9572ab80002742e74a4243faa3312a8acec0d08a63ce71999e8531381"];
const ED25519_PREFIX = Buffer.from("302a300506032b6570032100", "hex");
const HOSTS = new Set(["github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"]);

const POINTER_SCHEMA = 2;
const LAYER_SCHEMA = 3;
const MAX_POINTER_BYTES = 1024 * 1024;
const MAX_TREE_BYTES = 16 * 1024 ** 2;
const MAX_DEPTH = 64;
const MAX_ENTRIES = 2_000_000;
const CHUNK_SIZE = 256 * 1024;
const CHUNKED_FROM = 1024 ** 2;
const MERGE_GAP = 64 * 1024;
const MAX_REQUESTS_PER_PACK = 32;
const MAX_SPAN_BYTES = 8 * 1024 * 1024;
const MAX_CHUNKS_PER_SPAN = 200;
const PARALLEL = 6;
const ATTEMPTS = 5;
const REQUEST_TIMEOUT_MS = 30_000;
const IDLE_TIMEOUT_MS = 60_000;
const MAX_REDIRECTS = 5;
const MAX_PACK_URL_CACHE = 64;
const MAX_LINK_HOPS = 40;

const PACK_RE = /^pack-[0-9a-f]{12}\.pack$/;
const SHA256_RE = /^[0-9a-f]{64}$/;
const VERSION_RE = /^\d+\.\d+\.\d+(?:\.\d+)?$/;
const LAYER_RE = /^(?:code|runtime-(?:macos|linux|windows)-(?:arm64|x86_64)|shell-(?:macos|windows|linux)-(?:arm64|x86_64))$/;

class LayerError extends Error {}

function fail(message) {
  throw new LayerError(message);
}

function sha256(data) {
  return crypto.createHash("sha256").update(data).digest("hex");
}

/** This computer's name in layer names: macos-arm64, windows-x86_64, linux-x86_64. */
function layerPlatform(platform, arch) {
  const system = { darwin: "macos", win32: "windows", linux: "linux" }[platform];
  const machine = { x64: "x86_64", arm64: "arm64" }[arch];
  return system && machine ? `${system}-${machine}` : null;
}

/** latest.json for the Preview channel (or OPENPROGRAM_UPDATE_POINTER=latest), else channel.json. */
function pointerName(updateChannel, environment = process.env) {
  const asked = String(environment.OPENPROGRAM_UPDATE_POINTER || "").trim().toLowerCase();
  return updateChannel === "preview" || asked === "latest" || asked === "latest.json" ? "latest.json" : "channel.json";
}

function signedBy(data, signature, keys) {
  const text = String(signature || "").trim();
  if (!/^[0-9a-f]{128}$/.test(text)) return false;
  return keys.some((key) => {
    try {
      const publicKey = crypto.createPublicKey({
        key: Buffer.concat([ED25519_PREFIX, Buffer.from(key, "hex")]), format: "der", type: "spki",
      });
      return crypto.verify(null, data, publicKey, Buffer.from(text, "hex"));
    } catch {
      return false;
    }
  });
}

function location(value, home) {
  if (!Array.isArray(value) || value.length !== 3) fail("a layer tree has a malformed location");
  let [pack, offset, length] = value;
  if (pack === "") pack = home;
  if (typeof pack !== "string" || !PACK_RE.test(pack) || !Number.isSafeInteger(offset) || !Number.isSafeInteger(length)
    || offset < 0 || length <= 0) fail("a layer tree has a malformed location");
  return { pack, offset, length };
}

/** Check and read a pointer file. `name` is channel.json or latest.json. */
function openPointer(blob, name, keys = RELEASE_PUBLIC_KEYS) {
  if (blob.length > MAX_POINTER_BYTES) fail("the update pointer is too large");
  let envelope;
  try {
    envelope = JSON.parse(blob.toString("utf8"));
  } catch {
    fail("the update pointer is unreadable");
  }
  if (typeof envelope?.signed !== "string" || typeof envelope.signature !== "string") {
    fail("this App does not read this update pointer");
  }
  const data = Buffer.from(envelope.signed, "utf8");
  if (!signedBy(data, envelope.signature, keys)) fail("the update pointer's signature does not verify");
  let value;
  try {
    value = JSON.parse(envelope.signed);
  } catch {
    fail("the update pointer is unreadable");
  }
  const word = name === "latest.json" ? "latest" : "channel";
  if (value?.schema !== POINTER_SCHEMA || value.pointer !== word) fail("this App does not read this update pointer");
  if (word === "channel" && value.announce !== true) fail("channel.json names a publish that was not announced");
  if (!Number.isSafeInteger(value.sequence) || value.sequence <= 0) fail("the update pointer has no sequence");
  if (typeof value.version !== "string" || !VERSION_RE.test(value.version)) fail("the update pointer names no version");
  const packs = value.packs;
  if (!packs || typeof packs !== "object" || !Object.entries(packs).every(([pack, info]) => PACK_RE.test(pack)
    && Number.isSafeInteger(info?.bytes) && SHA256_RE.test(String(info?.sha256 || "")))) {
    fail("the update pointer lists malformed packs");
  }
  const layers = {};
  for (const [layer, ref] of Object.entries(value.layers || {})) {
    if (!LAYER_RE.test(layer) || !ref || typeof ref !== "object") fail(`the update pointer names an invalid layer ${layer}`);
    const { manifest, pack, offset, length } = ref;
    if (!SHA256_RE.test(String(manifest || "")) || !packs[pack] || !Number.isSafeInteger(offset)
      || !Number.isSafeInteger(length) || offset < 0 || length <= 0 || offset + length > packs[pack].bytes) {
      fail(`the update pointer gives layer ${layer} a malformed location`);
    }
    if (layer.startsWith("shell-") && !VERSION_RE.test(String(ref.version || ""))) {
      fail(`the update pointer gives shell layer ${layer} no App version`);
    }
    layers[layer] = { manifest, where: { pack, offset, length }, version: ref.version || null };
  }
  if (!/^[0-9a-f]{40}$/.test(String(value.commit || ""))) fail("the update pointer names no commit");
  return { sequence: value.sequence, version: value.version, commit: value.commit, layers, packs, blob };
}

/** `(offset, length)` of each piece of a file of `size` bytes; none below 1 MiB. */
function chunkSpans(size) {
  if (size < CHUNKED_FROM) return [];
  const spans = [];
  for (let offset = 0; offset < size; offset += CHUNK_SIZE) spans.push([offset, Math.min(CHUNK_SIZE, size - offset)]);
  return spans;
}

function safePath(value) {
  if (typeof value !== "string" || !value || value.includes("\\") || value.includes("\0")) {
    fail(`a layer names an unsafe path: ${value}`);
  }
  const parts = value.split("/");
  if (value.startsWith("/") || parts.some((part) => part === "" || part === "." || part === "..")
    || /^[A-Za-z]:/.test(value)) fail(`a layer names an unsafe path: ${value}`);
  return value;
}

function safeLink(file, target) {
  if (typeof target !== "string" || !target || target.startsWith("/") || target.includes("\\") || target.includes("\0")) {
    fail(`${file} links outside its layer`);
  }
  let depth = file.split("/").length - 1;
  for (const part of target.split("/")) {
    depth += part === ".." ? -1 : part === "" || part === "." ? 0 : 1;
    if (depth < 0) fail(`${file} links outside its layer`);
  }
  return target;
}

/** Where the link at `file` ends, following links in the tree; it must stay inside. */
function resolveLink(file, links) {
  const stack = file.split("/").slice(0, -1);
  const queue = links.get(file).split("/");
  let hops = 0;
  while (queue.length) {
    const part = queue.shift();
    if (part === "" || part === ".") continue;
    if (part === "..") {
      if (!stack.length) fail(`${file} links outside its layer`);
      stack.pop();
      continue;
    }
    stack.push(part);
    const target = links.get(stack.join("/"));
    if (target !== undefined) {
      hops += 1;
      if (hops > MAX_LINK_HOPS) fail(`${file} links in a loop`);
      stack.pop();
      queue.unshift(...target.split("/"));
    }
  }
  return stack.join("/");
}

function checkLinks(entries) {
  const links = new Map(entries.filter((entry) => entry.symlink !== null).map((entry) => [entry.path, entry.symlink]));
  for (const entry of entries) {
    const parts = entry.path.split("/");
    for (let index = 1; index < parts.length; index += 1) {
      if (links.has(parts.slice(0, index).join("/"))) fail(`${entry.path} is under a link`);
    }
  }
  for (const file of links.keys()) resolveLink(file, links);
}

function parseTree(data) {
  let value;
  try {
    value = JSON.parse(data.toString("utf8"));
  } catch {
    fail("a layer tree is unreadable");
  }
  if (!value || typeof value !== "object" || !Array.isArray(value.entries)) fail("a layer tree has no entries");
  return value;
}

function chunksOf(file, size, value, home, objects) {
  const spans = chunkSpans(size);
  if ((value === undefined || value === null) && !spans.length) return [];
  if (!Array.isArray(value) || value.length !== spans.length) fail(`${file} lists the wrong pieces for its size`);
  return value.map((item, index) => {
    if (!Array.isArray(item) || item.length !== 3) fail(`${file} lists a malformed piece`);
    const [digest, piece, at] = item;
    if (!SHA256_RE.test(String(digest)) || piece !== spans[index][1]) fail(`${file} lists a malformed piece`);
    if (!objects.has(digest)) objects.set(digest, location(at, home));
    return [digest, piece];
  });
}

/**
 * Read layer `name` from its root tree. `fetch(Map sha256 -> location)`
 * resolves to Map sha256 -> checked bytes. Each level's trees are fetched together.
 */
async function readLayer(name, manifest, where, fetch) {
  const root = parseTree((await fetch(new Map([[manifest, where]]))).get(manifest));
  if (root.schema !== LAYER_SCHEMA) fail(`layer ${name} is in layer format ${root.schema}; this App reads format ${LAYER_SCHEMA}`);
  if (root.layer !== name || !LAYER_RE.test(name)) fail(`the manifest is for layer ${root.layer}, not ${name}`);
  if (!root.meta || typeof root.meta !== "object") fail("a layer manifest has no meta");
  const entries = [];
  const objects = new Map();
  let level = [{ prefix: "", where, tree: root }];
  for (let depth = 1; level.length; depth += 1) {
    if (depth > MAX_DEPTH || entries.length > MAX_ENTRIES) fail("a layer tree is too deep or too large");
    const below = [];
    for (const { prefix, where: home, tree } of level) {
      const names = new Set();
      for (const item of tree.entries) {
        if (!item || typeof item !== "object" || typeof item.name !== "string") fail("a layer tree has a malformed entry");
        if (item.name.includes("/") || names.has(item.name)) fail(`a layer tree names ${prefix}${item.name} badly or twice`);
        names.add(item.name);
        const file = safePath(prefix + item.name);
        if ("tree" in item) {
          if (!SHA256_RE.test(String(item.tree))) fail(`${file} names an invalid tree`);
          below.push({ prefix: `${file}/`, digest: item.tree, where: location(item.at, home.pack) });
          continue;
        }
        if ("symlink" in item) {
          entries.push({ path: file, symlink: safeLink(file, item.symlink), mode: 0, size: 0, sha256: "", chunks: [] });
          continue;
        }
        const { mode, size, sha256: digest } = item;
        if ((mode !== 0o644 && mode !== 0o755) || !Number.isSafeInteger(size) || size < 0) fail(`${file} has an invalid mode or size`);
        if (!SHA256_RE.test(String(digest))) fail(`${file} has an invalid hash`);
        const chunks = chunksOf(file, size, item.chunks, home.pack, objects);
        if (!chunks.length && !objects.has(digest)) objects.set(digest, location(item.at, home.pack));
        entries.push({ path: file, symlink: null, mode, size, sha256: digest, chunks });
      }
    }
    if (!below.length) break;
    const fetched = await fetch(new Map(below.map((item) => [item.digest, item.where])));
    level = below.map((item) => ({ prefix: item.prefix, where: item.where, tree: parseTree(fetched.get(item.digest)) }));
  }
  entries.sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0));
  checkLinks(entries);
  return { name, meta: root.meta, entries, objects };
}

/** The objects a file is published as: its pieces, or the whole file. */
function parts(entry) {
  return entry.chunks.length ? entry.chunks : [[entry.sha256, entry.size]];
}

/** One object from its zstd frame, checked against its name; at most `size` bytes (a tree: 16 MiB). */
function unpackObject(frame, digest, size = null) {
  const limit = size === null ? MAX_TREE_BYTES : size;
  let data;
  try {
    data = zlib.zstdDecompressSync(frame, { maxOutputLength: Math.max(1, limit + 1) });
  } catch (error) {
    fail(`object ${digest.slice(0, 12)} could not be decompressed: ${error.message}`);
  }
  if (data.length > limit || (size !== null && data.length !== size) || sha256(data) !== digest) {
    fail(`object ${digest.slice(0, 12)} does not match its name`);
  }
  return data;
}

/** Requests covering `[sha256, offset, length]` of one pack: near ones share a request, at most 32. */
function mergeRanges(wanted, { gap = MERGE_GAP, limit = MAX_REQUESTS_PER_PACK, maxSpanBytes = null } = {}) {
  const items = [...wanted].sort((a, b) => a[1] - b[1]);
  const spans = [];
  for (const item of items) {
    const last = spans.at(-1);
    const mergedEnd = last ? Math.max(last.end, item[1] + item[2]) : item[1] + item[2];
    if (last && item[1] - last.end <= gap && (maxSpanBytes === null || mergedEnd - last.start <= maxSpanBytes)) {
      last.end = mergedEnd;
      last.members.push(item);
    } else {
      spans.push({ start: item[1], end: item[1] + item[2], members: [item] });
    }
  }
  while (spans.length > Math.max(1, limit)) {
    let best = -1;
    for (let position = 0; position < spans.length - 1; position += 1) {
      const mergedSpan = Math.max(spans[position].end, spans[position + 1].end) - spans[position].start;
      if (maxSpanBytes !== null && mergedSpan > maxSpanBytes) continue;
      if (best === -1 || spans[position + 1].start - spans[position].end < spans[best + 1].start - spans[best].end) {
        best = position;
      }
    }
    if (best === -1) break;
    const right = spans.splice(best + 1, 1)[0];
    spans[best].end = Math.max(spans[best].end, right.end);
    spans[best].members.push(...right.members);
  }
  return spans;
}

/** `<runtime>/objects`: checked objects by sha256, shared with the versions' updater. */
class ObjectStore {
  constructor(root) {
    this.root = root;
  }

  path(digest) {
    if (!SHA256_RE.test(digest)) fail(`not an object name: ${digest}`);
    return path.join(this.root, digest.slice(0, 2), digest.slice(2));
  }

  has(digest) {
    try {
      return fs.statSync(this.path(digest)).isFile();
    } catch {
      return false;
    }
  }

  read(digest) {
    return fs.readFileSync(this.path(digest));
  }

  /** Remove an object whose file lost its bytes (a power cut can do that), so it is fetched again. */
  dropDamaged(digest) {
    if (!this.has(digest) || sha256(this.read(digest)) === digest) return false;
    const target = this.path(digest);
    try { fs.chmodSync(target, 0o644); } catch {}
    fs.rmSync(target, { force: true });
    return true;
  }

  put(digest, data) {
    if (sha256(data) !== digest) fail(`object ${digest.slice(0, 12)} does not match its name`);
    const target = this.path(digest);
    if (this.has(digest)) return target;
    fs.mkdirSync(path.dirname(target), { recursive: true });
    const temporary = path.join(
      path.dirname(target),
      `.${path.basename(target)}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`,
    );
    try {
      fs.writeFileSync(temporary, data, { mode: 0o444 });
      for (let attempt = 0; attempt < 8; attempt += 1) {
        try {
          fs.renameSync(temporary, target);
          break;
        } catch (error) {
          // Another worker may have placed the same immutable object concurrently
          // (read-only 0o444 target causes EPERM on Windows rename).
          if (this.has(digest)) break;
          if (!["EPERM", "EBUSY", "EACCES"].includes(error?.code) || attempt === 7) throw error;
          Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 25 * (attempt + 1));
        }
      }
    } finally {
      try { fs.chmodSync(temporary, 0o644); } catch {}
      try { fs.rmSync(temporary, { force: true }); } catch {}
    }
    return target;
  }

  /** Join the pieces of `entry` into its whole file, checked; false while a piece is missing. */
  async join(entry) {
    if (this.has(entry.sha256)) return true;
    if (!entry.chunks.every(([digest]) => this.has(digest))) return false;
    const target = this.path(entry.sha256);
    await fs.promises.mkdir(path.dirname(target), { recursive: true });
    const temporary = path.join(
      path.dirname(target),
      `.${path.basename(target)}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`,
    );
    const whole = crypto.createHash("sha256");
    let handle = null;
    let size = 0;
    try {
      handle = await fs.promises.open(temporary, "w", 0o644);
      try {
        for (const [digest] of entry.chunks) {
          const block = await fs.promises.readFile(this.path(digest));
          whole.update(block);
          await handle.write(block);
          size += block.length;
        }
      } finally {
        await handle.close();
        handle = null;
      }
      if (whole.digest("hex") !== entry.sha256 || size !== entry.size) {
        fail(`the pieces of ${entry.path} do not make the file`);
      }
      await fs.promises.chmod(temporary, 0o444);
      for (let attempt = 0; attempt < 8; attempt += 1) {
        try {
          await fs.promises.rename(temporary, target);
          break;
        } catch (error) {
          if (this.has(entry.sha256)) break;
          if (!["EPERM", "EBUSY", "EACCES"].includes(error?.code) || attempt === 7) throw error;
          await new Promise((resolve) => { setTimeout(resolve, 25 * (attempt + 1)); });
        }
      }
      return true;
    } finally {
      if (handle) await handle.close().catch(() => {});
      await fs.promises.chmod(temporary, 0o644).catch(() => {});
      await fs.promises.rm(temporary, { force: true }).catch(() => {});
    }
  }
}

function hostAllowed(url, allowLocal) {
  try {
    const parsed = new URL(url);
    if (allowLocal && parsed.protocol === "http:" && ["127.0.0.1", "localhost", "[::1]"].includes(parsed.hostname)) return true;
    return parsed.protocol === "https:" && (HOSTS.has(parsed.hostname) || parsed.hostname.endsWith(".githubusercontent.com"));
  } catch {
    return false;
  }
}

function transient(error) {
  if (error && typeof error === "object") error.transient = true;
  return error;
}

async function readBodyPartial(response, maxBytes, onChunk = null, abortUpstream = null) {
  if (!response.body) return { buffer: Buffer.alloc(0), interrupted: null };
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    for (;;) {
      let timer;
      const { done, value } = await Promise.race([
        reader.read(),
        new Promise((_resolve, reject) => {
          timer = setTimeout(() => reject(transient(new Error("the download stalled"))), IDLE_TIMEOUT_MS);
        }),
      ]).finally(() => clearTimeout(timer));
      if (done) break;
      total += value.length;
      if (total > maxBytes) {
        abortUpstream?.();
        await reader.cancel().catch(() => {});
        fail("the server sent more than was asked for");
      }
      const chunk = Buffer.from(value);
      chunks.push(chunk);
      if (chunk.length > 0 && onChunk) onChunk(chunk.length);
    }
    return { buffer: Buffer.concat(chunks), interrupted: null };
  } catch (error) {
    abortUpstream?.();
    await reader.cancel().catch(() => {});
    if (error instanceof LayerError) throw error;
    return { buffer: Buffer.concat(chunks), interrupted: transient(error) };
  } finally {
    try { reader.releaseLock(); } catch {}
  }
}

async function readBody(response, maxBytes, abortUpstream = null) {
  const { buffer, interrupted } = await readBodyPartial(response, maxBytes, null, abortUpstream);
  if (interrupted) throw interrupted;
  return buffer;
}

function rememberPackUrl(cache, pack, url) {
  if (cache.has(pack)) cache.delete(pack);
  else if (cache.size >= MAX_PACK_URL_CACHE) cache.delete(cache.keys().next().value);
  cache.set(pack, url);
}

/**
 * The update files over HTTPS: small files whole, packs as byte ranges.
 * `fetchImpl` is the App's fetch (Chromium's network stack, so the system
 * proxy applies). `baseUrl` other than GitHub's is for the checks.
 */
function createTransport(fetchImpl, { baseUrl = UPDATES_URL, onBytes = () => {} } = {}) {
  const allowLocal = baseUrl !== UPDATES_URL;
  const resolvedPackUrls = new Map();

  async function requestResponse(url, headers) {
    let current = url;
    for (let redirects = 0; redirects <= MAX_REDIRECTS; redirects += 1) {
      if (!hostAllowed(current, allowLocal)) fail(`update address is not GitHub's: ${current}`);
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
      let response;
      try {
        response = await fetchImpl(current, {
          redirect: "manual", signal: controller.signal, cache: "no-store",
          headers: { "User-Agent": "OpenProgram-App-Updater", ...headers },
        });
      } catch (error) {
        controller.abort();
        throw transient(error);
      } finally {
        clearTimeout(timer);
      }
      if ([301, 302, 303, 307, 308].includes(response.status)) {
        await response.body?.cancel?.().catch(() => {});
        controller.abort();
        if (redirects === MAX_REDIRECTS) fail("update redirect limit exceeded");
        const location = response.headers.get("location");
        if (!location) fail("update redirect is missing a location");
        current = new URL(location, current).toString();
        continue;
      }
      if (response.url && !hostAllowed(response.url, allowLocal)) {
        await response.body?.cancel?.().catch(() => {});
        controller.abort();
        fail(`the download went to ${new URL(response.url).hostname}`);
      }
      return { response, finalUrl: response.url || current, abort: () => controller.abort() };
    }
    fail("update redirect limit exceeded");
  }

  async function requestPackRange(pack, headers) {
    const cached = resolvedPackUrls.get(pack);
    if (cached) {
      try {
        const attempt = await requestResponse(cached, headers);
        if (![403, 404, 410].includes(attempt.response.status)) return attempt;
        await attempt.response.body?.cancel?.().catch(() => {});
        attempt.abort();
      } catch (error) {
        if (!error?.transient && !(error instanceof LayerError)) {
          resolvedPackUrls.delete(pack);
          throw error;
        }
        // Cached CDN link failed (e.g. expired host or bad redirect): fall back to GitHub.
      }
      resolvedPackUrls.delete(pack);
    }
    const fresh = await requestResponse(`${baseUrl}/${pack}`, headers);
    if (fresh.response.ok || fresh.response.status === 206) {
      rememberPackUrl(resolvedPackUrls, pack, fresh.finalUrl);
    }
    return fresh;
  }

  async function get(url, headers, maxBytes) {
    const { response, abort } = await requestResponse(url, headers);
    if (!response.ok) {
      await response.body?.cancel?.().catch(() => {});
      abort();
      return { response, body: null };
    }
    return { response, body: await readBody(response, maxBytes, abort) };
  }

  async function retried(work) {
    for (let attempt = 1; ; attempt += 1) {
      try {
        return await work();
      } catch (error) {
        if (!error?.transient || attempt >= ATTEMPTS) throw error;
        await new Promise((resolve) => { setTimeout(resolve, Math.min(1000 * attempt, 2000)); });
      }
    }
  }

  return {
    /** A pointer file, or null when it is not there now. */
    small: (name) => retried(async () => {
      const { response, body } = await get(`${baseUrl}/${name}`, { Accept: "application/json" }, MAX_POINTER_BYTES);
      if (response.status === 404) return null;
      if (!response.ok) {
        const error = new Error(`${name} could not be read: HTTP ${response.status}`);
        error.httpStatus = response.status;
        throw response.status === 429 || response.status >= 500 ? transient(error) : error;
      }
      return body;
    }),
    /** Bytes `start` to `end` (exclusive) of a pack with byte-level Range continuation. */
    range: async (pack, start, end) => {
      const size = end - start;
      const parts = [];
      let received = 0;
      let failures = 0;
      let chunks = 0;
      let lastError = null;
      while (received < size && failures < ATTEMPTS && chunks < MAX_CHUNKS_PER_SPAN) {
        chunks += 1;
        const remaining = size - received;
        try {
          const { response, abort } = await requestPackRange(pack, {
            Range: `bytes=${start + received}-${end - 1}`,
          });
          const fullEntityFromStart = response.status === 200 && received === 0 && start === 0;
          if ((response.status !== 206 && !fullEntityFromStart) || !response.body) {
            await response.body?.cancel?.().catch(() => {});
            abort();
            const error = new Error(`${pack} could not be downloaded: HTTP ${response.status}`);
            error.httpStatus = response.status;
            if (response.status === 429 || response.status >= 500 || response.status === 206) {
              throw transient(error);
            }
            throw error;
          }
          const { buffer, interrupted } = await readBodyPartial(response, remaining, onBytes, abort);
          if (buffer.length > 0 && buffer.length <= remaining) {
            parts.push(buffer);
            received += buffer.length;
            failures = 0;
            if (received === size) return Buffer.concat(parts);
            lastError = interrupted || new Error(`${pack} transfer ended early`);
            await new Promise((resolve) => { setTimeout(resolve, 250); });
            continue;
          }
          throw interrupted || transient(new Error(`${pack} could not be downloaded: empty range response`));
        } catch (error) {
          if (!error?.transient) throw error;
          lastError = error;
          failures += 1;
          if (failures < ATTEMPTS) {
            await new Promise((resolve) => { setTimeout(resolve, Math.min(1000 * failures, 2000)); });
          }
        }
      }
      throw lastError || new Error(`${pack} could not be downloaded`);
    },
  };
}

/** Read and check the pointer; null when none is published now. */
async function readPointer(transport, name, keys = RELEASE_PUBLIC_KEYS) {
  const blob = await transport.small(name);
  return blob ? openPointer(blob, name, keys) : null;
}

/**
 * Fetch `Map sha256 -> location` into `store`, ranges merged per pack.
 * `sizes` holds each file object's size; an object not in it is a tree.
 * Returns how many bytes it asked for.
 */
async function fetchObjects(transport, store, wanted, sizes = new Map()) {
  const byPack = new Map();
  for (const [digest, where] of wanted) {
    if (store.has(digest)) continue;
    if (!byPack.has(where.pack)) byPack.set(where.pack, []);
    byPack.get(where.pack).push([digest, where.offset, where.length]);
  }
  const work = [];
  for (const [pack, items] of byPack) {
    for (const span of mergeRanges(items, { maxSpanBytes: MAX_SPAN_BYTES })) work.push({ pack, span });
  }
  let next = 0;
  const worker = async () => {
    while (next < work.length) {
      const { pack, span } = work[next];
      next += 1;
      const body = await transport.range(pack, span.start, span.end);
      for (const [digest, offset, length] of span.members) {
        const frame = body.subarray(offset - span.start, offset - span.start + length);
        store.put(digest, unpackObject(frame, digest, sizes.has(digest) ? sizes.get(digest) : null));
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(PARALLEL, work.length) }, worker));
}

/** The bytes the spans for `wanted` would ask for, for the progress. */
function bytesToFetch(store, wanted) {
  const byPack = new Map();
  for (const [digest, where] of wanted) {
    if (store.has(digest)) continue;
    if (!byPack.has(where.pack)) byPack.set(where.pack, []);
    byPack.get(where.pack).push([digest, where.offset, where.length]);
  }
  let total = 0;
  for (const items of byPack.values()) {
    for (const span of mergeRanges(items, { maxSpanBytes: MAX_SPAN_BYTES })) total += span.end - span.start;
  }
  return total;
}

/** A layer's trees, fetched into the store (unchanged directories are already there). */
function loadLayer(transport, store, name, ref) {
  return readLayer(name, ref.manifest, ref.where, async (wanted) => {
    await fetchObjects(transport, store, wanted);
    const damaged = [...wanted].filter(([digest]) => store.dropDamaged(digest));
    if (damaged.length) await fetchObjects(transport, store, new Map(damaged));
    return new Map([...wanted.keys()].map((digest) => [digest, store.read(digest)]));
  });
}

module.exports = {
  CHUNKED_FROM,
  CHUNK_SIZE,
  LayerError,
  ObjectStore,
  RELEASE_PUBLIC_KEYS,
  UPDATES_URL,
  bytesToFetch,
  chunkSpans,
  createTransport,
  fetchObjects,
  layerPlatform,
  loadLayer,
  mergeRanges,
  openPointer,
  parts,
  pointerName,
  readLayer,
  readPointer,
  sha256,
  unpackObject,
};
