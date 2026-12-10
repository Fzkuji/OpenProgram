"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {
  WINDOW_ZOOM_FACTORS,
  nextWindowZoomFactor,
  zoomWindow,
  registerWindowZoomIpc,
} = require("../../main/windows/window-zoom");

// 1. Stepping, reset, clamping, and invalid inputs.
assert.deepEqual(WINDOW_ZOOM_FACTORS, [0.5, 0.67, 0.75, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2]);
assert.equal(nextWindowZoomFactor(1, "in"), 1.1);
assert.equal(nextWindowZoomFactor(1.1, "in"), 1.25);
assert.equal(nextWindowZoomFactor(1, "out"), 0.9);
assert.equal(nextWindowZoomFactor(0.9, "out"), 0.8);
assert.equal(nextWindowZoomFactor(2, "in"), 2);
assert.equal(nextWindowZoomFactor(0.5, "out"), 0.5);
assert.equal(nextWindowZoomFactor(1.75, "reset"), 1);
assert.equal(nextWindowZoomFactor(Number.NaN, "in"), 1.1);
assert.equal(nextWindowZoomFactor(0, "out"), 0.9);
assert.equal(nextWindowZoomFactor(1, "invalid"), null);

// 2. zoomWindow sets factor, updates chrome, and notifies renderer.
let factor = 1;
const sent = [];
const chromeCalls = [];
const mainFrame = {};
const wc = {
  isDestroyed: () => false,
  mainFrame,
  getZoomFactor: () => factor,
  setZoomFactor: (next) => { factor = next; },
  send: (channel, payload) => sent.push([channel, payload]),
};
const win = { isDestroyed: () => false, webContents: wc };

const resIn = zoomWindow(
  { win },
  "in",
  {
    platform: "darwin",
    getChrome: () => ({ bg: "#111" }),
    applyChrome: (target, platform, chrome) => chromeCalls.push([target, platform, chrome]),
  },
);
assert.deepEqual(resIn, { factor: 1.1, percent: 110 });
assert.equal(factor, 1.1);
assert.deepEqual(sent.pop(), ["window:zoom-changed", { factor: 1.1, percent: 110 }]);
assert.equal(chromeCalls.length, 1);
assert.equal(chromeCalls[0][1], "darwin");

const resReset = zoomWindow({ win }, "reset");
assert.deepEqual(resReset, { factor: 1, percent: 100 });
assert.equal(factor, 1);
assert.deepEqual(sent.pop(), ["window:zoom-changed", { factor: 1, percent: 100 }]);

assert.equal(zoomWindow({ win: { isDestroyed: () => true, webContents: wc } }, "in"), null);

// 3. IPC handlers enforce top-level window ownership and validate actions.
const handlers = new Map();
registerWindowZoomIpc({
  ipcMain: { handle: (channel, fn) => handlers.set(channel, fn) },
  BrowserWindow: { fromWebContents: (sender) => (sender === wc ? win : null) },
  platform: "darwin",
  getChrome: () => ({ bg: "#111" }),
  applyChrome: () => {},
});

const getHandler = handlers.get("window:zoom-get");
const actionHandler = handlers.get("window:zoom-action");
assert.equal(typeof getHandler, "function");
assert.equal(typeof actionHandler, "function");

// 4. main.js and preload.js wiring checks.
const mainSource = fs.readFileSync(path.join(__dirname, "..", "..", "main.js"), "utf8");
assert.match(mainSource, /require\("\.\/main\/windows\/window-zoom"\)/);
assert.match(mainSource, /registerWindowZoomIpc\(/);
assert.match(mainSource, /win\.webContents\.on\("zoom-changed"/);
assert.match(mainSource, /accelerator:\s*"CmdOrCtrl\+0"/);
assert.match(mainSource, /accelerator:\s*"CmdOrCtrl\+Plus"/);
assert.match(mainSource, /accelerator:\s*"CmdOrCtrl\+="/);
assert.match(mainSource, /accelerator:\s*"CmdOrCtrl\+-"/);

const preloadSource = fs.readFileSync(path.join(__dirname, "..", "..", "main", "preload.js"), "utf8");
assert.match(preloadSource, /window:zoom-get/);
assert.match(preloadSource, /window:zoom-action/);
assert.match(preloadSource, /fanOut\("window:zoom-changed",\s*cb\)/);

(async () => {
  assert.deepEqual(await getHandler({ sender: wc, senderFrame: mainFrame }), { factor: 1, percent: 100 });
  assert.equal(await getHandler({ sender: wc, senderFrame: {} }), null);
  assert.equal(await getHandler({ sender: {}, senderFrame: mainFrame }), null);

  assert.deepEqual(await actionHandler({ sender: wc, senderFrame: mainFrame }, "in"), { factor: 1.1, percent: 110 });
  assert.equal(await actionHandler({ sender: wc, senderFrame: mainFrame }, "bogus"), null);
  assert.equal(await actionHandler({ sender: wc, senderFrame: {} }, "reset"), null);

  console.log("window zoom: steps, chrome sync, IPC ownership and main/preload wiring checks passed");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
