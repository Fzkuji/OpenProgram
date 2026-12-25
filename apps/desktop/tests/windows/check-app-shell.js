"use strict";
// "Open with OpenProgram", the pin, the start at sign-in and the App's language.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");
const { createOpenPaths, describeOpenPath, parseOpenPathArg } = require("../../main/windows/open-path");
const { LOGIN_ITEM_NAME, createWindowPins, registerWindowShellIpc } = require("../../main/windows/window-shell");
const { createAppLanguage } = require("../../main/app-language");

const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "op-app-shell-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));

assert.equal(parseOpenPathArg(["OpenProgram.exe", "--open-path=C:\\My work\\a b"], "win32"), "C:\\My work\\a b");
assert.equal(parseOpenPathArg(["OpenProgram.exe", '--open-path=C:"'], "win32"), "C:\\", "the root of a drive");
assert.equal(parseOpenPathArg(["app", '--open-path=/tmp/a"'], "linux"), '/tmp/a"');
assert.equal(parseOpenPathArg(["app", "C:\\work"], "win32"), null);
assert.equal(parseOpenPathArg(["app", "--open-path="]), null);

// On a Mac the App opens a file it is given, but is never what macOS chooses to open a file with.
const { extendInfo } = require("../../package.json").build.mac;
assert.deepEqual(extendInfo.CFBundleDocumentTypes.map((type) => [type.LSItemContentTypes, type.LSHandlerRank]),
  [[["public.folder"], "Alternate"], [["public.data"], "None"]]);
assert.equal(parseOpenPathArg(undefined), null);

async function describesAndDelivers() {
  const file = path.join(scratch, "notes.txt");
  fs.writeFileSync(file, "x");
  assert.deepEqual(await describeOpenPath(scratch), { kind: "folder", path: scratch });
  assert.deepEqual(await describeOpenPath(file), { kind: "file", path: file });
  assert.equal(await describeOpenPath(path.join(scratch, "missing")), null);
  assert.equal(await describeOpenPath("notes.txt"), null, "a relative path names nothing");

  const delivered = [];
  const paths = createOpenPaths({
    argv: ["app", `--open-path=${scratch}`], deliver: async (target) => { delivered.push(target); },
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(delivered, [], "nothing is opened before a page can take it");
  await paths.start();
  assert.deepEqual(delivered.map((target) => target.kind), ["folder"]);
  assert.equal(paths.add(["app", "--flag"]), false);
  assert.equal(paths.add(["app", `--open-path=${file}`]), true, "a second instance");
  for (let turn = 0; turn < 50 && delivered.length < 2; turn += 1) await new Promise((resolve) => setTimeout(resolve, 10));
  assert.deepEqual(delivered[1], { kind: "file", path: file });
  assert.equal(paths.open(scratch), true, "named by macOS in an open-file event");
  assert.equal(paths.open(""), false);
  for (let turn = 0; turn < 50 && delivered.length < 3; turn += 1) await new Promise((resolve) => setTimeout(resolve, 10));
  assert.deepEqual(delivered[2], { kind: "folder", path: scratch });
}

function shell(options = {}) {
  const handlers = {};
  const calls = [];
  let atLogin = false;
  let onTop = false;
  const win = { setAlwaysOnTop(value) { onTop = value; }, isAlwaysOnTop: () => onTop };
  registerWindowShellIpc({
    ipcMain: { handle(channel, fn) { handlers[channel] = fn; } },
    app: {
      isPackaged: true,
      setLoginItemSettings(settings) { calls.push(settings); atLogin = settings.openAtLogin; },
      getLoginItemSettings: () => ({ openAtLogin: false, executableWillLaunchAtLogin: atLogin }),
      ...options.app,
    },
    appDocumentWindow: (event) => (event.own ? win : null),
    platform: "win32",
    ...options.shell,
  });
  return { calls, invoke: (channel, value, own = true) => handlers[channel]({ own }, value) };
}

function pinsAndStartsAtLogin() {
  const own = shell();
  assert.equal(own.invoke("window:pin"), false);
  assert.equal(own.invoke("window:pin", true), true);
  assert.equal(own.invoke("window:pin"), true);
  assert.equal(own.invoke("window:pin", false, false), false, "an embedded website changes nothing");
  assert.equal(own.invoke("window:pin"), true);
  assert.equal(own.invoke("window:pin", false), false);

  assert.equal(own.invoke("app:start-at-login"), false);
  assert.equal(own.invoke("app:start-at-login", true), true);
  assert.deepEqual(own.calls, [{ openAtLogin: true, enabled: true, name: LOGIN_ITEM_NAME }]);
  assert.equal(own.invoke("app:start-at-login", false, false), null);
  assert.equal(own.invoke("app:start-at-login"), true);
  assert.equal(own.invoke("app:start-at-login", false), false);

  for (const other of [
    shell({ app: { isPackaged: false } }), shell({ shell: { development: true } }), shell({ shell: { platform: "darwin" } }),
  ]) {
    assert.equal(other.invoke("app:start-at-login", true), null);
    assert.deepEqual(other.calls, []);
  }
  const pinned = (available) => shell({ shell: { platform: "linux", pins: { available, has: () => false, set() {} } }, app: { on() {} } });
  assert.equal(pinned(true).invoke("window:pin", true), true);
  assert.equal(pinned(false).invoke("window:pin", true), null, "Wayland leaves the pin to the user");
}

async function reopensPinned() {
  const filePath = path.join(scratch, "pins.json");
  const created = [];
  const app = { on: (name, listener) => { assert.equal(name, "browser-window-created"); created.push(listener); } };
  const open = (id) => {
    let onTop = false;
    const win = { id, shown: [], once(_name, fn) { this.shown.push(fn); }, isDestroyed: () => false,
      setAlwaysOnTop(value) { onTop = value; }, isAlwaysOnTop: () => onTop };
    created.at(-1)({}, win);
    for (const show of win.shown) show();
    return win;
  };
  const start = () => {
    const handlers = {}, now = {};
    registerWindowShellIpc({ ipcMain: { handle(channel, fn) { handlers[channel] = fn; } }, app, platform: "win32",
      appDocumentWindow: () => now.win, windowId: (win) => win.id, pins: createWindowPins({ filePath }),
      explorerMenu: { state: () => true, set: async (next) => next } });
    return { open: (id) => (now.win = open(id)), call: (channel, value) => handlers[channel]({}, value) };
  };
  const first = start();
  first.open("main");
  assert.equal(first.call("window:pin", true), true);
  assert.equal(first.open("window-b").isAlwaysOnTop(), false, "another window has its own pin");
  assert.equal(first.open("main").isAlwaysOnTop(), true, "closed and opened again");
  assert.equal(first.call("app:explorer-menu"), true);
  assert.equal(await first.call("app:explorer-menu", false), false);
  const second = start();
  assert.equal(second.open("main").isAlwaysOnTop(), true, "after a restart of the App");
  assert.equal(second.call("window:pin", false), false);
  assert.equal(start().open("main").isAlwaysOnTop(), false);
}

function keepsTheLanguage() {
  const filePath = path.join(scratch, "language", "app-language.json");
  const first = createAppLanguage({ filePath, systemLocale: "en-US" });
  const heard = [];
  first.onChange((language) => heard.push(language));
  assert.equal(first.get(), "en");
  assert.equal(first.set("zh"), true);
  assert.equal(first.set("zh"), false);
  assert.equal(first.set("fr"), false);
  assert.deepEqual(heard, ["zh"]);
  assert.equal(createAppLanguage({ filePath, systemLocale: "en-US" }).chinese(), true, "the next start knows it");
  assert.equal(createAppLanguage({ filePath: path.join(scratch, "none.json"), systemLocale: "zh-CN" }).get(), "zh");
}

function mainWiresThem() {
  const main = fs.readFileSync(path.join(__dirname, "..", "..", "main.js"), "utf8");
  assert.match(main, /registerAttentionIpc\(\);\n\s+registerAppShell\(\);/);
  assert.match(main, /initDeferredDesktopServices\(\);\n\s+void openPaths\.start\(\)/);
  assert.match(main, /openPaths\.add\(argv\);/);
  assert.match(main, /appLanguage\.onChange\(\(\) => \{ buildMenu\(\); workerTray\?\.render\?\.\(\); \}\);/);
  // The wait pages speak the chosen language, not the system's.
  const source = /\nfunction errorPageUrl\([\s\S]*?\n\}\n/.exec(main)[0];
  for (const [chosen, title] of [["zh", "正在恢复备份"], ["en", "Restoring the backup"]]) {
    const appLanguage = createAppLanguage({ filePath: path.join(scratch, "page", "app-language.json"), systemLocale: "en-US" });
    appLanguage.set(chosen);
    const errorPageUrl = vm.runInNewContext(`${source}; errorPageUrl`, {
      themeChrome: require("../../main/windows/theme-chrome"), currentChrome: undefined, WORKER_COMMAND: "", WEB_PORT: 1,
      portHeldBy: null, WEB_PORT_CHOICE: {}, appLanguage, app: { getLocale: () => (chosen === "zh" ? "en-US" : "zh-CN") }, Boolean,
    });
    assert.ok(decodeURIComponent(errorPageUrl("restoring")).includes(title), `the wait page in ${chosen}`);
  }
  assert.match(main, /createScreenshot\(\{[\s\S]*?chinese: \(\) => Boolean\(appLanguage\?\.chinese\(\)\)/);
  const installer = fs.readFileSync(path.join(__dirname, "..", "..", "build", "installer.nsh"), "utf8");
  assert.ok(installer.includes(`CurrentVersion\\Run" "${LOGIN_ITEM_NAME}"`), "the uninstaller knows the value's name");
}

pinsAndStartsAtLogin();
keepsTheLanguage();
mainWiresThem();
reopensPinned().then(describesAndDelivers).then(() => console.log("app shell checks passed"), (error) => { console.error(error); process.exit(1); });
