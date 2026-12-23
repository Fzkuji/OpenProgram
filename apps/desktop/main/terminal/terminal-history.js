"use strict";
// The text of the user's terminals, kept for the next run of the App. A
// program does not outlive the App, so what returns is its output only.
// The renderer replays each run at the size it was written for.

const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");

const DIRECTORY_NAME = "terminal-history";
const MAX_TEXT = 200_000; // characters of one terminal, all runs together
const MAX_RUNS = 5;
const MAX_FILES = 64;
const FILE = /^[0-9a-f]{64}\.json$/;
const ENTER_ALTERNATE = /\x1b\[\?(?:47|1047|1049)h/;
const LEAVE_ALTERNATE = /\x1b\[\?(?:47|1047|1049)l/;

/** Output without what full-screen programs drew: that text belongs to the
 *  alternate screen, which is gone as soon as the program is. */
function withoutAlternateScreen(text) {
  let rest = text, kept = "";
  // The start of the screen was already trimmed from the buffer.
  const leave = rest.search(LEAVE_ALTERNATE), enter = rest.search(ENTER_ALTERNATE);
  if (leave >= 0 && (enter < 0 || leave < enter)) rest = rest.slice(leave).replace(LEAVE_ALTERNATE, "");
  while (rest) {
    const start = rest.search(ENTER_ALTERNATE);
    if (start < 0) return kept + rest;
    kept += rest.slice(0, start);
    rest = rest.slice(start);
    const end = rest.search(LEAVE_ALTERNATE);
    if (end < 0) return kept;
    rest = rest.slice(end).replace(LEAVE_ALTERNATE, "");
  }
  return kept;
}

/** The end of `text`, from the start of a line. */
function tail(text, limit) {
  if (text.length <= limit) return text;
  const cut = text.slice(-limit), line = cut.indexOf("\n");
  return line < 0 ? "" : cut.slice(line + 1);
}

function trimRuns(runs) {
  const kept = [];
  let left = MAX_TEXT;
  for (const run of runs.slice(-MAX_RUNS).reverse()) {
    const text = tail(run.text, left);
    if (!text) continue;
    kept.unshift({ ...run, text });
    left -= text.length;
    if (left <= 0) break;
  }
  return kept;
}

const size = (value, low, high, fallback) => Number.isInteger(value) ? Math.min(high, Math.max(low, value)) : fallback;
function validRuns(value, id) {
  if (value?.version !== 1 || value.id !== id || !Array.isArray(value.runs)) return [];
  return trimRuns(value.runs.filter((run) => run && typeof run.text === "string").map((run) => ({
    text: run.text, cols: size(run.cols, 20, 500, 80), rows: size(run.rows, 5, 200, 24),
    ended_at: Number.isFinite(run.ended_at) ? run.ended_at : null,
  })));
}

/** `directory` null keeps nothing: every terminal starts empty. */
function createTerminalHistory({ directory = null, fileSystem = fs, now = Date.now } = {}) {
  // What earlier runs of the App left, read once: this run's own saves are
  // the text of terminals that are still open, not history.
  const earlier = new Map();
  const written = new Set();
  let pruned = false;
  const fileOf = (id) => path.join(directory, `${crypto.createHash("sha256").update(id).digest("hex")}.json`);
  function read(id) {
    if (!directory) return [];
    if (!earlier.has(id)) {
      let runs = [];
      try { runs = validRuns(JSON.parse(fileSystem.readFileSync(fileOf(id), "utf8")), id); } catch { /* none was kept */ }
      earlier.set(id, runs);
    }
    return earlier.get(id);
  }
  /** Terminals of windows that never open again leave their file behind. */
  function prune() {
    if (pruned) return;
    pruned = true;
    const files = fileSystem.readdirSync(directory).filter((name) => FILE.test(name)).map((name) => {
      const file = path.join(directory, name);
      return { file, time: fileSystem.statSync(file).mtimeMs };
    }).sort((a, b) => b.time - a.time);
    for (const { file } of files.slice(MAX_FILES)) fileSystem.unlinkSync(file);
  }
  return {
    read,
    save({ id, text, cols, rows }) {
      if (!directory) return false;
      const runs = trimRuns([...read(id), { text: withoutAlternateScreen(text), cols, rows, ended_at: now() }]);
      try {
        fileSystem.mkdirSync(directory, { recursive: true, mode: 0o700 });
        const file = fileOf(id), staged = `${file}.tmp`;
        fileSystem.writeFileSync(staged, JSON.stringify({ version: 1, id, runs }), { encoding: "utf8", mode: 0o600 });
        fileSystem.renameSync(staged, file);
        written.add(id);
        prune();
        return true;
      } catch { return false; /* a full disk must not stop the terminal */ }
    },
    /** A closed window's terminals have ended: what they saved is history
     *  when the window opens again in the same run of the App. */
    settle(prefix) {
      for (const id of [...earlier.keys()]) if (id.startsWith(prefix)) earlier.delete(id);
    },
    forget(id) {
      if (!directory) return;
      // The web side repeats this for closed tabs whenever a tab changes.
      if (earlier.get(id)?.length === 0 && !written.delete(id)) return;
      earlier.set(id, []);
      try { fileSystem.unlinkSync(fileOf(id)); } catch { /* nothing was kept */ }
    },
  };
}

module.exports = { createTerminalHistory, withoutAlternateScreen, DIRECTORY_NAME, MAX_TEXT, MAX_RUNS };
