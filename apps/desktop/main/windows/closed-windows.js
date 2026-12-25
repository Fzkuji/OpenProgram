// Windows the user closed, for "Reopen Closed Tab or Window" (Ctrl+Shift+T).
//
// A window's tabs and drafts stay in the page's storage under its id, so a
// window opened again with that id has them. This list says which ids can come
// back and where the windows were. It holds no titles or addresses, and it is
// kept in a file: a window closed before the App was quit comes back as well.
// A window emptied by moving its last tab away is not in it.
"use strict";

const fs = require("node:fs");
const path = require("node:path");

const FILE_NAME = "closed-windows.json";
const MAX_CLOSED = 10;
const WINDOW_ID = /^(?:main|window-[A-Za-z0-9_-]{1,80})$/;

function normalize(entry) {
  const closedAt = Number(entry?.closedAt);
  if (!WINDOW_ID.test(String(entry?.windowId || "")) || !Number.isFinite(closedAt)) return null;
  const b = entry.bounds || {};
  const bounds = ["x", "y", "width", "height"].every((key) => Number.isFinite(b[key]))
    ? { x: b.x, y: b.y, width: b.width, height: b.height } : null;
  return { windowId: entry.windowId, bounds, closedAt };
}

function createClosedWindows({ filePath, fileSystem = fs, now = Date.now }) {
  let entries = null;

  function read() {
    if (entries) return entries;
    try {
      const stored = JSON.parse(fileSystem.readFileSync(filePath, "utf8")).windows;
      entries = (Array.isArray(stored) ? stored : []).map(normalize).filter(Boolean).slice(-MAX_CLOSED);
    } catch { entries = []; /* none was closed */ }
    return entries;
  }

  function write(next) {
    entries = next;
    try {
      fileSystem.mkdirSync(path.dirname(filePath), { recursive: true });
      const temporary = `${filePath}.tmp-${process.pid}`;
      fileSystem.writeFileSync(temporary, `${JSON.stringify({ version: 1, windows: next })}\n`, "utf8");
      fileSystem.renameSync(temporary, filePath);
    } catch { /* the list then lasts until the App quits */ }
  }

  return {
    ids: () => read().map((entry) => entry.windowId),
    record(windowId, bounds) {
      const entry = normalize({ windowId, bounds, closedAt: now() });
      if (entry) write([...read().filter((other) => other.windowId !== windowId), entry].slice(-MAX_CLOSED));
    },
    /** The window closed last, removed from the list; null when none was closed after `newerThan`. */
    take({ newerThan = 0, isOpen = () => false } = {}) {
      const closed = read().filter((entry) => !isOpen(entry.windowId));
      const entry = closed.at(-1);
      if (!entry || entry.closedAt <= newerThan) return null;
      write(closed.slice(0, -1));
      return entry;
    },
  };
}

module.exports = { FILE_NAME, MAX_CLOSED, createClosedWindows };
