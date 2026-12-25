"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { Readable } = require("node:stream");
const { text } = require("../app-language");

const REPOSITORY = "Fzkuji/OpenProgram";
const LATEST_URL = `https://api.github.com/repos/${REPOSITORY}/releases/latest`;
const ALLOWED_HOSTS = new Set([
  "api.github.com",
  "github.com",
  "objects.githubusercontent.com",
  "raw.githubusercontent.com",
  "release-assets.githubusercontent.com",
]);
// Only read when GitHub cannot answer. It can name a new repository and the
// hosts its files come from, and counts only with a signature from one of the
// keys below, the same keys as RELEASE_PUBLIC_KEYS in official/signing.py.
// The address is UPDATE_SOURCE_URL in openprogram/operations/project_site.py.
const UPDATE_SOURCE_URL = "https://openprogram.io/update-source.json";
const UPDATE_SOURCE_HOSTS = new Set(["openprogram.io"]);
const RELEASE_PUBLIC_KEYS = ["e40d13b9572ab80002742e74a4243faa3312a8acec0d08a63ce71999e8531381"];
const ED25519_PUBLIC_KEY_PREFIX = Buffer.from("302a300506032b6570032100", "hex");
const GITHUB_WEB_ROOT = "https://github.com";
const REPOSITORY_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
const HOST_RE = /^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$/;
const SIGNATURE_RE = /^[0-9a-f]{128}$/;
// Three or four numeric parts (1.2.1, 1.2.1.1); a missing fourth counts as 0.
const VERSION_RE = /^(?:v)?(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$/;
const MAX_REDIRECTS = 5;
const REQUEST_TIMEOUT_MS = 30_000;
const CHANNEL_REQUEST_TIMEOUT_MS = 12_000;
const DOWNLOAD_IDLE_TIMEOUT_MS = 60_000;
const DOWNLOAD_ATTEMPTS = 5;
const DOWNLOAD_RETRY_DELAY_MS = 1_000;
const DOWNLOAD_RETRY_LIMIT_MS = 30_000;
const CHANNEL_READ_ATTEMPTS = 3;
const CHANNEL_RETRY_DELAY_MS = 500;
const VERSION_PREPARE_RESUME_ATTEMPTS = 6;
const VERSION_PREPARE_RETRY_DELAY_MS = 2_000;
const VERSION_PREPARE_RETRY_LIMIT_MS = 30_000;
const RESPONSE_ABORT = Symbol("openprogramUpdateAbort");
const NOT_PUBLISHED = "not-published";
// The update channel: channel.json on the rolling `updates` release, read by
// its plain download address (no API call). The file carries its signature,
// `{"signed": text, "signature": hex}`, and is trusted only with a signature
// from RELEASE_PUBLIC_KEYS over the UTF-8 bytes of that text. It names announced releases
// only. latest.json names every publish, daily syncs included: an App on the
// Preview channel reads that instead. A version-store App checks only its
// pointer; the Python updater fetches and builds what it names.
const CHANNEL_TAG = "updates";
const CHANNEL_FILE = "channel.json";
const PREVIEW_FILE = "latest.json";
// The signed text names its pointer, so latest.json cannot pass as channel.json.
const CHANNEL_POINTER = "channel";
const PREVIEW_POINTER = "latest";
// Stable takes announced releases; Preview takes every publish.
const UPDATE_CHANNELS = ["stable", "preview"];
const AUTO_INSTALL = ["small", "all", "off"];
// How long nobody has touched the computer before an install nobody asked for
// starts, by what it starts again: pages change over by themselves, a worker
// is back in seconds, and the App closes its window.
const QUIET_SECONDS = { none: 0, worker: 60, app: 600 };
const CHANNEL_SCHEMA = 2;
const MAX_POINTER_BYTES = 1024 * 1024;
const COMMIT_RE = /^[0-9a-f]{40}$/;
const PLAIN_VERSION_RE = /^\d+\.\d+\.\d+(?:\.\d+)?$/;
const BUILD_RE = /^[0-9a-f]{12}$/;
const WAITING_FOR_SHELL = "waiting_for_shell";
const WAITING_FOR_RUNTIME = "waiting_for_runtime";

/** A release exists, and has no file for this kind of computer yet. */
class DesktopAssetNotPublished extends Error {}

function transient(error) {
  if (error && typeof error === "object") error.transient = true;
  return error;
}

function electronNet() {
  try {
    const electron = require("electron");
    return typeof electron === "object" ? electron.net : null;
  } catch (_error) {
    return null;
  }
}

/**
 * One request through Chromium's network stack, which uses the system proxy.
 * The stack's own fetch fails with "Redirect was cancelled" under a manual
 * redirect policy, and every hop has to be seen here to check its host, so
 * the redirect event is turned into the 30x response fetch would have given.
 */
function chromiumRequest(net, requestUrl, { method = "GET", headers = {}, signal } = {}) {
  return new Promise((resolve, reject) => {
    const request = net.request({
      url: requestUrl, method, redirect: "manual", credentials: "omit", cache: "no-store",
    });
    for (const [name, value] of Object.entries(headers)) request.setHeader(name, value);
    const abort = () => {
      request.abort();
      reject(new DOMException("The operation was aborted.", "AbortError"));
    };
    if (signal?.aborted) {
      abort();
      return;
    }
    signal?.addEventListener("abort", abort, { once: true });
    request.on("redirect", (status, _method, location) => {
      resolve(new Response(null, { status, headers: { location } }));
      request.abort();
    });
    request.on("response", (response) => {
      try {
        response.on("aborted", () => {
          response.destroy(new Error("response aborted"));
        });
        const received = new Headers();
        for (const [name, value] of Object.entries(response.headers)) {
          for (const item of Array.isArray(value) ? value : [value]) {
            if (typeof item === "string") received.append(name, item);
          }
        }
        const empty = [204, 205, 304].includes(response.statusCode) || method === "HEAD";
        resolve(new Response(empty ? null : Readable.toWeb(response), {
          status: response.statusCode, statusText: response.statusMessage, headers: received,
        }));
      } catch (error) {
        request.abort();
        reject(error);
      }
    });
    request.on("error", reject);
    request.end();
  });
}

function desktopUpdateFetch(requestUrl, options, net = electronNet()) {
  if (net?.request) return chromiumRequest(net, requestUrl, options);
  return fetch(requestUrl, options);
}

function versionParts(value) {
  const match = VERSION_RE.exec(String(value || ""));
  if (!match) throw new Error(`invalid version: ${value}`);
  return match.slice(1).map((part) => Number(part || 0));
}

/** The version a matched tag names, without the "v". */
function matchedVersion(match) {
  return match.slice(1).filter((part) => part !== undefined).join(".");
}

function compareVersions(left, right) {
  const a = versionParts(left);
  const b = versionParts(right);
  for (let index = 0; index < 4; index += 1) {
    if (a[index] > b[index]) return 1;
    if (a[index] < b[index]) return -1;
  }
  return 0;
}

function validateUpdateUrl(value, allowedHosts = ALLOWED_HOSTS) {
  const parsed = new URL(value);
  if (parsed.protocol !== "https:") throw new Error("update URLs must use HTTPS");
  if (parsed.username || parsed.password) throw new Error("update URLs must not contain credentials");
  if (!allowedHosts.has(parsed.hostname)) {
    throw new Error(`update URL host is not allowed: ${parsed.hostname}`);
  }
  return parsed;
}

function assetMap(release) {
  if (!Array.isArray(release.assets)) throw new Error("release assets are missing");
  const result = new Map();
  for (const asset of release.assets) {
    if (!asset || typeof asset.name !== "string" || !Number.isSafeInteger(asset.size)) {
      throw new Error("release asset metadata is invalid");
    }
    if (result.has(asset.name)) throw new Error(`duplicate release asset: ${asset.name}`);
    result.set(asset.name, asset);
  }
  return result;
}

function manifestMap(manifest) {
  if (!manifest || manifest.schema !== 1 || !Array.isArray(manifest.files)) {
    throw new Error("release manifest is invalid");
  }
  const result = new Map();
  for (const item of manifest.files) {
    if (!item || typeof item.path !== "string") throw new Error("manifest entry is invalid");
    const name = path.posix.basename(item.path.replaceAll("\\", "/"));
    if (!name || result.has(name)) throw new Error(`duplicate manifest basename: ${name}`);
    if (!Number.isSafeInteger(item.bytes) || item.bytes < 0) throw new Error(`invalid size for ${name}`);
    if (!/^[a-f0-9]{64}$/.test(item.sha256 || "")) throw new Error(`invalid sha256 for ${name}`);
    result.set(name, item);
  }
  return result;
}

function releaseAssetUrl(version, name, repository = REPOSITORY, webRoot = GITHUB_WEB_ROOT) {
  return `${webRoot}/${repository}/releases/download/v${version}/${encodeURIComponent(name)}`;
}

function desktopAssetSpec(version, platform, arch, { linuxFormat = "deb" } = {}) {
  if (platform === "darwin" && (arch === "arm64" || arch === "x64")) {
    return {
      name: `OpenProgram-${version}-mac-${arch}-unsigned.dmg`,
      kind: "dmg",
    };
  }
  if (platform === "win32" && (arch === "x64" || arch === "arm64")) {
    return {
      name: `OpenProgram-${version}-win-${arch}.exe`,
      kind: "windows-installer",
    };
  }
  if (platform === "linux" && (arch === "x64" || arch === "arm64")) {
    if (linuxFormat === "appimage") {
      return {
        name: `OpenProgram-${version}-linux-${arch === "x64" ? "x86_64" : "arm64"}.AppImage`,
        kind: "appimage",
      };
    }
    return {
      name: `OpenProgram-${version}-linux-${arch === "x64" ? "amd64" : "arm64"}.deb`,
      kind: "deb",
    };
  }
  throw new Error(`unsupported Desktop platform: ${platform}/${arch}`);
}

/**
 * The file names that can serve this computer, the preferred one first. A
 * signed Windows App stays on the signed line, so it never looks at an
 * unsigned installer.
 */
function desktopAssetNames(version, platform, arch, { linuxFormat, windowsSignedOnly = true } = {}) {
  const { name } = desktopAssetSpec(version, platform, arch, { linuxFormat });
  if (platform === "darwin") return [name.replace("-unsigned.dmg", ".dmg"), name];
  if (platform === "win32" && !windowsSignedOnly) return [name, name.replace(/\.exe$/, "-unsigned.exe")];
  return [name];
}

function resolveDesktopRelease(
  release,
  manifest,
  currentVersion,
  arch,
  platform = "darwin",
  {
    linuxFormat, windowsSignedOnly = true, versionStore = false, repository = REPOSITORY,
    webRoot = GITHUB_WEB_ROOT,
  } = {},
) {
  if (!release || release.draft !== false) throw new Error("draft release is not eligible");
  if (release.prerelease !== false) throw new Error("prerelease is not eligible");
  const tagMatch = VERSION_RE.exec(String(release.tag_name || ""));
  if (!tagMatch || !String(release.tag_name).startsWith("v")) throw new Error("release tag is invalid");
  const latestVersion = matchedVersion(tagMatch);
  versionParts(currentVersion);
  if (!manifest || manifest.version !== latestVersion) throw new Error("manifest version mismatch");
  const expectedReleaseUrl = `${webRoot}/${repository}/releases/tag/v${latestVersion}`;
  if (release.html_url !== expectedReleaseUrl) throw new Error("release page URL is invalid");
  const releaseAssets = assetMap(release);
  if (!releaseAssets.has("release-manifest.json")) throw new Error("release manifest asset is missing");
  const manifestFiles = manifestMap(manifest);
  let spec = null;
  let names = [];
  try {
    spec = desktopAssetSpec(latestVersion, platform, arch, { linuxFormat });
    names = desktopAssetNames(latestVersion, platform, arch, { linuxFormat, windowsSignedOnly });
  } catch (error) {
    if (!versionStore) throw new DesktopAssetNotPublished(error.message);
  }
  const name = names.find((candidate) => releaseAssets.has(candidate) && manifestFiles.has(candidate));
  // A version-store install takes new versions through its own fetcher, so a
  // release with no App file for this computer is still a release for it.
  if (!name && !versionStore) {
    throw new DesktopAssetNotPublished(`complete Desktop asset is missing: ${names[0]}`);
  }
  const asset = name ? releaseAssets.get(name) : null;
  const entry = name ? manifestFiles.get(name) : null;
  if (name && asset.size !== entry.bytes) throw new Error(`asset size metadata mismatch: ${name}`);
  const result = {
    status: compareVersions(latestVersion, currentVersion) > 0 ? "available" : "up-to-date",
    currentVersion,
    latestVersion,
    publishedAt: typeof release.published_at === "string" ? release.published_at : "",
    releaseName: typeof release.name === "string" ? release.name : `OpenProgram ${latestVersion} Release`,
    releaseNotes: typeof release.body === "string" ? release.body.slice(0, 20_000) : "",
    releaseUrl: expectedReleaseUrl,
    artifactKind: spec ? spec.kind : null,
    asset: name ? {
      name,
      bytes: entry.bytes,
      sha256: entry.sha256,
      url: releaseAssetUrl(latestVersion, name, repository, webRoot),
    } : null,
  };
  return result;
}

function defaultPersistedState() {
  return {
    schema: 1,
    automaticChecks: true,
    autoInstall: "small",
    updateChannel: "stable",
    lastAttemptAt: 0,
    lastSuccessAt: 0,
    release: null,
    // Highest channel sequence seen for the active channel (kept synced with channelSequences).
    channelSequence: 0,
    channelSequences: { stable: 0, preview: 0 },
    // The updater's answer to whether this App can swap in a new App shell:
    // { app: shellSwap.id, value }. It decides; the App only asks.
    shellSwap: null,
  };
}

/**
 * What a prepared update restarts, as the updater found by comparing files
 * (operations/self_update/versions/impact.py). Without an answer it counts as
 * one that restarts everything.
 */
function readImpact(value) {
  const known = value && typeof value === "object" && typeof value.restarts_app === "boolean";
  return known
    ? { restart: value.restarts_app ? "app" : value.restarts_worker === false ? "none" : "worker", small: value.small === true }
    : { restart: "app", small: false };
}

function normalizePersistedState(value) {
  const defaults = defaultPersistedState();
  if (!value || value.schema !== 1) return defaults;
  const updateChannel = UPDATE_CHANNELS.includes(value.updateChannel) ? value.updateChannel : "stable";
  const legacySeq = Number.isSafeInteger(value.channelSequence) && value.channelSequence >= 0
    ? value.channelSequence : 0;
  const rawSeqs = value.channelSequences && typeof value.channelSequences === "object"
    ? value.channelSequences : null;
  const channelSequences = {
    stable: Number.isSafeInteger(rawSeqs?.stable) && rawSeqs.stable >= 0
      ? rawSeqs.stable : (!rawSeqs && updateChannel === "stable" ? legacySeq : 0),
    preview: Number.isSafeInteger(rawSeqs?.preview) && rawSeqs.preview >= 0
      ? rawSeqs.preview : (!rawSeqs && updateChannel === "preview" ? legacySeq : 0),
  };
  return {
    schema: 1,
    automaticChecks: typeof value.automaticChecks === "boolean" ? value.automaticChecks : true,
    // An App from before the choice had a switch for all updates, off by default.
    autoInstall: AUTO_INSTALL.includes(value.autoInstall) ? value.autoInstall
      : value.autoApplyWhenIdle === true ? "all" : "small",
    updateChannel,
    lastAttemptAt: Number.isFinite(value.lastAttemptAt) && value.lastAttemptAt >= 0 ? value.lastAttemptAt : 0,
    lastSuccessAt: Number.isFinite(value.lastSuccessAt) && value.lastSuccessAt >= 0 ? value.lastSuccessAt : 0,
    release: value.release && typeof value.release === "object" ? value.release : null,
    channelSequence: channelSequences[updateChannel],
    channelSequences,
    // A release this computer switched to and then went back from, by its key.
    returned: typeof value.returned === "string" && value.returned.length <= 200 ? value.returned : null,
    // A release that could not be prepared without being asked; it waits for a click.
    unprepared: typeof value.unprepared === "string" && value.unprepared.length <= 200 ? value.unprepared : null,
    shellSwap: value.shellSwap && typeof value.shellSwap.app === "string" && typeof value.shellSwap.value === "boolean"
      ? { app: value.shellSwap.app, value: value.shellSwap.value } : null,
  };
}

function loadStateFile(filePath) {
  try {
    const parsed = JSON.parse(fs.readFileSync(filePath, "utf8"));
    const state = normalizePersistedState(parsed);
    return { state, repaired: JSON.stringify(parsed) !== JSON.stringify(state) };
  } catch (error) {
    return {
      state: defaultPersistedState(),
      repaired: error?.code !== "ENOENT",
    };
  }
}

function readStateFile(filePath) { return loadStateFile(filePath).state; }

function saveStateFileAtomic(filePath, state) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const temporary = `${filePath}.tmp-${process.pid}-${crypto.randomBytes(4).toString("hex")}`;
  try {
    const options = {
      encoding: "utf8",
    };
    if (process.platform !== "win32") options.mode = 0o600;
    fs.writeFileSync(
      temporary,
      `${JSON.stringify(normalizePersistedState(state), null, 2)}\n`,
      options,
    );
    fs.renameSync(temporary, filePath);
  } finally {
    try { fs.unlinkSync(temporary); } catch (_error) { /* already renamed */ }
  }
}

async function saveStateFileAtomicAsync(filePath, state) {
  await fs.promises.mkdir(path.dirname(filePath), { recursive: true });
  const temporary = `${filePath}.tmp-${process.pid}-${crypto.randomBytes(4).toString("hex")}`;
  try {
    const options = {
      encoding: "utf8",
    };
    if (process.platform !== "win32") options.mode = 0o600;
    await fs.promises.writeFile(
      temporary,
      `${JSON.stringify(normalizePersistedState(state), null, 2)}\n`,
      options,
    );
    await fs.promises.rename(temporary, filePath);
  } finally {
    await fs.promises.unlink(temporary).catch(() => { /* already renamed */ });
  }
}

function publicRelease(release) {
  if (!release) return null;
  const { asset: _asset, ...visible } = release;
  return visible;
}

async function requestWithRedirects(fetchImpl, initialUrl, options = {}) {
  const hosts = options.allowedHosts || ALLOWED_HOSTS;
  let current = validateUpdateUrl(initialUrl, hosts);
  for (let redirects = 0; redirects <= MAX_REDIRECTS; redirects += 1) {
    if (options.signal?.aborted) {
      throw transient(new DOMException("The operation was aborted.", "AbortError"));
    }
    const controller = new AbortController();
    const onParentAbort = () => controller.abort();
    options.signal?.addEventListener("abort", onParentAbort, { once: true });
    const timeout = setTimeout(() => controller.abort(), options.timeoutMs || REQUEST_TIMEOUT_MS);
    let response;
    let keepAbortWired = false;
    try {
      response = await fetchImpl(current.toString(), {
        method: "GET",
        redirect: "manual",
        signal: controller.signal,
        headers: {
          Accept: options.accept || "application/octet-stream",
          "User-Agent": "OpenProgram-Desktop-Updater",
          "X-GitHub-Api-Version": "2022-11-28",
          ...options.headers,
        },
      });
      keepAbortWired = true;
    } catch (error) {
      controller.abort();
      throw transient(error);
    } finally {
      clearTimeout(timeout);
      if (!keepAbortWired) options.signal?.removeEventListener("abort", onParentAbort);
    }
    if ([301, 302, 303, 307, 308].includes(response.status)) {
      options.signal?.removeEventListener("abort", onParentAbort);
      await response.body?.cancel?.().catch(() => {});
      controller.abort();
      if (redirects === MAX_REDIRECTS) throw new Error("update redirect limit exceeded");
      const location = response.headers.get("location");
      if (!location) throw new Error("update redirect is missing a location");
      current = validateUpdateUrl(new URL(location, current).toString(), hosts);
      continue;
    }
    if (!response.ok) {
      options.signal?.removeEventListener("abort", onParentAbort);
      await response.body?.cancel?.().catch(() => {});
      controller.abort();
      const error = new Error(`update request failed with HTTP ${response.status}`);
      error.httpStatus = response.status;
      if (response.status === 408 || response.status === 416 || response.status === 429 || response.status >= 500) {
        transient(error);
      }
      throw error;
    }
    Object.defineProperty(response, RESPONSE_ABORT, {
      value: () => {
        options.signal?.removeEventListener("abort", onParentAbort);
        controller.abort();
      },
    });
    return response;
  }
  throw new Error("update redirect limit exceeded");
}

async function nextBodyChunk(iterator, timeoutMs) {
  let timeout;
  return Promise.race([
    iterator.next(),
    new Promise((_resolve, reject) => {
      timeout = setTimeout(() => reject(transient(new Error("response body stalled"))), timeoutMs);
    }),
  ]).finally(() => clearTimeout(timeout));
}

async function readLimited(response, maxBytes) {
  const chunks = [];
  let total = 0;
  const iterator = response.body[Symbol.asyncIterator]();
  try {
    while (true) {
      const next = await nextBodyChunk(iterator, REQUEST_TIMEOUT_MS);
      if (next.done) break;
      const buffer = Buffer.from(next.value);
      total += buffer.length;
      if (total > maxBytes) throw new Error("update metadata exceeds size limit");
      chunks.push(buffer);
    }
  } catch (error) {
    response[RESPONSE_ABORT]?.();
    if (typeof iterator.return === "function") {
      try { iterator.return().catch(() => {}); } catch (_cancelError) { /* best effort */ }
    }
    throw error;
  }
  return Buffer.concat(chunks);
}

async function readJsonLimited(response, maxBytes = 2 * 1024 * 1024) {
  return JSON.parse((await readLimited(response, maxBytes)).toString("utf8"));
}

/** ``signature`` is the hex text of update-source.json.sig, as `sign-file` writes it. */
function signedByReleaseKey(data, signature, keys) {
  const text = signature.toString("ascii").trim();
  if (!SIGNATURE_RE.test(text)) return false;
  const signatureBytes = Buffer.from(text, "hex");
  return keys.some((key) => {
    try {
      const publicKey = crypto.createPublicKey({
        key: Buffer.concat([ED25519_PUBLIC_KEY_PREFIX, Buffer.from(key, "hex")]),
        format: "der",
        type: "spki",
      });
      return crypto.verify(null, data, publicKey, signatureBytes);
    } catch (_error) {
      return false;
    }
  });
}

/** The signed update-source file, or null when it is absent or unverified. */
async function readUpdateSource(fetchImpl, keys = RELEASE_PUBLIC_KEYS) {
  if (!keys.length) return null;
  try {
    const options = {
      allowedHosts: UPDATE_SOURCE_HOSTS,
      accept: "application/json",
      timeoutMs: CHANNEL_REQUEST_TIMEOUT_MS,
    };
    const data = await readLimited(await requestWithRedirects(fetchImpl, UPDATE_SOURCE_URL, options), 64 * 1024);
    const signature = await readLimited(
      await requestWithRedirects(fetchImpl, `${UPDATE_SOURCE_URL}.sig`, options), 1024,
    );
    if (!signedByReleaseKey(data, signature, keys)) return null;
    const source = JSON.parse(data.toString("utf8"));
    if (
      source?.schema !== 1
      || !REPOSITORY_RE.test(source.repository || "")
      || !Array.isArray(source.hosts)
      || source.hosts.length === 0
      || source.hosts.length > 16
      || !source.hosts.every((host) => typeof host === "string" && HOST_RE.test(host))
    ) return null;
    return {
      repository: source.repository,
      webRoot: `https://${source.hosts[0]}`,
      hasApi: false,
      allowedHosts: new Set([...ALLOWED_HOSTS, ...source.hosts]),
    };
  } catch (_error) {
    return null;
  }
}

/** With no API answer, the latest-release page still says which tag it is. */
async function readTagFromLatestRedirect(
  fetchImpl,
  repository,
  allowedHosts,
  webRoot = GITHUB_WEB_ROOT,
  { timeoutMs = CHANNEL_REQUEST_TIMEOUT_MS } = {},
) {
  let current = validateUpdateUrl(`${webRoot}/${repository}/releases/latest`, allowedHosts);
  for (let redirects = 0; redirects <= MAX_REDIRECTS; redirects += 1) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    let response;
    try {
      response = await fetchImpl(current.toString(), {
        method: "GET",
        redirect: "manual",
        signal: controller.signal,
        headers: { Accept: "text/html", "User-Agent": "OpenProgram-Desktop-Updater" },
      });
    } catch (error) {
      throw transient(error);
    } finally {
      clearTimeout(timeout);
    }
    await response.body?.cancel?.().catch(() => {});
    controller.abort();
    if (![301, 302, 303, 307, 308].includes(response.status)) {
      const error = new Error(`the latest release page answered HTTP ${response.status}`);
      error.httpStatus = response.status;
      if (response.status === 408 || response.status === 429 || response.status >= 500) {
        transient(error);
      }
      throw error;
    }
    const location = response.headers.get("location");
    if (!location) throw new Error("update redirect is missing a location");
    current = validateUpdateUrl(new URL(location, current).toString(), allowedHosts);
    const tag = /\/releases\/tag\/(v\d+\.\d+\.\d+(?:\.\d+)?)$/.exec(current.pathname);
    if (tag) return tag[1];
  }
  throw new Error("update redirect limit exceeded");
}

function githubFailed(error) {
  return Boolean(error?.transient || error?.httpStatus);
}

/** What the API would have said, as far as the release's own manifest knows. */
function releaseFromManifest(repository, version, manifest, webRoot = GITHUB_WEB_ROOT) {
  const files = [...manifestMap(manifest).entries()].map(([name, item]) => ({ name, size: item.bytes }));
  return {
    tag_name: `v${version}`,
    name: `OpenProgram ${version} Release`,
    draft: false,
    prerelease: false,
    html_url: `${webRoot}/${repository}/releases/tag/v${version}`,
    published_at: "",
    body: "",
    assets: [{ name: "release-manifest.json", size: 0 }, ...files],
  };
}

/** The error fields of the state; `errorActivity` says what failed (check, download, update, install). */
function updateErrorFields(error, activity) {
  return { errorActivity: activity, ...errorDescription(error, activity) };
}

function looksLikeNetworkError(message) {
  if (/\bHTTP 4\d\d\b/i.test(message) || /exceeded requested byte range/i.test(message)) return false;
  return (
    /\bcurl exit (?:6|7|28|35|52|55|56)\b/i.test(message) ||
    /\b(?:failed to connect|timeout was reached|timed out|took too long|could not resolve host|connection reset|connection refused|network is unreachable|ssl connect error|empty reply from server)\b/i.test(message) ||
    /\b(?:ETIMEDOUT|ECONNREFUSED|ECONNRESET|ENOTFOUND|EAI_AGAIN|EHOSTUNREACH|ENETUNREACH)\b/.test(message) ||
    /could not be (?:read|reached|downloaded)/i.test(message)
  );
}

function errorDescription(error, activity) {
  const message = error instanceof Error ? error.message : String(error);
  if (error?.httpStatus === 403 || error?.httpStatus === 429 || /\bHTTP 429\b/.test(message)) {
    return {
      errorKind: "rate-limited",
      error: text("GitHub is limiting update checks from this network right now. Try again in about an hour.",
        "GitHub 暂时限制了来自此网络的更新检查，请约一小时后再试。"),
    };
  }
  if (error?.transient) {
    return activity === "download"
      ? {
        errorKind: "network",
        error: text("The download stopped before it finished. Start it again and it will continue where it left off.",
          "下载中断。重新开始后会从中断处继续。"),
      }
      : {
        errorKind: "network",
        error: text("OpenProgram couldn't reach the update server. Check your internet connection and try again.",
          "OpenProgram 无法连接更新服务器。请检查网络连接后重试。"),
      };
  }
  if (looksLikeNetworkError(message)) {
    return {
      errorKind: "network",
      error: text("OpenProgram couldn't reach GitHub right now. Try again in a moment.", "OpenProgram 暂时无法连接 GitHub，请稍后重试。"),
    };
  }
  return { errorKind: "failed", error: message };
}

async function writeAll(file, buffer) {
  let offset = 0;
  while (offset < buffer.length) {
    const result = await file.write(buffer, offset, buffer.length - offset);
    if (!result || !Number.isSafeInteger(result.bytesWritten) || result.bytesWritten <= 0) {
      throw new Error("update file write made no progress");
    }
    offset += result.bytesWritten;
  }
}

function partialDownloadPath(targetPath, asset) {
  return `${targetPath}.${asset.sha256.slice(0, 16)}.part`;
}

/** What an earlier attempt left: its length and a hash already fed with it. */
async function readPartialDownload(partial, asset) {
  const hash = crypto.createHash("sha256");
  let info;
  try {
    info = await fs.promises.lstat(partial);
  } catch (_error) {
    return { bytes: 0, hash };
  }
  if (!info.isFile() || info.size > asset.bytes) {
    await fs.promises.rm(partial, { recursive: true, force: true });
    return { bytes: 0, hash };
  }
  for await (const chunk of fs.createReadStream(partial)) hash.update(chunk);
  return { bytes: info.size, hash };
}

function continuesAt(response, offset, totalBytes) {
  const range = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(response.headers.get("content-range") || "");
  return Boolean(range) && Number(range[1]) === offset && Number(range[3]) === totalBytes;
}

async function downloadAttempt(fetchImpl, asset, targetPath, partial, onProgress, allowedHosts, signal = null) {
  let { bytes: total, hash } = await readPartialDownload(partial, asset);
  let response = null;
  if (total < asset.bytes) {
    try {
      response = await requestWithRedirects(fetchImpl, asset.url, {
        headers: total > 0 ? { Range: `bytes=${total}-` } : {},
        allowedHosts,
        signal,
      });
    } catch (error) {
      if (error.httpStatus === 416) await fs.promises.unlink(partial).catch(() => {});
      throw error;
    }
  }
  let file = null;
  try {
    if (response) {
      if (total > 0 && response.status === 206 && !continuesAt(response, total, asset.bytes)) {
        throw Object.assign(transient(new Error("download range mismatch")), { discardPartial: true });
      }
      if (total > 0 && response.status !== 206) {
        total = 0;
        hash = crypto.createHash("sha256");
      }
      fs.mkdirSync(path.dirname(targetPath), { recursive: true });
      if (total === 0) await fs.promises.unlink(partial).catch(() => {});
      const flags = total > 0 ? "a" : "wx";
      file = process.platform === "win32"
        ? await fs.promises.open(partial, flags)
        : await fs.promises.open(partial, flags, 0o600);
      onProgress(total, asset.bytes);
      const iterator = response.body[Symbol.asyncIterator]();
      try {
        while (true) {
          let next;
          try {
            next = await nextBodyChunk(iterator, DOWNLOAD_IDLE_TIMEOUT_MS);
          } catch (error) {
            throw transient(error);
          }
          if (next.done) break;
          const buffer = Buffer.from(next.value);
          if (total + buffer.length > asset.bytes) {
            throw Object.assign(new Error("download exceeds expected size"), { discardPartial: true });
          }
          await writeAll(file, buffer);
          total += buffer.length;
          hash.update(buffer);
          onProgress(total, asset.bytes);
        }
      } catch (error) {
        response[RESPONSE_ABORT]?.();
        if (typeof iterator.return === "function") {
          try { iterator.return().catch(() => {}); } catch (_cancelError) { /* best effort */ }
        }
        throw error;
      }
      await file.close();
      file = null;
    }
    if (total !== asset.bytes) throw transient(new Error("download size mismatch"));
    if (hash.digest("hex") !== asset.sha256) {
      throw Object.assign(new Error("download checksum mismatch"), { discardPartial: true });
    }
    for (let attempt = 0; attempt < 8; attempt += 1) {
      try {
        await fs.promises.rename(partial, targetPath);
        break;
      } catch (error) {
        if (!["EPERM", "EBUSY", "EACCES"].includes(error?.code) || attempt === 7) throw error;
        await new Promise((resolve) => { setTimeout(resolve, 50 * (attempt + 1)); });
      }
    }
  } catch (error) {
    response?.[RESPONSE_ABORT]?.();
    if (file) await file.close().catch(() => {});
    if (error.discardPartial) await fs.promises.unlink(partial).catch(() => {});
    throw error;
  }
}

/**
 * Fetch an asset to `targetPath`, trying again after a network failure from
 * where the last attempt stopped. The partial file stays beside the target, so
 * the next try continues too, even after the App was closed.
 */
async function downloadVerified(fetchImpl, asset, targetPath, onProgress = () => {}, {
  allowedHosts,
  attempts = DOWNLOAD_ATTEMPTS,
  retryDelayMs = DOWNLOAD_RETRY_DELAY_MS,
  signal = null,
} = {}) {
  const partial = partialDownloadPath(targetPath, asset);
  for (let attempt = 1; ; attempt += 1) {
    if (signal?.aborted) throw new DOMException("The operation was aborted.", "AbortError");
    try {
      await downloadAttempt(fetchImpl, asset, targetPath, partial, onProgress, allowedHosts, signal);
      return;
    } catch (error) {
      if (signal?.aborted || !error?.transient || attempt >= attempts) throw error;
      const delay = Math.min(retryDelayMs * 2 ** (attempt - 1), DOWNLOAD_RETRY_LIMIT_MS);
      await new Promise((resolve) => { setTimeout(resolve, delay); });
    }
  }
}

/** Whether `file` is the asset's, byte for byte. */
async function fileMatches(file, asset) {
  const hash = crypto.createHash("sha256");
  try {
    for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  } catch (_error) {
    return false;
  }
  return hash.digest("hex") === asset.sha256;
}

/**
 * What `openprogram upgrade --json` reported: its last line of output. With
 * no JSON line the updater's own last words on stderr say why it stopped.
 */
function parseUpgradeOutcome(output, exitCode, errorOutput = "") {
  const line = String(output || "").trim().split(/\r?\n/).at(-1);
  try {
    const outcome = JSON.parse(line);
    if (outcome && typeof outcome === "object") return outcome;
  } catch (_error) {
    // Not the JSON line: described below.
  }
  const said = String(errorOutput || "").trim().split(/\r?\n/).map((part) => part.trim()).filter(Boolean).at(-1) || "";
  return {
    ok: exitCode === 0,
    detail: exitCode === 0 ? ""
      : said ? text(`The update stopped: ${said.slice(0, 400)}`, `更新已停止：${said.slice(0, 400)}`)
        : text(`The update stopped with code ${exitCode}. Try again from Settings.`, `更新已停止（代码 ${exitCode}）。请在设置中重试。`),
  };
}

function channelAssetUrl(name) {
  return `${GITHUB_WEB_ROOT}/${REPOSITORY}/releases/download/${CHANNEL_TAG}/${name}`;
}

function channelReleaseUrl(version) {
  return `${GITHUB_WEB_ROOT}/${REPOSITORY}/releases/tag/v${version}`;
}

/**
 * The signed channel.json: one file, `{"signed": "<pointer JSON text>",
 * "signature": "<hex Ed25519 of that text>"}`. Throws when the signature or
 * fields do not check out; null when the file is missing (between the delete
 * and upload that replace it; the next check finds it). channel.json must
 * name an announced release, like channel.py's `parse`.
 */
async function readChannel(
  fetchImpl,
  keys = RELEASE_PUBLIC_KEYS,
  updateChannel = "stable",
  { attempts = CHANNEL_READ_ATTEMPTS, retryDelayMs = CHANNEL_RETRY_DELAY_MS } = {},
) {
  const preview = updateChannel === "preview";
  const url = channelAssetUrl(preview ? PREVIEW_FILE : CHANNEL_FILE);
  let blob;
  for (let attempt = 1; ; attempt += 1) {
    try {
      blob = await readLimited(
        await requestWithRedirects(fetchImpl, url, { timeoutMs: CHANNEL_REQUEST_TIMEOUT_MS }),
        MAX_POINTER_BYTES,
      );
      break;
    } catch (error) {
      if (error.httpStatus === 404) return null;
      if (!error?.transient || attempt >= attempts) throw error;
      if (retryDelayMs > 0) {
        const delay = retryDelayMs * 2 ** (attempt - 1);
        await new Promise((resolve) => { setTimeout(resolve, delay); });
      }
    }
  }
  let envelope;
  try {
    envelope = JSON.parse(blob.toString("utf8"));
  } catch (_error) {
    throw new Error("the update channel is unreadable");
  }
  if (typeof envelope?.signed !== "string" || typeof envelope.signature !== "string") {
    throw new Error("this App does not read this update channel");
  }
  const data = Buffer.from(envelope.signed, "utf8");
  if (!signedByReleaseKey(data, Buffer.from(envelope.signature, "ascii"), keys)) {
    throw new Error("the update channel's signature does not verify");
  }
  let channel;
  try {
    channel = JSON.parse(envelope.signed);
  } catch (_error) {
    throw new Error("the update channel is unreadable");
  }
  if (
    channel?.schema !== CHANNEL_SCHEMA
    || channel.pointer !== (preview ? PREVIEW_POINTER : CHANNEL_POINTER)
    || typeof channel.announce !== "boolean"
    || (!preview && channel.announce !== true)
    || !Number.isSafeInteger(channel.sequence) || channel.sequence < 0
    || typeof channel.published_at !== "string" || Number.isNaN(Date.parse(channel.published_at))
    || typeof channel.version !== "string" || !PLAIN_VERSION_RE.test(channel.version)
    || typeof channel.notes !== "string" || channel.notes.length > 20_000
    || typeof channel.commit !== "string" || !COMMIT_RE.test(channel.commit)
    || !Number.isSafeInteger(channel.shell_compat)
    || typeof channel.build !== "string" || !BUILD_RE.test(channel.build)
  ) throw new Error("the update channel is invalid");
  return channel;
}

/** Newer than the running build; a matching commit or sequence counts as up-to-date. */
function channelStatus(channel, running) {
  const have = running?.sequence;
  if (Number.isSafeInteger(have) && channel?.sequence <= have) return "up-to-date";
  if (channel?.commit && running?.commit === channel.commit) return "up-to-date";
  if (channel?.commit && Array.isArray(running?.commits) && running.commits.includes(channel.commit)) return "up-to-date";
  return "available";
}

/** Whether the running shell can host code of `shellCompat`; unknown counts as yes. */
function shellFits(running, shellCompat) {
  if (!running) return true;
  const range = running.shellCompat;
  return range ? shellCompat >= range.min && shellCompat <= range.max : shellCompat === running.shell_compat;
}

/** The channel as a release the rest of the service handles. */
function channelRelease(channel, running, currentVersion) {
  // A Preview publish that is not a release is told apart by its build.
  const latestVersion = channel.announce ? channel.version : `${channel.version} Preview ${channel.build.slice(0, 7)}`;
  return {
    channel: CHANNEL_TAG,
    sequence: channel.sequence,
    version: channel.version,
    commit: channel.commit,
    shellCompat: channel.shell_compat,
    status: channelStatus(channel, running),
    currentVersion,
    latestVersion,
    publishedAt: channel.published_at,
    releaseName: `OpenProgram ${latestVersion}`,
    releaseNotes: channel.notes,
    releaseUrl: channelReleaseUrl(channel.version),
    artifactKind: null,
    asset: null,
  };
}

function validChannelRelease(cached, currentVersion) {
  return cached.channel === CHANNEL_TAG
    && Number.isSafeInteger(cached.sequence)
    && typeof cached.version === "string" && PLAIN_VERSION_RE.test(cached.version)
    && typeof cached.commit === "string" && COMMIT_RE.test(cached.commit)
    && Number.isSafeInteger(cached.shellCompat)
    && typeof cached.latestVersion === "string" && cached.latestVersion.length <= 64
    && typeof cached.publishedAt === "string" && typeof cached.releaseName === "string"
    && typeof cached.releaseNotes === "string" && cached.releaseNotes.length <= 20_000
    && cached.releaseUrl === channelReleaseUrl(cached.version)
    && cached.asset === null && cached.artifactKind === null
    && (cached.applied === undefined || typeof cached.applied === "boolean")
    && cached.currentVersion === currentVersion;
}

/** What a prepared update is matched by: a channel version can repeat across sequences. */
function releaseKey(release) {
  return release?.channel === CHANNEL_TAG ? `${release.latestVersion}#${release.sequence}` : release?.latestVersion;
}

function waitingFor(outcome, reason) {
  return outcome?.reason === reason || outcome?.outcome === reason;
}

/** This computer's name in layer names: shell-macos-arm64, shell-windows-x86_64, shell-linux-x86_64. */
function layerPlatform(platform, arch) {
  const system = { darwin: "macos", win32: "windows", linux: "linux" }[platform];
  const machine = { x64: "x86_64", arm64: "arm64" }[arch];
  return system && machine ? `${system}-${machine}` : null;
}

/** Whether the channel carries an App shell layer for this computer. */
function hasShellLayer(channel, platform, arch) {
  return shellLayerVersion(channel, platform, arch) !== null;
}

/** The App version of the channel's shell layer for this computer, or null. */
function shellLayerVersion(channel, platform, arch) {
  const name = layerPlatform(platform, arch);
  const layers = channel?.layers;
  if (!name || !layers || typeof layers !== "object" || !Object.hasOwn(layers, `shell-${name}`)) return null;
  const version = layers[`shell-${name}`]?.version;
  return typeof version === "string" && PLAIN_VERSION_RE.test(version) ? version : null;
}

function githubSource() {
  return { repository: REPOSITORY, webRoot: GITHUB_WEB_ROOT, hasApi: true, allowedHosts: ALLOWED_HOSTS };
}

class DesktopUpdateService {
  constructor({
    currentVersion,
    arch,
    platform = "darwin",
    statePath,
    fetchImpl,
    chooseSavePath,
    verifyArtifact = async () => {},
    openPath,
    emit,
    now = Date.now,
    linuxFormat = "deb",
    windowsLine = async () => ({ signed: true }),
    versionStore = false,
    readCurrentVersion = null,
    applyVersionUpdate = null,
    prepareVersionUpdate = null,
    versionPrepareRetryDelayMs = VERSION_PREPARE_RETRY_DELAY_MS,
    readPreparedUpdate = null,
    relaunchApp = () => {},
    pictureWindow = async () => {},
    updateSourceKeys = RELEASE_PUBLIC_KEYS,
    shellSwap = null,
    readRunningBuild = null,
    fullUpdate = null,
    installPackage = null,
    onHotSwitch = null,
    isBusy = () => false,
    checkWorkerIdle = async () => true,
    secondsSinceInput = () => Infinity,
    idleGraceMs = 3_000,
    idlePollMs = 5_000,
  }) {
    // A version-store App that can replace itself (macOS, Windows, an
    // AppImage) takes a new App shell from its layer: the updater stages it,
    // Restart to update swaps it in (app-replace.js). Elsewhere a new shell is
    // an installer the user opens.
    this.shellSwap = versionStore ? shellSwap : null;
    this.currentVersion = currentVersion;
    this.arch = arch;
    this.platform = platform;
    this.linuxFormat = linuxFormat;
    // Installs a .deb over this App after the system asked for the password (package-install.js).
    this.installPackage = installPackage;
    this.packageDirectory = path.join(path.dirname(statePath), "updates");
    this.windowsLine = windowsLine;
    this.versionStore = versionStore;
    this.readCurrentVersion = readCurrentVersion;
    this.applyVersionUpdate = applyVersionUpdate;
    // Prepares a version-store update without switching: "ready" then offers
    // Restart to update, which switches and starts the App again.
    this.prepareVersionUpdate = prepareVersionUpdate;
    this.versionPrepareRetryDelayMs = versionPrepareRetryDelayMs;
    this.readPreparedUpdate = versionStore ? readPreparedUpdate : null;
    this.relaunchApp = relaunchApp;
    this.onHotSwitch = typeof onHotSwitch === "function" ? onHotSwitch : null;
    this.isBusy = typeof isBusy === "function" ? isBusy : () => false;
    this.checkWorkerIdle = typeof checkWorkerIdle === "function" ? checkWorkerIdle : async () => true;
    // How long nobody has touched this computer.
    this.secondsSinceInput = secondsSinceInput;
    this.idleGraceMs = Number.isFinite(idleGraceMs) && idleGraceMs >= 0 ? idleGraceMs : 3_000;
    this.idlePollMs = Number.isFinite(idlePollMs) && idlePollMs > 0 ? idlePollMs : 5_000;
    // Pictures the window as the person sees it, before the switch stops the
    // worker behind it; the App shows that picture while it starts again.
    this.pictureWindow = pictureWindow;
    this.updateSourceKeys = updateSourceKeys;
    // A version-store App's running build: { sequence, shell_compat,
    // shellCompat: { min, max } }, or null when it cannot be read. With it the
    // App checks the update channel instead of the stable release.
    this.readRunningBuild = versionStore ? readRunningBuild : null;
    // The App shell's own full update (shell/full-update.js): the complete
    // newer App, put in place by the shell. It needs nothing from this
    // version, so it is how an update still arrives when this version's own
    // updater fails or cannot take a release. Absent in older shells.
    this.fullUpdate = fullUpdate;
    // What it offered at the last check: { version, installsInPlace }, or null.
    this.fullUpdateOffer = null;
    this.fullUpdateError = null;
    this.source = githubSource();
    this.statePath = statePath;
    this.fetchImpl = fetchImpl;
    this.chooseSavePath = chooseSavePath;
    this.verifyArtifact = verifyArtifact;
    this.openPath = openPath;
    this.emit = emit || (() => {});
    this.now = now;
    const loaded = loadStateFile(statePath);
    this.persisted = loaded.state;
    let repairedState = loaded.repaired;
    const cached = this.persisted.release;
    if (cached !== null && cached.channel !== undefined) {
      if (this.readRunningBuild && validChannelRelease(cached, currentVersion)) {
        this.persisted.release = { ...cached, status: this.channelStatus(cached) };
      } else {
        this.persisted.release = null;
        this.persisted.lastAttemptAt = 0;
        this.persisted.lastSuccessAt = 0;
        repairedState = true;
      }
    } else if (cached !== null) {
      try {
        const assetOptions = { linuxFormat, windowsSignedOnly: false };
        const expectedAsset = desktopAssetSpec(cached.latestVersion, platform, arch, assetOptions);
        const expectedNames = desktopAssetNames(cached.latestVersion, platform, arch, assetOptions);
        const hasNoAsset = versionStore && cached.asset === null;
        if (
          ![
            cached.currentVersion,
            cached.latestVersion,
            cached.publishedAt,
            cached.releaseName,
            cached.releaseNotes,
            cached.releaseUrl,
          ].every((value) => typeof value === "string")
          || cached.currentVersion !== currentVersion
          || cached.releaseNotes.length > 20_000
          || cached.artifactKind !== expectedAsset.kind
          || cached.releaseUrl !== `https://github.com/${REPOSITORY}/releases/tag/v${cached.latestVersion}`
          || (!hasNoAsset && (
            !expectedNames.includes(cached.asset?.name)
            || cached.asset?.url !== releaseAssetUrl(cached.latestVersion, cached.asset.name)
            || !Number.isSafeInteger(cached.asset?.bytes)
            || cached.asset.bytes < 0
            || !/^[a-f0-9]{64}$/.test(cached.asset?.sha256 || "")
          ))
        ) throw new Error("cached release is invalid");
        this.persisted.release = {
          ...cached,
          status: compareVersions(cached.latestVersion, currentVersion) > 0 ? "available" : "up-to-date",
        };
      } catch (_error) {
        this.persisted.release = null;
        this.persisted.lastAttemptAt = 0;
        this.persisted.lastSuccessAt = 0;
        repairedState = true;
      }
    }
    if (repairedState) {
      try { saveStateFileAtomic(this.statePath, this.persisted); } catch (_error) { /* retry later */ }
    }
    // The prepared update: { version, key, kind: "version" | "app", versionId?, impact, untested? }.
    this.prepared = null;
    let initialStatus = this.persisted.release?.status || "idle";
    let initialReadyVersion = null;
    let initialRestart = "app";
    if (this.readPreparedUpdate && this.persisted.release) {
      try {
        const restored = this.readPreparedUpdate(this.persisted.release);
        if (restored && typeof restored.version === "string" && restored.version) {
          this.prepared = {
            version: restored.version,
            key: restored.key || releaseKey(this.persisted.release),
            kind: restored.kind || "version",
            versionId: typeof restored.versionId === "string" && restored.versionId ? restored.versionId : null,
            impact: readImpact(restored.impact),
          };
          initialStatus = "ready";
          initialReadyVersion = restored.version;
          initialRestart = this.restartOf(this.prepared);
        }
      } catch (_error) { /* ignore unreadable held state */ }
    }
    this.scheduledInstallKey = null;
    // Nobody asked for this install: it waits until no one would notice it.
    this.scheduledQuietly = false;
    // The download under way was started by a check, not by a click.
    this.downloadQuiet = false;
    this.idleGraceTimer = null;
    this.idlePollTimer = null;
    this.idleCheckInFlight = false;
    this.publicState = {
      status: initialStatus,
      currentVersion,
      automaticChecks: this.persisted.automaticChecks,
      autoInstall: this.persisted.autoInstall,
      // Work under way that nobody asked for and that needs nobody: the sidebar says nothing of it.
      quiet: false,
      scheduledInstall: false,
      updateChannel: this.persisted.updateChannel,
      checkedAt: this.persisted.lastSuccessAt || null,
      release: publicRelease(this.persisted.release),
      progress: null,
      error: null,
      errorKind: null,
      errorActivity: null,
      updateKind: null,
      needsNewShell: null,
      // The version prepared to swap in on restart; the sidebar's badge.
      readyVersion: initialReadyVersion,
      ...this.restartState(initialRestart),
    };
    this.checkPromise = null;
    this.downloadPromise = null;
    this.installPromise = null;
    this.channelGeneration = 0;
    this.checkGeneration = 0;
    this.downloadGeneration = 0;
    this.downloadAbortController = null;
    this.disposed = false;
  }

  /** Whether the found release goes in from here, without the owner handling a file. */
  replacesItself() {
    return this.takesVersion() || Boolean(this.fullUpdateOffer?.installsInPlace) || this.takesPackage(this.persisted.release);
  }

  takesPackage(release) {
    return Boolean(this.installPackage && release?.asset) && release.artifactKind === "deb";
  }

  /** What installing `prepared` starts again: "app", "worker" (the window stays) or "none" (nothing stops). */
  restartOf(prepared) {
    if (!prepared || prepared.kind !== "version" || this.shellSwap?.staged?.() || !this.onHotSwitch) return "app";
    return (prepared.impact || readImpact(null)).restart;
  }

  /** The public fields about it; `requiresRestart` is whether the App itself starts again. */
  restartState(restart) {
    return { restart, requiresRestart: restart === "app" };
  }

  isScheduledInstallActive() {
    return Boolean(
      this.scheduledInstallKey
      && this.persisted.release
      && this.scheduledInstallKey === releaseKey(this.persisted.release),
    );
  }

  getState() {
    // A version-store update, new App shell included, installs on restart; anything else opens an installer.
    return {
      ...structuredClone(this.publicState),
      scheduledInstall: this.isScheduledInstallActive(),
      installsInPlace: this.replacesItself(),
    };
  }

  publish(patch) {
    Object.assign(this.publicState, patch);
    this.publicState.scheduledInstall = this.isScheduledInstallActive();
    this.emit(this.getState());
  }

  persist() { saveStateFileAtomic(this.statePath, this.persisted); }

  persistAsync() { return saveStateFileAtomicAsync(this.statePath, this.persisted); }

  clearIdleTimers() {
    if (this.idleGraceTimer !== null) {
      clearTimeout(this.idleGraceTimer);
      this.idleGraceTimer = null;
    }
    if (this.idlePollTimer !== null) {
      clearTimeout(this.idlePollTimer);
      this.idlePollTimer = null;
    }
  }

  clearScheduledInstall({ publish = true } = {}) {
    this.clearIdleTimers();
    const had = Boolean(this.scheduledInstallKey);
    this.scheduledInstallKey = null;
    this.scheduledQuietly = false;
    if (publish && had) {
      this.publish({ scheduledInstall: false });
    }
  }

  dispose() {
    this.disposed = true;
    this.clearIdleTimers();
    this.downloadAbortController?.abort();
  }

  syncCurrentVersion() {
    if (!this.readCurrentVersion) return this.currentVersion;
    const next = this.readCurrentVersion();
    if (next && next !== this.currentVersion) {
      this.currentVersion = next;
      this.publish({ currentVersion: this.currentVersion });
    }
    return this.currentVersion;
  }

  setAutomaticChecks(enabled) {
    const next = {
      ...this.persisted,
      automaticChecks: Boolean(enabled),
    };
    saveStateFileAtomic(this.statePath, next);
    this.persisted = next;
    this.publish({ automaticChecks: next.automaticChecks });
    return this.getState();
  }

  /** Which updates install by themselves: "small" ones (nothing the owner would notice stops), "all", or none ("off"). */
  setAutoInstall(mode) {
    if (!AUTO_INSTALL.includes(mode)) throw new Error(`unknown choice of automatic updates: ${mode}`);
    const next = { ...this.persisted, autoInstall: mode };
    saveStateFileAtomic(this.statePath, next);
    this.persisted = next;
    if (this.scheduledQuietly) this.clearScheduledInstall();
    this.publish({ autoInstall: mode });
    this.goOnByItself();
    return this.getState();
  }

  /** Whether the owner's choice covers installing `prepared`. One whose trial did not pass waits for a click. */
  installsByItself(prepared) {
    const { autoInstall, returned } = this.persisted;
    if (autoInstall === "off" || prepared.untested || returned === prepared.key) return false;
    return autoInstall === "all" || (this.restartOf(prepared) !== "app" && Boolean(prepared.impact?.small));
  }

  /**
   * Take the next step towards the found release without being asked, as far
   * as the owner's choice goes: prepare it, then install it. A release that
   * failed here before waits for a click.
   */
  goOnByItself() {
    const { autoInstall, release } = this.persisted;
    const key = releaseKey(release);
    if (
      this.disposed || autoInstall === "off" || !key || this.installPromise || this.downloadPromise || this.scheduledInstallKey
      || this.persisted.returned === key
    ) return;
    if (this.prepared?.key === key) {
      if (!this.installsByItself(this.prepared)) return;
      this.scheduledInstallKey = key;
      this.scheduledQuietly = true;
      this.evaluateScheduledInstall();
      return;
    }
    if (release.status !== "available" || this.persisted.unprepared === key) return;
    if (!this.replacesItself()) return;
    void this.download({ quiet: true }).catch(() => {});
  }

  /** Whether an install nobody asked for would go unnoticed now. */
  unnoticed() {
    const needed = QUIET_SECONDS[this.restartOf(this.prepared)];
    return needed === 0 || this.secondsSinceInput() >= needed;
  }

  async installWhenIdle() {
    if (this.disposed) return this.getState();
    const release = this.persisted.release;
    const key = releaseKey(release);
    const hasPrepared = Boolean(this.prepared && key && this.prepared.key === key);
    const canDownloadInPlace = Boolean(
      release
      && release.status === "available"
      && this.replacesItself(),
    );
    if (!release || !key || (!hasPrepared && !canDownloadInPlace)) {
      throw new Error("no in-place update is available to schedule");
    }
    this.scheduledInstallKey = key;
    this.scheduledQuietly = false;
    this.publish({ scheduledInstall: true, quiet: false });
    if (hasPrepared) {
      this.evaluateScheduledInstall();
    } else if (!this.downloadPromise) {
      void this.download().catch(() => {});
    }
    return this.getState();
  }

  cancelScheduledInstall() {
    this.clearScheduledInstall({ publish: true });
    return this.getState();
  }

  notifyBusyChanged(busy) {
    if (this.disposed || !this.scheduledInstallKey || !this.prepared || this.prepared.key !== this.scheduledInstallKey) return;
    if (busy) {
      if (this.idleGraceTimer !== null) {
        clearTimeout(this.idleGraceTimer);
        this.idleGraceTimer = null;
      }
      this.armIdlePollTimer();
      return;
    }
    this.evaluateScheduledInstall();
  }

  armIdlePollTimer() {
    if (this.disposed || this.idlePollTimer !== null || !this.scheduledInstallKey) return;
    this.idlePollTimer = setTimeout(() => {
      this.idlePollTimer = null;
      this.evaluateScheduledInstall();
    }, this.idlePollMs);
    this.idlePollTimer.unref?.();
  }

  /** Whether the scheduled install has to wait: for what runs, or for a moment nobody notices. */
  mustWait() {
    const runs = this.restartOf(this.prepared) !== "none" && this.isBusy();
    return runs || (this.scheduledQuietly && !this.unnoticed());
  }

  evaluateScheduledInstall() {
    if (
      this.disposed
      || !this.scheduledInstallKey
      || !this.prepared
      || this.prepared.key !== this.scheduledInstallKey
      || this.installPromise
      || this.downloadPromise
    ) {
      return;
    }
    if (this.mustWait()) {
      if (this.idleGraceTimer !== null) {
        clearTimeout(this.idleGraceTimer);
        this.idleGraceTimer = null;
      }
      this.armIdlePollTimer();
      return;
    }
    if (this.idleGraceTimer !== null || this.idleCheckInFlight) return;
    this.idleGraceTimer = setTimeout(() => {
      this.idleGraceTimer = null;
      void this.tryRunScheduledInstall();
    }, this.idleGraceMs);
    this.idleGraceTimer.unref?.();
  }

  async tryRunScheduledInstall() {
    if (this.idleGraceTimer !== null) {
      clearTimeout(this.idleGraceTimer);
      this.idleGraceTimer = null;
    }
    if (
      this.disposed
      || this.idleCheckInFlight
      || !this.scheduledInstallKey
      || !this.prepared
      || this.prepared.key !== this.scheduledInstallKey
      || this.installPromise
      || this.downloadPromise
    ) {
      return;
    }
    if (this.mustWait()) {
      this.armIdlePollTimer();
      return;
    }
    this.idleCheckInFlight = true;
    let workerIdle = false;
    try {
      try {
        workerIdle = this.restartOf(this.prepared) === "none" || Boolean(await this.checkWorkerIdle());
      } catch (_error) {
        workerIdle = false;
      }
    } finally {
      this.idleCheckInFlight = false;
    }
    if (
      this.disposed
      || !this.scheduledInstallKey
      || !this.prepared
      || this.prepared.key !== this.scheduledInstallKey
      || this.installPromise
      || this.downloadPromise
    ) {
      return;
    }
    if (this.mustWait() || !workerIdle) {
      this.armIdlePollTimer();
      return;
    }
    this.clearScheduledInstall({ publish: true });
    void this.install().catch(() => {});
  }

  /**
   * Stable or Preview. A switch checks at once; leaving Preview keeps the
   * running version until Stable reaches it (a lower sequence is not newer).
   */
  async setUpdateChannel(channel) {
    if (!UPDATE_CHANNELS.includes(channel)) throw new Error(`unknown update channel: ${channel}`);
    if (this.disposed) return this.getState();
    if (this.installPromise) throw new Error("Cannot switch update channel while an update is installing.");
    if (channel === this.persisted.updateChannel) return this.getState();
    this.channelGeneration += 1;
    this.downloadAbortController?.abort();
    const channelSequences = this.persisted.channelSequences || { stable: 0, preview: 0 };
    const next = {
      ...this.persisted,
      updateChannel: channel,
      channelSequence: channelSequences[channel] || 0,
      release: null,
    };
    saveStateFileAtomic(this.statePath, next);
    this.persisted = next;
    this.prepared = null;
    this.fullUpdateOffer = null;
    this.fullUpdateError = null;
    this.clearScheduledInstall({ publish: false });
    this.publish({
      updateChannel: channel,
      release: null,
      readyVersion: null,
      ...this.restartState("app"),
      scheduledInstall: false,
      status: "idle",
      progress: null,
      updateKind: null,
      needsNewShell: null,
      error: null,
      errorKind: null,
      errorActivity: null,
    });
    return this.check({ force: true });
  }

  runningBuild() {
    try {
      return this.readRunningBuild?.() || null;
    } catch (_error) {
      return null;
    }
  }

  /** `applied` marks a channel update the updater took or found already held. */
  channelStatus(release) {
    return release.applied ? "up-to-date" : channelStatus(release, this.runningBuild());
  }

  /** One check; main.js runs one ~30 s after start and then every hour. */
  async check() {
    if (this.disposed || this.installPromise) return this.getState();
    if (this.downloadPromise && this.downloadGeneration === this.channelGeneration) return this.getState();
    if (this.checkPromise && this.checkGeneration === this.channelGeneration) return this.checkPromise;
    const generation = this.channelGeneration;
    const channel = this.persisted.updateChannel;
    this.checkGeneration = generation;
    const promise = this.runCheck(this.now(), generation, channel).finally(() => {
      if (this.checkPromise === promise) this.checkPromise = null;
    });
    this.checkPromise = promise;
    return promise;
  }

  /**
   * The newest release of one source: GitHub's API, or the latest-release page
   * when the API cannot answer. A signed update source has only the page.
   */
  async readRelease(source) {
    const { repository, allowedHosts, webRoot, hasApi } = source;
    let release = null;
    let version;
    try {
      if (!hasApi) throw transient(new Error("this source has no release API"));
      const latestResponse = await requestWithRedirects(
        this.fetchImpl,
        `https://api.github.com/repos/${repository}/releases/latest`,
        { accept: "application/vnd.github+json", allowedHosts, timeoutMs: CHANNEL_REQUEST_TIMEOUT_MS },
      );
      release = await readJsonLimited(latestResponse);
      const tag = String(release.tag_name || "");
      const match = VERSION_RE.exec(tag);
      if (!match || !tag.startsWith("v")) throw new Error("release tag is invalid");
      version = matchedVersion(match);
    } catch (error) {
      if (!githubFailed(error)) throw error;
      release = null;
      try {
        version = (await readTagFromLatestRedirect(this.fetchImpl, repository, allowedHosts, webRoot)).slice(1);
      } catch (_fallbackError) {
        throw error;
      }
    }
    const manifestResponse = await requestWithRedirects(
      this.fetchImpl,
      releaseAssetUrl(version, "release-manifest.json", repository, webRoot),
      { allowedHosts, timeoutMs: CHANNEL_REQUEST_TIMEOUT_MS },
    );
    const manifest = await readJsonLimited(manifestResponse);
    return { source, manifest, release: release || releaseFromManifest(repository, version, manifest, webRoot) };
  }

  async readLatestRelease() {
    const github = githubSource();
    try {
      return await this.readRelease(github);
    } catch (error) {
      if (!githubFailed(error)) throw error;
      const source = await readUpdateSource(this.fetchImpl, this.updateSourceKeys);
      if (!source) throw error;
      try {
        return await this.readRelease(source);
      } catch (_sourceError) {
        throw error;
      }
    }
  }

  /** The newest stable release as this App's update; throws DesktopAssetNotPublished when it has no file here. */
  async resolveStable() {
    const { source, manifest, release } = await this.readLatestRelease();
    const line = this.platform === "win32" ? await this.windowsLine() : null;
    const stable = resolveDesktopRelease(
      release, manifest, this.currentVersion, this.arch, this.platform, {
        linuxFormat: this.linuxFormat,
        windowsSignedOnly: line ? line.signed : true,
        versionStore: this.versionStore,
        repository: source.repository,
        webRoot: source.webRoot,
      },
    );
    return { source, release: stable };
  }

  /**
   * A version-store App's check: its channel's pointer only (channel.json, or latest.json on Preview). A missing channel, or one
   * older than one already seen (a replay), means no update. An update that
   * needs a newer shell brings it as a shell layer, which the updater stages
   * beside it on an App that can replace itself. Elsewhere (Linux, a
   * read-only App) the stable release's installer is offered instead, if that
   * release carries the channel's code or newer.
   */
  async resolveChannel(chName = this.persisted.updateChannel, generation = this.channelGeneration) {
    const channel = await readChannel(this.fetchImpl, this.updateSourceKeys, chName);
    if (generation !== this.channelGeneration || this.disposed) return null;
    const seenSeq = this.persisted.channelSequences?.[chName] ?? this.persisted.channelSequence ?? 0;
    if (!channel) {
      const kept = this.persisted.release;
      if (kept && this.prepared && this.prepared.key === releaseKey(kept)) {
        return { release: kept, status: "available", needsNewShell: null };
      }
      return { release: kept && { ...kept, status: "up-to-date" }, status: "up-to-date", needsNewShell: null };
    }
    if (channel.sequence < seenSeq) {
      const kept = this.persisted.release;
      return { release: kept && { ...kept, status: "up-to-date" }, status: "up-to-date", needsNewShell: null };
    }
    this.persisted.channelSequences = {
      ...(this.persisted.channelSequences || { stable: 0, preview: 0 }),
      [chName]: channel.sequence,
    };
    this.persisted.channelSequence = channel.sequence;
    const running = this.runningBuild();
    let release = channelRelease(channel, running, this.currentVersion);
    const previous = this.persisted.release;
    if (previous?.channel === CHANNEL_TAG && previous.applied && previous.sequence === channel.sequence) {
      if (!previous.appliedVersion || !Array.isArray(running?.versions) || running.versions.includes(previous.appliedVersion)) {
        release = { ...release, applied: true, appliedVersion: previous.appliedVersion, status: "up-to-date" };
      } else {
        // Its checks went on after the switch and went back: it is an update again, for a click.
        this.persisted.returned = releaseKey(release);
      }
    }
    // The shell is compared by its own layer: a newer one is an update even
    // when this App already runs the channel's code.
    const shellVersion = shellLayerVersion(channel, this.platform, this.arch);
    const swap = this.swapsShell();
    if (release.status !== "available" && shellVersion && swap?.isNewer(shellVersion)) {
      release = { ...release, applied: undefined, status: "available" };
    }
    if (
      release.status !== "available" || shellFits(running, channel.shell_compat)
      || (swap && hasShellLayer(channel, this.platform, this.arch))
    ) {
      return { release, status: release.status, needsNewShell: null };
    }
    const needsNewShell = text("This update needs a newer OpenProgram App.", "此更新需要更新版本的 OpenProgram App。");
    let stable = null;
    try {
      stable = await this.resolveStable();
    } catch (error) {
      if (!(error instanceof DesktopAssetNotPublished)) throw error;
    }
    if (generation !== this.channelGeneration || this.disposed) return null;
    if (stable?.release.asset && compareVersions(stable.release.latestVersion, channel.version) >= 0) {
      this.source = stable.source;
      return { release: { ...stable.release, status: "available" }, status: "available", needsNewShell };
    }
    return { release, status: NOT_PUBLISHED, needsNewShell };
  }

  async runCheck(now, generation = this.channelGeneration, channel = this.persisted.updateChannel) {
    try {
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      this.persisted.lastAttemptAt = now;
      if (this.readCurrentVersion) this.currentVersion = this.readCurrentVersion() || this.currentVersion;
      if (!this.prepared) {
        this.publish({
          status: "checking", currentVersion: this.currentVersion, error: null, errorKind: null, needsNewShell: null,
        });
      }
      await this.persistAsync();
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      let resolved;
      if (this.readRunningBuild) {
        resolved = await this.resolveChannel(channel, generation);
      } else {
        const { source, release } = await this.resolveStable();
        if (generation !== this.channelGeneration || this.disposed) return this.getState();
        this.source = source;
        resolved = { release, status: release.status, needsNewShell: null };
      }
      if (!resolved || generation !== this.channelGeneration || this.disposed) return this.getState();
      const { release } = resolved;
      // Where this version cannot take the release itself, the shell's full update may.
      const offer = resolved.status !== "up-to-date" && (resolved.needsNewShell || !this.takesVersion())
        ? await this.fullUpdateAvailable() : null;
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      this.fullUpdateOffer = offer;
      this.persisted.lastSuccessAt = now;
      this.persisted.release = release;
      await this.persistAsync();
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      const stillReady = Boolean(
        this.prepared
        && release
        && (resolved.status === "available" || this.prepared.kind !== "version")
        && this.prepared.key === releaseKey(release),
      );
      if (!stillReady) {
        this.prepared = null;
        this.clearScheduledInstall({ publish: false });
      }
      const shown = stillReady ? "ready" : this.fullUpdateOffer && resolved.status === NOT_PUBLISHED ? "available" : resolved.status;
      this.publish({
        status: shown,
        readyVersion: stillReady ? this.prepared.version : null,
        ...this.restartState(stillReady ? this.restartOf(this.prepared) : "app"),
        scheduledInstall: stillReady ? this.isScheduledInstallActive() : false,
        checkedAt: now,
        release: publicRelease(release),
        needsNewShell: resolved.needsNewShell,
        error: null,
        errorKind: null,
      });
      this.goOnByItself();
    } catch (error) {
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      const keptPrepared = Boolean(
        this.prepared && this.persisted.release && this.prepared.key === releaseKey(this.persisted.release),
      );
      if (error instanceof DesktopAssetNotPublished) {
        if (keptPrepared) return this.getState();
        this.persisted.release = null;
        await this.persistAsync().catch(() => { /* state remains in memory */ });
        if (generation !== this.channelGeneration || this.disposed) return this.getState();
        this.publish({ status: NOT_PUBLISHED, checkedAt: now, release: null, error: null, errorKind: null });
        return this.getState();
      }
      await this.persistAsync().catch(() => { /* state remains in memory */ });
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      if (keptPrepared) {
        this.publish({ status: "ready", readyVersion: this.prepared.version });
        return this.getState();
      }
      this.publish({ status: "error", ...updateErrorFields(error, "check") });
    }
    return this.getState();
  }

  /**
   * The shell swap, unless the updater said this App cannot swap its shell (a
   * locally signed or read-only App): then a new shell is the installer, as
   * before, until the App changes.
   */
  swapsShell() {
    const verdict = this.persisted.shellSwap;
    if (!this.shellSwap) return null;
    return verdict && verdict.app === this.shellSwap.id && verdict.value === false ? null : this.shellSwap;
  }

  /** Keep the updater's answer about the shell swap, from any of its reports. */
  noteShellSwap(outcome) {
    if (!this.shellSwap || typeof outcome?.shell_swap !== "boolean") return;
    const verdict = { app: this.shellSwap.id, value: outcome.shell_swap };
    const known = this.persisted.shellSwap;
    if (known && known.app === verdict.app && known.value === verdict.value) return;
    this.persisted.shellSwap = verdict;
    try { this.persist(); } catch (_error) { /* kept in memory */ }
  }

  /**
   * The prepared state: Restart to update applies ``release`` (swapping in a
   * staged App shell first). ``versionId`` is the sealed version the updater
   * built and tried: its own updater does the switch to it.
   */
  markPrepared(release, result = null) {
    const versionId = result?.version;
    this.setPrepared({
      version: release.latestVersion, key: releaseKey(release), kind: "version",
      versionId: typeof versionId === "string" && versionId ? versionId : null, impact: readImpact(result?.impact),
    });
    return this.getState();
  }

  /** The update is ready: say so, unless it installs itself without anyone having to know. */
  setPrepared(prepared) {
    this.prepared = prepared;
    const asked = this.scheduledInstallKey === prepared.key;
    this.publish({
      status: "ready",
      readyVersion: prepared.version,
      ...this.restartState(this.restartOf(prepared)),
      quiet: !asked && this.installsByItself(prepared),
      progress: null,
      updateKind: null,
    });
    if (asked) this.evaluateScheduledInstall();
    else this.goOnByItself();
  }

  /** Whether this App's update is a version it prepares and then switches to. */
  takesVersion() {
    return Boolean(this.versionStore && this.applyVersionUpdate && this.prepareVersionUpdate
      && !this.publicState.needsNewShell);
  }

  /** `quiet`: a check started it, not a person; a failure is then kept for the next click, not shown. */
  async download({ quiet = false } = {}) {
    if (this.disposed) throw new Error("update service is closed");
    if (!quiet && this.downloadQuiet && this.downloadPromise) {
      // Someone asked for what is already under way: from here on it is shown.
      this.downloadQuiet = false;
      this.publish({ quiet: false });
    }
    if (this.downloadPromise && this.downloadGeneration === this.channelGeneration) {
      return this.downloadPromise;
    }
    while (this.downloadPromise) {
      await this.downloadPromise.catch(() => {});
      if (this.disposed) throw new Error("update service is closed");
      if (this.downloadPromise && this.downloadGeneration === this.channelGeneration) {
        return this.downloadPromise;
      }
    }
    const generation = this.channelGeneration;
    const channel = this.persisted.updateChannel;
    const release = this.persisted.release;
    if (!release || release.status !== "available") {
      throw new Error("no verified Desktop update is available");
    }
    const takesVersion = this.versionStore && this.applyVersionUpdate && !this.publicState.needsNewShell;
    if (!takesVersion && !release.asset && !this.fullUpdateOffer) {
      this.publish({ status: NOT_PUBLISHED, error: null, errorKind: null });
      return this.getState();
    }
    this.downloadQuiet = quiet;
    this.publish({ quiet });
    const abortController = new AbortController();
    this.downloadGeneration = generation;
    this.downloadAbortController = abortController;
    const run = this.persisted.returned === releaseKey(release) && this.fullUpdate
      ? this.runReturnedUpdate(release, generation, takesVersion, channel, abortController.signal)
      : takesVersion ? (this.prepareVersionUpdate
        ? this.runVersionPrepare(release, generation, channel, abortController.signal)
        : this.runVersionUpdate(release, generation, channel, abortController.signal))
      : this.runAppUpdate(release, generation, abortController.signal);
    const promise = run
      .finally(() => {
        if (this.downloadPromise === promise) this.downloadPromise = null;
        if (this.downloadAbortController === abortController) this.downloadAbortController = null;
        if (generation !== this.channelGeneration || this.disposed) return;
        this.settleQuietDownload(releaseKey(release));
        this.evaluateScheduledInstall();
        this.goOnByItself();
      });
    this.downloadPromise = promise;
    return promise;
  }

  /**
   * A release this version's updater switched to and went back from: the
   * shell's route first, whose updater is the release's own. Going back again
   * leaves the same choice, never a dead end.
   */
  async runReturnedUpdate(release, generation, takesVersion, channel, signal) {
    if (await this.runFullUpdate(release, generation)) return this.getState();
    if (generation !== this.channelGeneration || this.disposed) return this.getState();
    return takesVersion && this.prepareVersionUpdate
      ? this.runVersionPrepare(release, generation, channel, signal)
      : this.runAppUpdate(release, generation, signal);
  }

  /** A download nobody asked for ended: one that failed is offered as before, and not tried by itself again. */
  settleQuietDownload(key) {
    const quiet = this.downloadQuiet;
    this.downloadQuiet = false;
    if (!quiet || this.publicState.status !== "error") return;
    // Without a connection there was nothing wrong with the release: the next check tries again.
    if (this.publicState.errorKind !== "network") {
      this.persisted.unprepared = key;
      try { this.persist(); } catch (_error) { /* kept in memory */ }
    }
    this.publish({ status: "available", quiet: false, error: null, errorKind: null, errorActivity: null });
  }

  makeVersionProgressReporter(generation = this.channelGeneration) {
    let lastAt = 0;
    let lastPhase = null;
    return (event) => {
      if (generation !== this.channelGeneration || this.disposed) return;
      if (!event || typeof event !== "object") return;
      const phase = typeof event.phase === "string" ? event.phase : "downloading";
      const total = Number.isFinite(event.total) && event.total > 0 ? Math.trunc(event.total) : 0;
      const rawDownloaded = Number.isFinite(event.downloaded) && event.downloaded > 0 ? Math.trunc(event.downloaded) : 0;
      const downloaded = total > 0 ? Math.min(rawDownloaded, total) : rawDownloaded;
      const now = this.now();
      const phaseChanged = phase !== lastPhase;
      const finished = total > 0 && downloaded >= total;
      if (!phaseChanged && !finished && now - lastAt < 200) return;
      lastAt = now;
      lastPhase = phase;
      this.publish({ progress: { downloaded, total, phase } });
    };
  }

  /**
   * A version-store install updates through its own fetcher. The App's file is
   * offered only when that says the installed shell cannot host the release.
   */
  async runVersionUpdate(release, generation = this.channelGeneration, activeChannel = this.persisted.updateChannel, signal = null) {
    this.publish({
      status: "downloading",
      progress: { downloaded: 0, total: 0, phase: "checking" },
      updateKind: "version",
      error: null,
      errorKind: null,
    });
    try {
      const outcome = await this.applyVersionUpdate(activeChannel, {
        onProgress: this.makeVersionProgressReporter(generation),
        signal,
      });
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      this.noteShellSwap(outcome);
      if (waitingFor(outcome, WAITING_FOR_SHELL)) return this.needNewShell(release, outcome, generation);
      if (!outcome.ok) throw new Error(outcome.detail || text("The update could not be applied.", "无法应用此更新。"));
      // The code needs the new App staged beside this one: it runs after Restart to update.
      if (outcome.prepared === true) return this.markPrepared(release, outcome.result);
      this.settleVersionOutcome(release, outcome);
      this.clearScheduledInstall({ publish: true });
    } catch (error) {
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      if (await this.runFullUpdate(release, generation)) return this.getState();
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      this.clearScheduledInstall({ publish: false });
      this.publish({ status: "error", progress: null, updateKind: null, ...updateErrorFields(error, "update") });
    }
    return this.getState();
  }

  /**
   * Download, build and try the version-store update without switching to it;
   * "ready" then offers Restart to update.
   */
  async runVersionPrepare(release, generation = this.channelGeneration, activeChannel = this.persisted.updateChannel, signal = null) {
    this.publish({
      status: "downloading",
      progress: { downloaded: 0, total: 0, phase: "checking" },
      updateKind: "version",
      error: null,
      errorKind: null,
    });
    let lastProgress = { downloaded: 0, total: 0 };
    const reportProgress = this.makeVersionProgressReporter(generation);
    const onProgress = (event) => {
      if (generation !== this.channelGeneration || this.disposed) return;
      if (event && typeof event === "object" && Number.isFinite(event.total) && event.total > 0) {
        lastProgress = {
          downloaded: Number.isFinite(event.downloaded) && event.downloaded > 0
            ? Math.min(Math.trunc(event.downloaded), Math.trunc(event.total))
            : lastProgress.downloaded,
          total: Math.trunc(event.total),
        };
      }
      reportProgress(event);
    };
    try {
      for (let attempt = 0; attempt < VERSION_PREPARE_RESUME_ATTEMPTS; attempt += 1) {
        try {
          if (signal?.aborted) return this.getState();
          const outcome = await this.prepareVersionUpdate(activeChannel, { onProgress, signal });
          if (generation !== this.channelGeneration || this.disposed) return this.getState();
          this.noteShellSwap(outcome);
          if (waitingFor(outcome, WAITING_FOR_SHELL)) return this.needNewShell(release, outcome, generation);
          if (!outcome.ok) throw new Error(outcome.detail || text("The update could not be prepared.", "无法准备此更新。"));
          if (outcome.prepared === true) return this.markPrepared(release, outcome.result);
          // Nothing to prepare: already running it, or this computer's runtime is not published yet.
          this.settleVersionOutcome(release, outcome);
          this.clearScheduledInstall({ publish: true });
          return this.getState();
        } catch (error) {
          if (generation !== this.channelGeneration || this.disposed || signal?.aborted) return this.getState();
          const message = error instanceof Error ? error.message : String(error);
          const retryable = Boolean(error?.transient || looksLikeNetworkError(message));
          const hasNext = attempt + 1 < VERSION_PREPARE_RESUME_ATTEMPTS && generation === this.channelGeneration;
          if (!retryable || !hasNext) throw error;
          this.publish({
            progress: {
              downloaded: lastProgress.downloaded,
              total: lastProgress.total,
              phase: "retrying",
            },
          });
          const delay = Math.min(this.versionPrepareRetryDelayMs * (2 ** attempt), VERSION_PREPARE_RETRY_LIMIT_MS);
          if (delay > 0) {
            await new Promise((resolve) => {
              let timer;
              const finish = () => {
                clearTimeout(timer);
                signal?.removeEventListener("abort", finish);
                resolve();
              };
              timer = setTimeout(finish, delay);
              if (signal?.aborted) { finish(); return; }
              signal?.addEventListener("abort", finish, { once: true });
            });
          }
          if (generation !== this.channelGeneration || this.disposed || signal?.aborted) return this.getState();
        }
      }
    } catch (error) {
      if (generation !== this.channelGeneration || this.disposed || signal?.aborted) return this.getState();
      if (await this.runFullUpdate(release, generation)) return this.getState();
      if (generation !== this.channelGeneration || this.disposed) return this.getState();
      this.clearScheduledInstall({ publish: false });
      this.publish({ status: "error", progress: null, updateKind: null, ...updateErrorFields(error, "download") });
    }
    return this.getState();
  }

  /**
   * The release needs a newer App than this one. The shell's full update
   * brings it in place where it can; otherwise the installer is offered.
   */
  async needNewShell(release, outcome, generation = this.channelGeneration) {
    const needsNewShell = outcome.detail || text("This update needs a newer OpenProgram App.", "此更新需要更新版本的 OpenProgram App。");
    this.publish({ needsNewShell });
    if (await this.runFullUpdate(release, generation)) return this.getState();
    if (generation !== this.channelGeneration || this.disposed) return this.getState();
    if (this.fullUpdate?.canReplace?.() && this.fullUpdateError) {
      this.clearScheduledInstall({ publish: false });
      this.publish({
        status: "error", progress: null, updateKind: null, needsNewShell,
        ...updateErrorFields(this.fullUpdateError, "download"),
      });
      return this.getState();
    }
    if (this.takesPackage(release)) return this.runPackageDownload(release, generation, this.downloadAbortController?.signal);
    if (!this.fullUpdate?.canReplace?.() && !release.asset) {
      try {
        const stable = await this.resolveStable();
        if (generation !== this.channelGeneration || this.disposed) return this.getState();
        const minimumVersion = release.version || release.latestVersion;
        if (
          stable?.release?.asset
          && (!PLAIN_VERSION_RE.test(String(minimumVersion || ""))
            || compareVersions(stable.release.latestVersion, minimumVersion) >= 0)
        ) {
          this.source = stable.source;
          const updated = { ...stable.release, status: "available" };
          this.persisted.release = updated;
          this.persist();
          if (this.takesPackage(updated)) return this.runPackageDownload(updated, generation, this.downloadAbortController?.signal);
          this.publish({
            status: "available", release: publicRelease(updated), progress: null, updateKind: null, needsNewShell,
          });
          return this.getState();
        }
        this.publish({ status: NOT_PUBLISHED, progress: null, updateKind: null, needsNewShell });
        return this.getState();
      } catch (error) {
        if (generation !== this.channelGeneration || this.disposed) return this.getState();
        if (error instanceof DesktopAssetNotPublished) {
          this.publish({ status: NOT_PUBLISHED, progress: null, updateKind: null, needsNewShell });
          return this.getState();
        }
        this.publish({
          status: "error", progress: null, updateKind: null, needsNewShell, ...updateErrorFields(error, "check"),
        });
        return this.getState();
      }
    }
    this.publish({ status: release.asset ? "available" : NOT_PUBLISHED, progress: null, updateKind: null, needsNewShell });
    return this.getState();
  }

  /** The shell's full update's offer, or null where there is none or it can't be read. */
  async fullUpdateAvailable() {
    if (!this.fullUpdate) return null;
    try {
      const offer = this.fullUpdate.ready() || await this.fullUpdate.available();
      return offer && typeof offer.version === "string" ? offer : null;
    } catch (_error) {
      return null;
    }
  }

  /**
   * Download the complete newer App through the shell, for Restart to update
   * to put in place. The way an update still arrives when this version's own
   * updater fails or the release needs a newer App. Returns null, with
   * nothing changed, when there is no newer App this one can put in place.
   */
  async runFullUpdate(release, generation = this.channelGeneration) {
    this.fullUpdateError = null;
    let offer = null;
    if (this.fullUpdate) {
      try {
        const candidate = this.fullUpdate.ready() || await this.fullUpdate.available();
        offer = candidate && typeof candidate.version === "string" ? candidate : null;
      } catch (error) {
        this.fullUpdateError = error;
        return null;
      }
    }
    if (generation !== this.channelGeneration || this.disposed) return null;
    if (offer && release?.latestVersion && !this.publicState.needsNewShell) {
      try {
        if (compareVersions(offer.version, String(release.latestVersion)) < 0) offer = null;
      } catch (_error) {
        offer = null;
      }
    }
    this.fullUpdateOffer = offer;
    if (!offer?.installsInPlace) return null;
    this.publish({
      status: "downloading",
      progress: { downloaded: 0, total: 0, phase: "checking" },
      updateKind: "app",
      error: null,
      errorKind: null,
      errorActivity: null,
    });
    try {
      let lastProgressAt = 0;
      let lastPhase = "checking";
      const ready = await this.fullUpdate.prepare((downloaded, total, phase) => {
        if (generation !== this.channelGeneration || this.disposed) return;
        const nextPhase = typeof phase === "string" ? phase : (total > 0 ? "downloading" : "staging_app");
        const now = this.now();
        const phaseChanged = nextPhase !== lastPhase;
        const finished = total > 0 && downloaded >= total;
        if (phaseChanged || finished || now - lastProgressAt >= 250) {
          lastProgressAt = now;
          lastPhase = nextPhase;
          this.publish({ progress: { downloaded, total, phase: nextPhase } });
        }
      }, { automatic: this.downloadQuiet || Boolean(this.scheduledInstallKey) });
      if (generation !== this.channelGeneration || this.disposed) return null;
      // Its trial did not pass here: it waits for a click, and the switch goes back by itself.
      if (ready.untested) this.clearScheduledInstall({ publish: true });
      this.setPrepared({ version: ready.version, key: releaseKey(release), kind: "app", untested: Boolean(ready.untested) });
      return this.getState();
    } catch (error) {
      if (generation !== this.channelGeneration || this.disposed) return null;
      // The caller reports its own failure.
      this.fullUpdateError = error;
      this.publish({ progress: null, updateKind: null });
      return null;
    }
  }

  /**
   * An update this version does not take itself: the shell puts the new App
   * in place from its layer, fetching only what this App lacks. A complete
   * installer is downloaded only for an App that can't replace itself. A .deb
   * goes in from here after the system asked for the password; any other is
   * saved and opened.
   */
  async runAppUpdate(release, generation = this.channelGeneration, signal = null) {
    if (await this.runFullUpdate(release, generation)) return this.getState();
    if (generation !== this.channelGeneration || this.disposed) return this.getState();
    this.clearScheduledInstall({ publish: false });
    if (this.fullUpdate?.canReplace?.()) {
      if (this.fullUpdateError) {
        this.publish({ status: "error", progress: null, updateKind: null, ...updateErrorFields(this.fullUpdateError, "download") });
      } else {
        this.publish({ status: NOT_PUBLISHED, error: null, errorKind: null });
      }
      return this.getState();
    }
    if (!release.asset) {
      this.publish({ status: NOT_PUBLISHED, error: null, errorKind: null });
      return this.getState();
    }
    return this.takesPackage(release)
      ? this.runPackageDownload(release, generation, signal)
      : this.runDownload(release, generation, signal);
  }

  /**
   * The state after the updater took, held or passed over ``release``. Waiting
   * for this computer's runtime is no error: it shows as current, and the next
   * check looks again.
   */
  settleVersionOutcome(release, outcome) {
    const waiting = waitingFor(outcome, WAITING_FOR_RUNTIME);
    const channel = release.channel === CHANNEL_TAG;
    const kept = waiting || channel ? this.currentVersion : release.latestVersion;
    this.currentVersion = (this.readCurrentVersion && this.readCurrentVersion()) || kept;
    const held = outcome.applied === true || waitingFor(outcome, "up_to_date");
    const updated = channel
      ? { ...release, ...(held && !waiting ? { applied: true, appliedVersion: outcome.result?.version || null } : {}), currentVersion: this.currentVersion, status: "up-to-date" }
      : {
        ...release,
        currentVersion: this.currentVersion,
        status: !waiting && compareVersions(release.latestVersion, this.currentVersion) > 0 ? "available" : "up-to-date",
      };
    this.persisted.release = updated;
    this.persist();
    this.publish({
      status: updated.status, currentVersion: this.currentVersion, release: publicRelease(updated),
      updateKind: null, needsNewShell: null,
    });
  }

  /**
   * Switch to the prepared version, then start the App again on it. With a
   * newer App shell staged, the App is swapped first: it quits, the swap
   * script puts the new App in place and opens it, and the new App switches
   * to the version as it starts (resumeAfterShellSwap), so the new code first
   * runs under the shell it was tried with. The updater returns as soon as
   * the new version's worker answers; its checks go on in the background, so
   * the App starts again on it within seconds.
   */
  async installVersion(release) {
    this.clearScheduledInstall({ publish: false });
    this.publish({ status: "installing", error: null, errorKind: null });
    const staged = this.shellSwap?.staged() || null;
    const targetVersionId = this.prepared?.versionId || null;
    let needsRelaunch = this.restartOf(this.prepared) === "app";
    if (needsRelaunch) {
      try {
        await this.pictureWindow();
      } catch (_error) {
        // Without a picture the App still starts again.
      }
    }
    if (staged) {
      let failure;
      try {
        failure = await this.shellSwap.install(staged, releaseKey(release));
      } catch (error) {
        failure = error instanceof Error ? error.message : String(error);
      }
      if (failure) {
        this.prepared = null;
        if (await this.runFullUpdate(release)) return this.getState();
        this.publish({
          status: "error",
          readyVersion: null,
          ...this.restartState("app"),
          errorKind: "failed",
          errorActivity: "install",
          error: errorDescription(failure, "install").error,
        });
      }
      return this.getState();
    }
    let failure = null;
    let switched = true;
    try {
      // The switch runs the new version's own updater, so a fix to how an
      // update is switched to reaches the very update that brings it.
      const outcome = await this.applyVersionUpdate(this.persisted.updateChannel, {
        versionId: targetVersionId,
        applyHeld: true,
        onProgress: this.makeVersionProgressReporter(),
      });
      this.noteShellSwap(outcome);
      // A new App was staged only now (the one prepared earlier went missing): Restart to update swaps it in.
      if (outcome.ok && outcome.prepared === true && outcome.applied === false) {
        return this.markPrepared(release, outcome.result?.version);
      }
      if (!outcome.ok) failure = outcome.detail || text("The update could not be applied.", "无法应用此更新。");
      else if (outcome.applied === false) failure = outcome.detail || text("The prepared update was not applied.", "已准备好的更新未能应用。");
      else {
        // Up to date: a swap brought only a new App shell, which is running already.
        switched = !waitingFor(outcome, "up_to_date");
        // What the switch itself found to be different decides, not what the trial saw earlier.
        if (outcome.result?.impact && this.onHotSwitch) needsRelaunch = readImpact(outcome.result.impact).restart === "app";
        this.settleVersionOutcome(release, { ...outcome, applied: true });
      }
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    }
    this.prepared = null;
    if (failure) {
      if (await this.runFullUpdate(release)) return this.getState();
      this.publish({
        status: "error",
        readyVersion: null,
        ...this.restartState("app"),
        errorKind: "failed",
        errorActivity: "install",
        error: errorDescription(failure, "install").error,
      });
      return this.getState();
    }
    this.publish({ readyVersion: null, quiet: false, ...this.restartState("app") });
    if (switched) {
      if (needsRelaunch) {
        this.relaunchApp();
      } else {
        try {
          await this.onHotSwitch();
        } catch (_error) {
          // The worker already switched, and its pages change over by themselves.
        } finally {
          this.syncCurrentVersion();
        }
      }
    }
    return this.getState();
  }

  /**
   * Once at start: after a swap to a new App shell, switch to the version
   * prepared with it. The marker names the prepared update; one that no
   * longer matches the verified release is dropped.
   */
  async resumeAfterShellSwap() {
    if (this.disposed) return this.getState();
    if (this.installPromise) return this.installPromise;
    const key = this.shellSwap?.takeActivation() || null;
    const release = this.persisted.release;
    if (!key || !release || key !== releaseKey(release) || release.status !== "available") return this.getState();
    const prepared = this.readPreparedUpdate?.(release);
    this.prepared = {
      version: release.latestVersion,
      key,
      kind: "version",
      versionId: prepared?.kind === "version" ? prepared.versionId || null : null,
    };
    const run = this.installVersion(release);
    this.installPromise = Promise.resolve(run).finally(() => { this.installPromise = null; });
    return this.installPromise;
  }

  /** Restart to update: switch to the prepared version, swapping in a staged App shell first. */
  async install() {
    if (this.disposed) throw new Error("update service is closed");
    if (this.installPromise) return this.installPromise;
    const release = this.persisted.release;
    if (!this.prepared || !release || this.prepared.key !== releaseKey(release)) {
      throw new Error("no prepared update is ready to install");
    }
    const run = { app: () => this.installApp(), package: () => this.installPrepared(release), version: () => this.installVersion(release) }[
      this.prepared.kind]();
    this.installPromise = Promise.resolve(run).finally(() => { this.installPromise = null; });
    return this.installPromise;
  }

  /** Restart to update with a complete App the shell downloaded: it quits, and the new App opens in its place. */
  async installApp() {
    this.clearScheduledInstall({ publish: false });
    this.publish({ status: "installing", error: null, errorKind: null });
    let failure;
    try {
      failure = await this.fullUpdate.apply();
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error);
    }
    if (failure) {
      this.prepared = null;
      this.publish({ status: "error", readyVersion: null, errorKind: "failed", errorActivity: "install", error: failure });
    }
    return this.getState();
  }

  /**
   * At start: installers an earlier version downloaded, and packages of a
   * release that is no longer offered. Where packages install from here, the
   * one of the offered release stays; its download finds it again.
   */
  async removeOldPackages() {
    if (this.installPackage && this.persisted.release?.status === "available") return;
    for (const name of await fs.promises.readdir(this.packageDirectory).catch(() => [])) {
      await fs.promises.rm(path.join(this.packageDirectory, name), { force: true }).catch(() => {});
    }
  }

  /** A .deb, kept beside the App's settings until Restart to update installs it. */
  async runPackageDownload(release, generation, signal) {
    const file = path.join(this.packageDirectory, release.asset.name);
    for (const name of await fs.promises.readdir(this.packageDirectory).catch(() => [])) {
      if (!name.startsWith(release.asset.name)) await fs.promises.rm(path.join(this.packageDirectory, name), { force: true });
    }
    await fs.promises.mkdir(this.packageDirectory, { recursive: true });
    const kept = await fileMatches(file, release.asset);
    if (!kept && !await this.fetchInstaller(release, file, generation, signal)) return this.getState();
    if (generation !== this.channelGeneration || this.disposed) return this.getState();
    this.setPrepared({ version: release.latestVersion, key: releaseKey(release), kind: "package", file });
    return this.getState();
  }

  async installPrepared(release) {
    const { file } = this.prepared;
    this.clearScheduledInstall({ publish: false });
    this.publish({ status: "installing", progress: null, error: null, errorKind: null, errorActivity: null });
    const failure = await fileMatches(file, release.asset)
      ? await this.installPackage(file).catch((error) => error.message)
      : text("The downloaded update changed on disk. Download it again.", "下载的更新文件在磁盘上已被更改，请重新下载。");
    if (failure) {
      this.prepared = null;
      this.publish({ status: "error", readyVersion: null, errorKind: "failed", errorActivity: "install", error: failure });
      return this.getState();
    }
    await fs.promises.rm(file, { force: true }).catch(() => {});
    try {
      await this.pictureWindow();
    } catch (_error) { /* The new App opens without the picture. */ }
    this.relaunchApp();
    return this.getState();
  }

  async runDownload(release, generation = this.channelGeneration, signal = null) {
    const targetPath = await this.chooseSavePath(release.asset.name);
    if (!targetPath || generation !== this.channelGeneration || this.disposed) return this.getState();
    if (!await this.fetchInstaller(release, targetPath, generation, signal)) return this.getState();
    try {
      const openError = await this.openPath(targetPath);
      if (openError) throw new Error(openError);
      if (generation === this.channelGeneration && !this.disposed) {
        this.publish({ status: "downloaded", progress: null, updateKind: null });
      }
    } catch (error) {
      if (generation === this.channelGeneration && !this.disposed) {
        this.publish({ status: "error", progress: null, updateKind: null, ...updateErrorFields(error, "download") });
      }
    }
    return this.getState();
  }

  /** Download and check one installer file; whether it is there now. */
  async fetchInstaller(release, targetPath, generation, signal) {
    this.publish({
      status: "downloading",
      progress: { downloaded: 0, total: release.asset.bytes },
      updateKind: "app",
      error: null,
      errorKind: null,
    });
    try {
      let lastProgressAt = 0;
      await downloadVerified(this.fetchImpl, release.asset, targetPath, (downloaded, total) => {
        if (generation !== this.channelGeneration || this.disposed) return;
        const now = Date.now();
        if (downloaded === total || now - lastProgressAt >= 250) {
          lastProgressAt = now;
          this.publish({ progress: { downloaded, total } });
        }
      }, { allowedHosts: this.source.allowedHosts, signal });
      if (generation !== this.channelGeneration || this.disposed) return false;
      try {
        await this.verifyArtifact(targetPath, release.asset);
      } catch (error) {
        await fs.promises.unlink(targetPath).catch(() => {});
        throw error;
      }
      return generation === this.channelGeneration && !this.disposed;
    } catch (error) {
      if (generation === this.channelGeneration && !this.disposed) {
        this.publish({ status: "error", progress: null, updateKind: null, ...updateErrorFields(error, "download") });
      }
      return false;
    }
  }
}

module.exports = {
  ALLOWED_HOSTS,
  DesktopUpdateService,
  hasShellLayer,
  shellLayerVersion,
  LATEST_URL,
  compareVersions,
  desktopAssetNames,
  desktopAssetSpec,
  desktopUpdateFetch,
  downloadVerified,
  normalizePersistedState,
  parseUpgradeOutcome,
  readChannel,
  readStateFile,
  readJsonLimited,
  readUpdateSource,
  requestWithRedirects,
  resolveDesktopRelease,
  saveStateFileAtomic,
  validateUpdateUrl,
  writeAll,
};
