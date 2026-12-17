"use strict";
// The App shell's side of update_drill.py: full-update.js as an App runs it, without Electron.
//   node update_drill_shell.js <settings.json> prepare|apply|ready
const fs = require("node:fs");
const path = require("node:path");

const settings = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const { createFullUpdate } = require(path.join(settings.shell, "full-update.js"));

const update = createFullUpdate({
  app: { isPackaged: true, getPath: () => settings.appData, exit() {}, relaunch() {} },
  root: settings.root, shellVersion: settings.shellVersion, execPath: "/nonexistent/OpenProgram", appImage: "",
  fetchImpl: globalThis.fetch, keys: settings.keys, baseUrl: settings.url, updateChannel: () => "preview",
  restart() {},
});

(async () => {
  let last = "";
  const onProgress = (done, total, phase) => {
    if (phase !== last) process.stderr.write(`${phase}\n`);
    last = phase;
  };
  const action = process.argv[3];
  const answer = action === "prepare" ? await update.api.prepare(onProgress)
    : action === "apply" ? await update.api.apply() : update.api.ready();
  process.stdout.write(`${JSON.stringify({ ok: true, answer: answer || null })}\n`);
  process.exit(0);
})().catch((error) => {
  process.stdout.write(`${JSON.stringify({ ok: false, message: error.message })}\n`);
  process.exit(1);
});
