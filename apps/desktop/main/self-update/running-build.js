"use strict";

// What a version-store App runs, for the channel check in update-service.js:
// the channel sequence it was built from and its shell compatibility.
const fs = require("node:fs");
const path = require("node:path");

const ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const COMMIT_RE = /^[0-9a-f]{40}$/;
const MAX_ANCESTORS = 64;
const BUILD_CACHE_MAX = 64;

const releaseCache = new Map();
const buildCache = new Map();

function clearRunningBuildCache() {
  releaseCache.clear();
  buildCache.clear();
}

function versionJsonStamp(root, id) {
  try {
    const st = fs.statSync(path.join(root, "versions", id, "version.json"), { bigint: true });
    return `${st.ino}:${st.size}:${st.mtimeNs}`;
  } catch {
    return "missing";
  }
}

/** The version `current` names, read only; null when the pointer cannot be read. */
function pointedVersion(root) {
  try {
    const match = /^version=(.*)$/m.exec(fs.readFileSync(path.join(root, "current"), "ascii"));
    const id = match?.[1]?.trim();
    return id && ID.test(id) ? id : null;
  } catch {
    return null;
  }
}

function readVersion(root, id) {
  try {
    const value = JSON.parse(fs.readFileSync(path.join(root, "versions", id, "version.json"), "utf8"));
    return value && value.id === id ? value : null;
  } catch {
    return null;
  }
}

/**
 * `fallbackId` is the version this main process was loaded from, used when
 * the pointer cannot be read. `shellCompat` is the shell's { min, max }, or
 * null from a shell that does not say it.
 */
function readRunningBuild(root, fallbackId, shellCompat = null) {
  if (!root) return null;
  const start = pointedVersion(root) || fallbackId;
  if (!start || !ID.test(start)) return null;
  const range = shellCompat && Number.isInteger(shellCompat.min) && Number.isInteger(shellCompat.max)
    ? { min: shellCompat.min, max: shellCompat.max }
    : null;
  const compatKey = range ? `${range.min}:${range.max}` : "";
  const cacheKey = `${root}\0${start}\0${versionJsonStamp(root, start)}\0${compatKey}`;
  const cached = buildCache.get(cacheKey);
  if (cached) {
    return {
      ...cached,
      commits: [...cached.commits],
      versions: [...cached.versions],
      shellCompat: cached.shellCompat ? { ...cached.shellCompat } : null,
    };
  }
  const running = readVersion(root, start);
  if (!running) return null;
  // The sequence and commits up the ancestor chain built from a release or channel;
  // DMG-seeded builds carry their release commit without an official sequence.
  let sequence = null;
  const commits = [];
  const seen = new Set();
  const seenCommits = new Set();
  const addCommit = (sha) => {
    if (typeof sha === "string" && COMMIT_RE.test(sha) && !seenCommits.has(sha)) {
      seenCommits.add(sha);
      commits.push(sha);
    }
  };
  for (let id = start, count = 0; id && ID.test(id) && !seen.has(id) && count < MAX_ANCESTORS; count += 1) {
    seen.add(id);
    const manifest = id === start ? running : readVersion(root, id);
    if (!manifest) break;
    addCommit(manifest.commit);
    addCommit(manifest.official?.commit);
    if (sequence === null && Number.isSafeInteger(manifest.official?.sequence)) {
      sequence = manifest.official.sequence;
    }
    id = typeof manifest.parent === "string" ? manifest.parent : null;
  }
  const result = {
    sequence,
    commit: typeof running.commit === "string" ? running.commit : null,
    commits,
    versions: [...seen],
    shell_compat: running.shell_compat,
    shellCompat: range,
  };
  if (buildCache.size >= BUILD_CACHE_MAX) {
    buildCache.delete(buildCache.keys().next().value);
  }
  buildCache.set(cacheKey, {
    ...result,
    commits: [...result.commits],
    shellCompat: result.shellCompat ? { ...result.shellCompat } : null,
  });
  return result;
}

/**
 * The release a version holds: its own OpenProgram Python package, the same
 * number its worker reports. A code-only update keeps the App shell, so the
 * shell's version says nothing about the code running in it. Null when the
 * package cannot be read.
 */
function versionRelease(root, id) {
  if (!root || !id || !ID.test(id)) return null;
  const cacheKey = `${root}\0${id}`;
  if (releaseCache.has(cacheKey)) return releaseCache.get(cacheKey);
  const venv = path.join(root, "versions", id, "venv");
  const sites = [path.join(venv, "Lib", "site-packages")];
  try {
    for (const name of fs.readdirSync(path.join(venv, "lib"))) {
      if (name.startsWith("python")) sites.push(path.join(venv, "lib", name, "site-packages"));
    }
  } catch {
    // A Windows venv has only Lib/.
  }
  for (const site of sites) {
    let entries;
    try {
      entries = fs.readdirSync(site);
    } catch {
      continue;
    }
    const info = entries.find((name) => /^openprogram-[^-]+\.dist-info$/.test(name));
    if (!info) continue;
    try {
      const metadata = fs.readFileSync(path.join(site, info, "METADATA"), "utf8");
      const version = /^Version:\s*(\S+)\s*$/m.exec(metadata)?.[1];
      if (version) {
        releaseCache.set(cacheKey, version);
        return version;
      }
    } catch {
      // Fall through to the next site directory.
    }
  }
  return null;
}

module.exports = { clearRunningBuildCache, pointedVersion, readRunningBuild, versionRelease };
