"use strict";
// Folders and files that the system asks the App to open. "Open with
// OpenProgram" in the Explorer menu (build/installer.nsh) starts the App with
// `--open-path=<path>`; a running App receives it as a second instance. macOS
// names what is dropped on the Dock icon or opened with "Open With" in an
// `open-file` event, for the types in package.json (CFBundleDocumentTypes).

const fs = require("fs");
const path = require("path");

const OPEN_PATH_FLAG = "--open-path=";

/** The path an argument list names, or null. */
function parseOpenPathArg(argv, platform = process.platform) {
  if (!Array.isArray(argv)) return null;
  const argument = argv.find((value) => typeof value === "string" && value.startsWith(OPEN_PATH_FLAG));
  if (!argument) return null;
  let value = argument.slice(OPEN_PATH_FLAG.length);
  // `"--open-path=C:\"`: the backslash of a drive's root escapes the closing
  // quote, so the argument arrives as `C:"`. No Windows path holds a quote.
  if (platform === "win32") value = value.replace(/"+$/, "\\");
  return value && !value.includes("\0") ? value : null;
}

/** What is at a path: `{kind: "folder" | "file", path}`, or null for neither. */
async function describeOpenPath(value, { stat = fs.promises.stat, isAbsolute = path.isAbsolute } = {}) {
  if (typeof value !== "string" || !isAbsolute(value)) return null;
  try {
    const found = await stat(value);
    if (found.isDirectory()) return { kind: "folder", path: value };
    return found.isFile() ? { kind: "file", path: value } : null;
  } catch {
    return null;
  }
}

/**
 * Holds the paths to open until `start()`, when a page can receive them.
 * `deliver(target)` hands one to an App window.
 */
function createOpenPaths({ argv = [], deliver, describe = describeOpenPath, platform = process.platform }) {
  const waiting = [];
  let started = false;
  function open(value) {
    if (typeof value !== "string" || !value || value.includes("\0")) return false;
    waiting.push(value);
    if (started) void flush().catch(() => { /* no window could be opened */ });
    return true;
  }
  const add = (arguments_) => open(parseOpenPathArg(arguments_, platform));
  async function flush() {
    while (waiting.length) {
      const target = await describe(waiting.shift());
      if (target) await deliver(target);
    }
  }
  add(argv);
  return {
    add,
    open,
    start() {
      started = true;
      return flush();
    },
  };
}

module.exports = { OPEN_PATH_FLAG, createOpenPaths, describeOpenPath, parseOpenPathArg };
