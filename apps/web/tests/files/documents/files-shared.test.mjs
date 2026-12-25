import assert from "node:assert/strict";
import test from "node:test";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

const webRoot = new URL("../../../", import.meta.url);
registerHooks({
  resolve(specifier, context, nextResolve) {
    const base = specifier.startsWith("@/")
      ? new URL(specifier.slice(2), webRoot)
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier)
        ? new URL(specifier, context.parentURL)
        : null;
    if (base) {
      for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        const url = `${base.href}${suffix}`;
        if (existsSync(fileURLToPath(url))) return { url, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

globalThis.window = {
  location: { pathname: "/chat" },
  addEventListener() {},
  removeEventListener() {},
  dispatchEvent() {},
};
globalThis.document = { addEventListener() {}, removeEventListener() {} };
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
globalThis.WebSocket = { OPEN: 1 };

const {
  READ_CACHE_MAX_ENTRIES,
  READ_CACHE_MAX_BYTES,
  LATEST_MTIME_MAX_ENTRIES,
  cacheFileRead,
  fileReadCacheKey,
  getCachedFileRead,
  invalidateFileRead,
  latestFileMtime,
  noteFileMtime,
  readCache,
} = await import("../../../lib/files/files-shared.ts");

test("read cache is project-scoped, mtime-scoped, and LRU bounded", () => {
  readCache.clear();
  latestFileMtime.clear();
  const result = (project_id, path, mtime, content = "x") => ({
    project_id, path, mtime, size: content.length, content,
  });
  cacheFileRead(result("project-a", "same.txt", 1));
  cacheFileRead(result("project-b", "same.txt", 1, "other"));
  assert.equal(getCachedFileRead("project-a", "same.txt", 1)?.content, "x");
  assert.equal(getCachedFileRead("project-b", "same.txt", 1)?.content, "other");
  assert.equal(fileReadCacheKey("project-a", "same.txt", 1), "project-a:same.txt:1");

  for (let i = 0; i <= READ_CACHE_MAX_ENTRIES; i++)
    cacheFileRead(result("project-a", `file-${i}.txt`, 1));
  assert.equal(getCachedFileRead("project-a", "file-0.txt", 1), undefined);
  assert.equal(getCachedFileRead("project-a", `file-${READ_CACHE_MAX_ENTRIES - 1}.txt`, 1)?.content, "x");
  cacheFileRead(result("project-b", "same.txt", 1, "other"));
  noteFileMtime("project-a", "same.txt", 2);
  assert.equal(getCachedFileRead("project-a", "same.txt", 1), undefined);
  assert.equal(getCachedFileRead("project-b", "same.txt", 1)?.content, "other");
});

test("latest mtimes are project-scoped and LRU bounded", () => {
  latestFileMtime.clear();
  readCache.clear();
  const result = (project_id, path, mtime, content = "x") => ({
    project_id, path, mtime, size: content.length, content,
  });
  cacheFileRead(result("project-mtime", "file-0.txt", 0));
  for (let i = 0; i <= LATEST_MTIME_MAX_ENTRIES; i += 1)
    noteFileMtime("project-mtime", `file-${i}.txt`, i);
  assert.equal(latestFileMtime.size, LATEST_MTIME_MAX_ENTRIES);
  assert.equal(latestFileMtime.has("project-mtime:file-0.txt"), false);
  assert.equal(getCachedFileRead("project-mtime", "file-0.txt"), undefined);
  cacheFileRead(result("project-mtime", "file-1.txt", 1));
  assert.equal(getCachedFileRead("project-mtime", "file-1.txt")?.content, "x");
  noteFileMtime("project-mtime", "file-1.txt", 999);
  assert.equal(latestFileMtime.get("project-mtime:file-1.txt"), 999);
  assert.equal(latestFileMtime.size, LATEST_MTIME_MAX_ENTRIES);
});

test("rename/delete cache invalidation is project-scoped and clears descendants", () => {
  readCache.clear();
  latestFileMtime.clear();
  const result = (project_id, path) => ({ project_id, path, mtime: 1, size: 1, content: "x" });
  cacheFileRead(result("p", "folder/file.txt"));
  cacheFileRead(result("p", "other.txt"));
  cacheFileRead(result("q", "folder/file.txt"));
  invalidateFileRead("p", "folder");
  assert.equal(getCachedFileRead("p", "folder/file.txt", 1), undefined);
  assert.equal(getCachedFileRead("p", "other.txt", 1)?.content, "x");
  assert.equal(getCachedFileRead("q", "folder/file.txt", 1)?.content, "x");
});

test("read cache evicts the oldest reads to stay within its UTF-8 byte budget", () => {
  readCache.clear();
  latestFileMtime.clear();
  assert.equal(READ_CACHE_MAX_ENTRIES, 64);
  assert.equal(READ_CACHE_MAX_BYTES, 16 * 1024 * 1024);
  const sixMiB = "x".repeat(6 * 1024 * 1024);
  const read = (path, content) => ({ project_id: "bytes", path, mtime: 1, size: content.length, content });
  cacheFileRead(read("a.txt", sixMiB));
  cacheFileRead(read("b.txt", sixMiB));
  cacheFileRead(read("c.txt", sixMiB));
  assert.equal(getCachedFileRead("bytes", "a.txt", 1), undefined, "the oldest read made room");
  assert.equal(getCachedFileRead("bytes", "b.txt", 1)?.content.length, sixMiB.length);
  assert.equal(getCachedFileRead("bytes", "c.txt", 1)?.content.length, sixMiB.length);

  // Multi-byte text counts by its encoded size, and one read larger than the
  // whole budget is never cached (nor does it evict anything).
  cacheFileRead(read("huge.txt", "中".repeat(6 * 1024 * 1024)));
  assert.equal(getCachedFileRead("bytes", "huge.txt", 1), undefined);
  assert.equal(getCachedFileRead("bytes", "c.txt", 1)?.content.length, sixMiB.length);

  // Errors and truncated reads are not cached.
  cacheFileRead({ ...read("partial.txt", "x"), truncated: true });
  cacheFileRead({ ...read("failed.txt", "x"), error: "denied" });
  assert.equal(getCachedFileRead("bytes", "partial.txt", 1), undefined);
  assert.equal(getCachedFileRead("bytes", "failed.txt", 1), undefined);
  readCache.clear();
});
