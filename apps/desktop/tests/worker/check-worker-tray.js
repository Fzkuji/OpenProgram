const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const { createAppLanguage } = require("../../main/app-language");
const { createWorkerTray, statusLabel, trayMenuTemplate } = require("../../main/worker/worker-tray");

// The menu follows the worker's state.
assert.equal(statusLabel({ running: true }), "Background: running");
assert.equal(statusLabel({ running: false }), "Background: not running");
const actions = { open: () => {}, stop: () => {} };
const running = trayMenuTemplate({ running: true }, actions);
assert.deepEqual(running.map((item) => item.label || item.type),
  ["Background: running", "separator", "Open OpenProgram", "Stop background"]);
assert.equal(running[0].enabled, false);
assert.equal(running[3].enabled, true);
assert.equal(trayMenuTemplate({ running: false }, actions)[3].enabled, false);

// Live Control is where it can operate the desktop, and its item says what a click does.
const withLiveMac = trayMenuTemplate({ running: true }, { ...actions, liveControl: () => {} }, "darwin");
assert.ok(withLiveMac.some((item) => item.label === "Live Control"));
const withLiveWin = trayMenuTemplate({ running: true }, { ...actions, liveControl: () => {} }, "win32");
assert.ok(withLiveWin.some((item) => item.label === "Live Control"));
assert.ok(!trayMenuTemplate({ running: true }, { ...actions, liveControl: () => {} }, "linux").some((item) => item.label === "Live Control"));

// The menu speaks the App's language.
createAppLanguage({ filePath: "", systemLocale: "zh" });
const liveOn = trayMenuTemplate({ running: true },
  { ...actions, liveControl: () => {}, liveControlOn: () => true, liveControlAccelerator: () => "F8" }, "win32")
  .find((item) => item.label === "结束实时控制");
assert.equal(liveOn.accelerator, "F8");
assert.deepEqual(trayMenuTemplate({ running: true }, { ...actions, screenshot: () => {} }, "win32").map((item) => item.label || item.type),
  ["后台：运行中", "separator", "打开 OpenProgram", "截图", "停止后台"]);
assert.equal(statusLabel({ running: false }), "后台：未运行");

// The switch of the toolbar for selected text.
const switched = [];
const withToolbar = trayMenuTemplate({ running: true }, { ...actions, selectionToolbar: { enabled: () => true, set: (on) => switched.push(on) } }, "win32")
  .find((item) => item.type === "checkbox");
assert.deepEqual([withToolbar.label, withToolbar.checked], ["选中文字工具栏", true]);
withToolbar.click({ checked: false });
assert.deepEqual(switched, [false]);
createAppLanguage({ filePath: "", systemLocale: "en" });

// No approved icon, no tray.
assert.equal(createWorkerTray({ iconRoot: "/nowhere", exists: () => false }), null);

async function stopsAndRefreshes() {
  const menus = [];
  let stopped = 0;
  let alive = true;
  class Tray {
    on() {}
    setToolTip() {}
    setContextMenu(menu) { menus.push(menu); }
    destroy() { this.destroyed = true; }
  }
  const tray = createWorkerTray({
    Tray,
    Menu: { buildFromTemplate: (template) => template },
    nativeImage: { createFromPath: () => ({ setTemplateImage() {} }) },
    iconRoot: "/icons",
    exists: () => true,
    probe: async () => ({ running: alive }),
    open: () => {},
    stop: async () => { stopped += 1; alive = false; },
    setInterval: () => 1,
    clearInterval: () => {},
  });
  await tray.refresh();
  assert.equal(menus.at(-1)[0].label, "Background: running");
  const countBeforeIdlePoll = menus.length;
  await tray.refresh();
  await tray.refresh();
  assert.equal(menus.length, countBeforeIdlePoll, "unchanged worker state must not rebuild native tray menu");
  await menus.at(-1)[3].click();
  assert.equal(stopped, 1);
  assert.equal(menus.at(-1)[0].label, "Background: not running");
  assert.equal(menus.at(-1)[3].enabled, false);
  tray.destroy();
}

// Windows: a left click opens the App, and the icon is readable on the taskbar's own mode.
async function followsTheWindowsTaskbar() {
  const setUp = (platform, dark) => {
    const events = new Map();
    const themeEvents = new Map();
    const nativeTheme = {
      shouldUseDarkColorsForSystemIntegratedUI: dark,
      on(event, fn) { themeEvents.set(event, fn); },
      removeListener(event) { themeEvents.delete(event); },
    };
    const icons = [];
    let opened = 0;
    class Tray {
      constructor(image) { icons.push(image); }
      on(event, fn) { events.set(event, fn); }
      setImage(image) { icons.push(image); }
      setToolTip() {}
      setContextMenu() {}
      destroy() {}
    }
    const tray = createWorkerTray({
      Tray, platform, nativeTheme,
      Menu: { buildFromTemplate: (template) => template },
      nativeImage: { createFromPath: (file) => path.basename(file) },
      iconRoot: "/icons", exists: () => true, probe: async () => ({ running: true }),
      open: () => { opened += 1; }, stop: async () => {},
      setInterval: () => 1, clearInterval: () => {},
    });
    return { tray, events, themeEvents, nativeTheme, icons, opened: () => opened };
  };
  const win = setUp("win32", true);
  assert.deepEqual(win.icons, ["trayLight.png"]);
  win.events.get("click")();
  assert.equal(win.opened(), 1);
  win.nativeTheme.shouldUseDarkColorsForSystemIntegratedUI = false;
  win.themeEvents.get("updated")();
  win.themeEvents.get("updated")();
  assert.deepEqual(win.icons, ["trayLight.png", "trayTemplate.png"]);
  win.nativeTheme.shouldUseDarkColorsForSystemIntegratedUI = true;
  await win.tray.refresh();
  assert.equal(win.icons.at(-1), "trayLight.png", "a change with no event is seen at the next refresh");
  win.tray.destroy();
  assert.equal(win.themeEvents.size, 0);

  const mac = setUp("darwin", true);
  assert.deepEqual(mac.icons, ["trayTemplate.png"], "macOS inverts the template image itself");
  assert.equal(mac.events.size, 0, "macOS opens the menu on a click");
}
for (const suffix of ["", "@2x"]) {
  const file = path.join(__dirname, "..", "..", "main", "worker", "tray", `trayLight${suffix}.png`);
  assert.ok(fs.statSync(file).size > 0);
}

// main.js creates the tray once the App is ready and stops the worker the
// way switching versions does before quitting.
const main = fs.readFileSync(path.join(__dirname, "..", "..", "main.js"), "utf8");
assert.match(main, /buildMenu\(\);\n\s+createBackgroundTray\(\);/);
assert.match(main, /if \(shellContext\) await shellContext\.stopWorker\(\);\n\s+else spawnWorker\("stop"\);\n\s+app\.quit\(\);/);
assert.match(main, /iconRoot: path\.join\(__dirname, "main", "worker", "tray"\)/);

// The tray's Live Control starts and stops it as the shortcut does, and shows which.
async function startsAndStopsLiveControl() {
  const source = main.match(/function createBackgroundTray\(\) \{[\s\S]*?\n\}\n/)[0];
  let options;
  let open = false;
  const context = {
    workerTray: null, Menu: {}, path, __dirname, process: { platform: "win32" },
    require: (name) => name === "electron" ? {} : { createWorkerTray: (given) => { options = given; return {}; } },
    selectionToolbar: null, showMainWindow() {}, keybindings: { accelerator: (id) => `key of ${id}` },
    liveControlBar: { isOpen: () => open, startOrStop: async () => { open = !open; } },
  };
  vm.runInNewContext(`${source}createBackgroundTray();`, context);
  assert.equal(options.liveControlOn(), false);
  options.liveControl();
  assert.equal(options.liveControlOn(), true);
  assert.equal(options.liveControlAccelerator(), "key of app.liveControl");
}

stopsAndRefreshes().then(startsAndStopsLiveControl).then(followsTheWindowsTaskbar).then(() => console.log("worker tray: ok"));
