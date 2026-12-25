const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

const STORE_VERSION = 1;
const MAX_ENTRIES = 5000;

function emptyHistory() {
  return { version: STORE_VERSION, entries: [] };
}

function isWebUrl(value) {
  if (typeof value !== "string" || !value) return false;
  try {
    const { protocol } = new URL(value);
    return protocol === "http:" || protocol === "https:";
  } catch (_error) {
    return false;
  }
}

function normalizeEntry(value) {
  if (!value || typeof value !== "object" || !isWebUrl(value.url)) return null;
  const visitedAt = Number(value.visitedAt);
  return {
    url: value.url,
    title: typeof value.title === "string" ? value.title : "",
    faviconUrl: isWebUrl(value.faviconUrl) ? value.faviconUrl : "",
    visitedAt: Number.isFinite(visitedAt) ? visitedAt : Date.now(),
  };
}

function loadHistory(filePath) {
  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch (error) {
    if (error?.code !== "ENOENT" && !(error instanceof SyntaxError)) throw error;
    return emptyHistory();
  }
  if (parsed?.version !== STORE_VERSION || !Array.isArray(parsed.entries)) {
    return emptyHistory();
  }
  const entries = [];
  for (const raw of parsed.entries) {
    const entry = normalizeEntry(raw);
    if (entry) entries.push(entry);
  }
  return { version: STORE_VERSION, entries };
}

// Same durability shape as tab-transfer-store: write a temp file, fsync it,
// rename over the target. A torn write leaves the previous file intact.
// ponytail: no rollback-on-failure dance here — losing history is cosmetic,
// unlike a half-applied tab transfer.
function saveHistoryAtomic(filePath, value) {
  const directory = path.dirname(filePath);
  fs.mkdirSync(directory, { recursive: true });
  const bytes = Buffer.from(`${JSON.stringify(value)}\n`, "utf8");
  const tempPath = path.join(
    directory,
    `.${path.basename(filePath)}.${process.pid}.${crypto
      .randomBytes(8)
      .toString("hex")}.tmp`,
  );
  let fd = null;
  try {
    fd = fs.openSync(tempPath, "wx", 0o600);
    fs.writeFileSync(fd, bytes);
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = null;
    fs.renameSync(tempPath, filePath);
  } finally {
    if (fd !== null) {
      try {
        fs.closeSync(fd);
      } catch (_error) {
        /* already failing */
      }
    }
    try {
      fs.unlinkSync(tempPath);
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }
  remember(filePath, value);
  return value;
}

// Every navigation, in-page navigation, title and favicon of every tab
// records a visit, so the store lives in memory: it is read from disk once
// and written back asynchronously, at most once a second, off the main
// thread's way (fs.promises, same temp-fsync-rename shape). Before quitting
// the App writes what is still pending (flushHistorySync).
const WRITE_DELAY_MS = 1000;
const held = new Map();

function remember(filePath, store) {
  const entry = held.get(filePath);
  if (entry) entry.store = store;
  else held.set(filePath, { store, timer: null, writing: Promise.resolve(), dirty: false });
}

function currentStore(filePath) {
  let entry = held.get(filePath);
  if (!entry) {
    remember(filePath, loadHistory(filePath));
    entry = held.get(filePath);
  }
  return entry.store;
}

async function writeHistoryFile(filePath, value) {
  const directory = path.dirname(filePath);
  await fs.promises.mkdir(directory, { recursive: true });
  const bytes = Buffer.from(`${JSON.stringify(value)}\n`, "utf8");
  const tempPath = path.join(
    directory,
    `.${path.basename(filePath)}.${process.pid}.${crypto.randomBytes(8).toString("hex")}.tmp`,
  );
  let handle = null;
  try {
    handle = await fs.promises.open(tempPath, "wx", 0o600);
    await handle.writeFile(bytes);
    await handle.sync();
    await handle.close();
    handle = null;
    await fs.promises.rename(tempPath, filePath);
  } finally {
    if (handle) await handle.close().catch(() => {});
    await fs.promises.unlink(tempPath).catch(() => {});
  }
}

function changed(filePath, store) {
  remember(filePath, store);
  const entry = held.get(filePath);
  entry.dirty = true;
  if (entry.timer) return;
  entry.timer = setTimeout(() => {
    entry.timer = null;
    void flushHistory(filePath);
  }, WRITE_DELAY_MS);
  entry.timer.unref?.();
}

/** Write what is pending; resolves once it is on disk. */
function flushHistory(filePath) {
  const entry = held.get(filePath);
  if (!entry) return Promise.resolve();
  if (entry.timer) { clearTimeout(entry.timer); entry.timer = null; }
  entry.writing = entry.writing.then(async () => {
    if (!entry.dirty) return;
    entry.dirty = false;
    try {
      await writeHistoryFile(filePath, entry.store);
    } catch (_error) {
      /* history is cosmetic; the next change tries again */
    }
  });
  return entry.writing;
}

/** At quit only: the pending store, written before the process ends. */
function flushHistorySync() {
  for (const [filePath, entry] of held) {
    if (entry.timer) { clearTimeout(entry.timer); entry.timer = null; }
    if (!entry.dirty) continue;
    entry.dirty = false;
    try { saveHistoryAtomic(filePath, entry.store); } catch (_error) { /* cosmetic */ }
  }
}

/**
 * Append a visit, newest first. Re-visiting the URL that is already at the
 * head only refreshes its timestamp/title/favicon, so holding a page (which
 * fires title and favicon events after did-navigate) stays one row.
 */
function recordVisit(filePath, visit) {
  const entry = normalizeEntry(visit);
  if (!entry) return null;
  const store = currentStore(filePath);
  const head = store.entries[0];
  if (head && head.url === entry.url) {
    store.entries[0] = {
      ...head,
      title: entry.title || head.title,
      faviconUrl: entry.faviconUrl || head.faviconUrl,
      visitedAt: entry.visitedAt,
    };
  } else {
    store.entries.unshift(entry);
  }
  if (store.entries.length > MAX_ENTRIES) store.entries.length = MAX_ENTRIES;
  changed(filePath, store);
  return store.entries[0];
}

function listHistory(filePath, { limit = 200, query = "" } = {}) {
  const { entries } = currentStore(filePath);
  const needle = String(query || "").trim().toLowerCase();
  const matched = needle
    ? entries.filter(
        (entry) =>
          entry.url.toLowerCase().includes(needle) ||
          entry.title.toLowerCase().includes(needle),
      )
    : entries;
  const count = Number(limit);
  return matched.slice(0, Number.isFinite(count) && count > 0 ? count : 200);
}

function importHistoryEntries(filePath, values) {
  const store = currentStore(filePath);
  const existingKeys = new Set(
    store.entries.map((entry) => `${entry.url}\n${entry.visitedAt}`),
  );
  const byVisit = new Map(
    store.entries.map((entry) => [`${entry.url}\n${entry.visitedAt}`, entry]),
  );
  for (const raw of Array.isArray(values) ? values : []) {
    const entry = normalizeEntry(raw);
    if (!entry) continue;
    const key = `${entry.url}\n${entry.visitedAt}`;
    if (!byVisit.has(key)) byVisit.set(key, entry);
  }
  store.entries = [...byVisit.values()]
    .sort((a, b) => b.visitedAt - a.visitedAt)
    .slice(0, MAX_ENTRIES);
  changed(filePath, store);
  const imported = store.entries.reduce(
    (count, entry) => count + (existingKeys.has(`${entry.url}\n${entry.visitedAt}`) ? 0 : 1),
    0,
  );
  return { imported, total: store.entries.length };
}

function deleteHistoryEntry(filePath, url, visitedAt) {
  const store = currentStore(filePath);
  const before = store.entries.length;
  const stamp = Number(visitedAt);
  store.entries = store.entries.filter(
    (entry) =>
      entry.url !== url ||
      (Number.isFinite(stamp) && entry.visitedAt !== stamp),
  );
  if (store.entries.length === before) return false;
  changed(filePath, store);
  return true;
}

function clearHistory(filePath) {
  changed(filePath, emptyHistory());
  return true;
}

module.exports = {
  MAX_ENTRIES,
  loadHistory,
  saveHistoryAtomic,
  recordVisit,
  listHistory,
  importHistoryEntries,
  deleteHistoryEntry,
  clearHistory,
  flushHistory,
  flushHistorySync,
};

// Self-check: `node desktop/browsing-history-store.js`
// one language in this file: the titles of the check below
if (require.main === module) {
  const assert = require("node:assert");
  const os = require("node:os");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "op-history-"));
  const file = path.join(dir, "browsing-history.json");

  assert.deepStrictEqual(listHistory(file), [], "missing file reads empty");

  // Non-web URLs are rejected outright.
  assert.strictEqual(recordVisit(file, { url: "about:blank" }), null);
  assert.strictEqual(recordVisit(file, { url: "file:///etc/passwd" }), null);

  recordVisit(file, { url: "https://a.test/", title: "A", visitedAt: 1 });
  // Same URL at the head folds in, enriching rather than duplicating.
  recordVisit(file, {
    url: "https://a.test/",
    title: "A better",
    faviconUrl: "https://a.test/icon.png",
    visitedAt: 2,
  });
  let rows = listHistory(file);
  assert.strictEqual(rows.length, 1, "repeat head visit does not duplicate");
  assert.strictEqual(rows[0].title, "A better");
  assert.strictEqual(rows[0].faviconUrl, "https://a.test/icon.png");
  assert.strictEqual(rows[0].visitedAt, 2);

  // A different URL pushes to the front; returning to the old one is a new row.
  recordVisit(file, { url: "https://b.test/", title: "B", visitedAt: 3 });
  recordVisit(file, { url: "https://a.test/", title: "A", visitedAt: 4 });
  rows = listHistory(file);
  assert.deepStrictEqual(
    rows.map((row) => row.url),
    ["https://a.test/", "https://b.test/", "https://a.test/"],
    "newest first, revisits recorded",
  );

  assert.deepStrictEqual(
    listHistory(file, { query: "b.test" }).map((row) => row.url),
    ["https://b.test/"],
    "query matches url",
  );
  // Title search is case-insensitive.
  assert.deepStrictEqual(
    listHistory(file, { query: "A BETTER" }).map((row) => row.visitedAt),
    [2],
  );
  assert.strictEqual(listHistory(file, { limit: 1 }).length, 1);

  // Batch import preserves existing visits, deduplicates exact visits, and sorts.
  assert.deepStrictEqual(importHistoryEntries(file, [
    { url: "https://imported.test/", title: "Imported", visitedAt: 8 },
    { url: "https://imported.test/", title: "Duplicate", visitedAt: 8 },
    { url: "javascript:alert(1)", visitedAt: 9 },
  ]), { imported: 1, total: 4 });
  assert.deepStrictEqual(importHistoryEntries(file, [
    { url: "https://imported.test/", title: "Repeated import", visitedAt: 8 },
  ]), { imported: 0, total: 4 }, "re-import reports zero actual additions");
  rows = listHistory(file);
  assert.strictEqual(rows[0].url, "https://imported.test/");

  // Delete targets one visit, not every row sharing the URL.
  assert.strictEqual(deleteHistoryEntry(file, "https://a.test/", 4), true);
  assert.deepStrictEqual(
    listHistory(file).map((row) => row.visitedAt),
    [8, 3, 2],
  );
  assert.strictEqual(deleteHistoryEntry(file, "https://nope.test/", 1), false);

  // Truncation keeps the newest MAX_ENTRIES.
  const many = {
    version: STORE_VERSION,
    entries: Array.from({ length: MAX_ENTRIES + 10 }, (_v, i) => ({
      url: `https://x.test/${i}`,
      title: "",
      faviconUrl: "",
      visitedAt: MAX_ENTRIES - i,
    })),
  };
  saveHistoryAtomic(file, many);
  recordVisit(file, { url: "https://newest.test/", visitedAt: 9e12 });
  rows = listHistory(file, { limit: MAX_ENTRIES + 100 });
  assert.strictEqual(rows.length, MAX_ENTRIES, "truncated to cap");
  assert.strictEqual(rows[0].url, "https://newest.test/");

  // Writes are asynchronous and coalesced; a flush puts the store on disk.
  (async () => {
    await flushHistory(file);
    assert.strictEqual(loadHistory(file).entries[0].url, "https://newest.test/");
    recordVisit(file, { url: "https://late.test/", visitedAt: 9e12 + 1 });
    assert.strictEqual(loadHistory(file).entries[0].url, "https://newest.test/", "recording does not write at once");
    flushHistorySync();
    assert.strictEqual(loadHistory(file).entries[0].url, "https://late.test/", "quitting writes what is pending");
    assert.doesNotMatch(String(recordVisit), /saveHistoryAtomic|Sync\(/, "a visit never blocks on the disk");

    // Corrupt JSON degrades to empty instead of throwing.
    fs.writeFileSync(file, "{not json");
    assert.deepStrictEqual(loadHistory(file).entries, []);

    clearHistory(file);
    assert.deepStrictEqual(listHistory(file), []);
    await flushHistory(file);
    assert.deepStrictEqual(loadHistory(file).entries, []);

    fs.rmSync(dir, { recursive: true, force: true });
    console.log("browsing-history-store self-check passed");
  })().catch((error) => { console.error(error); process.exitCode = 1; });
}
