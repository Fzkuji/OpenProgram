"use strict";
// The check boxes of the View menu and the tray menu for the simple view and
// for hiding personal information (main/app-interface.js).

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { createAppLanguage } = require("../../main/app-language");
const { createAppInterface, FILE_NAME } = require("../../main/app-interface");
const { DEFAULT_ACCELERATORS } = require("../../main/keybindings");
const { trayMenuTemplate } = require("../../main/worker/worker-tray");

const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "op-app-interface-"));

function page() {
  const sent = [];
  return { sent, isDestroyed: () => false, send: (...message) => sent.push(message) };
}

function followsThePage() {
  const filePath = path.join(scratch, "a", FILE_NAME);
  const front = page();
  const other = page();
  let heard = 0;
  const view = createAppInterface({ filePath, pages: () => [front, other] });
  view.onChange(() => { heard += 1; });
  assert.deepEqual(view.get(), { simple: false, hidePersonal: false });
  view.told({ simple: true, hidePersonal: "yes" }, front);
  assert.deepEqual(view.get(), { simple: true, hidePersonal: false }, "only true switches on");
  view.told({ simple: true, hidePersonal: false }, other);
  assert.equal(heard, 1, "the same state rebuilds no menu");

  // A click asks the window in front, once, and waits for what it answers.
  view.menuItems()[1].click();
  assert.deepEqual(front.sent, [["interface:toggle", "hidePersonal"]]);
  assert.deepEqual(other.sent, []);
  assert.equal(view.get().hidePersonal, false);
  assert.equal(heard, 2, "the menu is drawn again, so its mark shows what holds");
  view.toggle("something else");
  assert.equal(front.sent.length, 1);

  assert.deepEqual(createAppInterface({ filePath, pages: () => [] }).get(), { simple: true, hidePersonal: false },
    "the next start knows it before a page is loaded");
}

function keepsAWishWithoutAWindow() {
  const filePath = path.join(scratch, "b", FILE_NAME);
  const view = createAppInterface({ filePath, pages: () => [] });
  view.toggle("hidePersonal");
  assert.equal(view.get().hidePersonal, true);
  const opened = page();
  view.told({ simple: false, hidePersonal: false }, opened);
  assert.deepEqual(opened.sent, [["interface:toggle", "hidePersonal"]], "the next page carries it out");
  assert.equal(view.get().hidePersonal, true, "and the mark does not flicker meanwhile");
  view.told({ simple: false, hidePersonal: true }, opened);
  view.told({ simple: false, hidePersonal: false }, opened);
  assert.equal(opened.sent.length, 1, "a wish is carried out once");
  assert.equal(view.get().hidePersonal, false);
}

function keepsAWishWhileThePageLoads() {
  const loading = page();
  const view = createAppInterface({ filePath: path.join(scratch, "c", FILE_NAME), pages: () => [loading] });
  view.toggle("hidePersonal");
  assert.deepEqual(loading.sent, [], "a page that has not told its state does not listen yet");
  view.told({ simple: false, hidePersonal: false }, loading);
  assert.deepEqual(loading.sent, [["interface:toggle", "hidePersonal"]]);
  view.told({ simple: false, hidePersonal: true }, loading);

  loading.isLoadingMainFrame = () => true;
  view.toggle("simple");
  assert.equal(loading.sent.length, 1, "nor does one that is loaded again");
  loading.isLoadingMainFrame = () => false;
  view.told({ simple: false, hidePersonal: true }, loading);
  assert.deepEqual(loading.sent.at(-1), ["interface:toggle", "simple"]);
}

function speaksTheLanguageAndTheKeys() {
  const view = createAppInterface({ filePath: path.join(scratch, "none.json"), pages: () => [] });
  assert.deepEqual(view.menuItems().map((item) => item.label), ["Simple View", "Hide Personal Information"]);
  createAppLanguage({ filePath: "", systemLocale: "zh" });
  assert.deepEqual(view.menuItems().map((item) => item.label), ["简洁视图", "隐藏个人信息"]);
  assert.deepEqual(view.menuItems({ accelerator: (id) => DEFAULT_ACCELERATORS[id] ?? undefined }).map((item) => item.accelerator),
    [undefined, "CmdOrCtrl+Shift+H"]);
  const actions = { open() {}, stop() {}, interfaceItems: () => view.menuItems() };
  assert.deepEqual(trayMenuTemplate({ running: true }, actions, "win32").map((item) => item.label || item.type),
    ["后台：运行中", "separator", "打开 OpenProgram", "separator", "简洁视图", "隐藏个人信息", "separator", "停止后台"]);
}

function mainWiresThem() {
  const main = fs.readFileSync(path.join(__dirname, "..", "..", "main.js"), "utf8");
  assert.match(main, /appInterface\.onChange\(\(\) => \{ buildMenu\(\); workerTray\?\.render\?\.\(\); \}\);/);
  assert.match(main, /ipcMain\.on\("interface:state", \(event, state\) => \{\n\s+if \(appDocumentWindow\(event\)\) appInterface\.told\(state, event\.sender\);/);
  assert.match(main, /interfaceItems: \(\) => appInterface\?\.menuItems\(/);
}

try {
  followsThePage();
  keepsAWishWhileThePageLoads();
  keepsAWishWithoutAWindow();
  speaksTheLanguageAndTheKeys();
  mainWiresThem();
  console.log("app interface checks passed");
} finally {
  fs.rmSync(scratch, { recursive: true, force: true });
}
