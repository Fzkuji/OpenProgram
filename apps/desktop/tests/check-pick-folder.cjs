"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { resolveStartFolder, registerPickFolderIpc } = require("../main/files/pick-folder");

const dirs = new Set(["/Users/me", "/Users/me/Projects", "/Users/me/pCloud Drive/Archive"]);
const fs = {
  statSync: (p) => {
    if (!dirs.has(p)) throw new Error("ENOENT");
    return { isDirectory: () => true };
  },
};

test("resolveStartFolder omits defaultPath when blank, validates existing dirs, and falls back to parent or home", () => {
  const env = { fs, path: path.posix, home: "/Users/me" };
  assert.equal(resolveStartFolder("", env), undefined);
  assert.equal(resolveStartFolder(undefined, env), undefined);
  assert.equal(resolveStartFolder("relative/dir", env), undefined);
  assert.equal(resolveStartFolder("/Users/me\0bad", env), undefined);
  assert.equal(resolveStartFolder("~", env), "/Users/me");
  assert.equal(resolveStartFolder("~/Projects", env), "/Users/me/Projects");
  assert.equal(resolveStartFolder("/Users/me/Projects", env), "/Users/me/Projects");
  assert.equal(resolveStartFolder("/Users/me/Projects/deleted", env), "/Users/me/Projects");
  assert.equal(resolveStartFolder("/nonexistent/deep/missing", env), "/Users/me");
});

test("files:pick-folder answers only the window's own page and deduplicates concurrent sheets", async () => {
  const handlers = new Map();
  const calls = [];
  let releaseDialog;
  const page = {};
  const win = { webContents: page, isDestroyed: () => false };

  registerPickFolderIpc({
    ipcMain: { handle: (name, fn) => handlers.set(name, fn) },
    dialog: {
      showOpenDialog: async (owner, opts) => {
        calls.push({ owner, opts });
        if (calls.length === 1) {
          await new Promise((resolve) => { releaseDialog = resolve; });
          return { canceled: false, filePaths: ["/Users/me/pCloud Drive/Archive"] };
        }
        return { canceled: true, filePaths: [] };
      },
    },
    fs,
    path: path.posix,
    home: "/Users/me",
    contextForSender: (event) => (event.sender === page || event.sender === "site" ? { win } : null),
    title: () => "Select working directory",
  });

  const pick = handlers.get("files:pick-folder");
  assert.deepEqual(await pick({ sender: "site" }, ""), { path: null, unsupported: true });
  assert.deepEqual(await pick({ sender: "unknown" }, ""), { path: null, unsupported: true });

  // Two rapid clicks share one inflight native dialog for the same window.
  const first = pick({ sender: page }, "");
  const second = pick({ sender: page }, "/Users/me/Projects");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].owner, win);
  assert.deepEqual(calls[0].opts, {
    properties: ["openDirectory", "createDirectory"],
    title: "Select working directory",
    message: "Select working directory",
  });
  releaseDialog();
  assert.deepEqual(await first, { path: "/Users/me/pCloud Drive/Archive", unsupported: false });
  assert.deepEqual(await second, { path: "/Users/me/pCloud Drive/Archive", unsupported: false });

  // Next call passes resolved defaultPath and reports cancel as unsupported: false.
  assert.deepEqual(await pick({ sender: page }, "/Users/me/Projects"), { path: null, unsupported: false });
  assert.equal(calls.length, 2);
  assert.equal(calls[1].opts.defaultPath, "/Users/me/Projects");
});
