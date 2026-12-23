const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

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

// Live Control menu item is macOS-only.
const withLiveMac = trayMenuTemplate({ running: true }, { ...actions, liveControl: () => {} }, "darwin");
assert.ok(withLiveMac.some((item) => item.label === "Live Control"));
const withLiveWin = trayMenuTemplate({ running: true }, { ...actions, liveControl: () => {} }, "win32");
assert.ok(!withLiveWin.some((item) => item.label === "Live Control"));

// The menu speaks the App's language.
assert.deepEqual(trayMenuTemplate({ running: true }, { ...actions, screenshot: () => {} }, "win32", "zh").map((item) => item.label || item.type),
  ["后台：运行中", "separator", "打开 OpenProgram", "截图", "停止后台"]);
assert.equal(statusLabel({ running: false }, "zh"), "后台：未运行");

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

// The tray's Live Control reaches the window inside the context the
// main-window gate returns.
async function togglesLiveControlInTheMainWindow() {
  const source = main.match(/function createBackgroundTray\(\) \{[\s\S]*?\n\}\n/)[0];
  const win = {};
  const delivered = [];
  let options;
  const context = {
    workerTray: null, Menu: {}, path, __dirname, process: { platform: "darwin" },
    require: (name) => name === "electron" ? {} : { createWorkerTray: (given) => { options = given; return {}; } },
    showMainWindow() {}, ensureMainWindow: async () => ({ id: "main", win }),
    quickEntry: { deliver: async (...message) => { delivered.push(message); return true; } },
  };
  vm.runInNewContext(`${source}createBackgroundTray();`, context);
  options.liveControl();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(delivered.length, 1);
  assert.equal(delivered[0][0], win);
  assert.equal(delivered[0][1], "live-control:toggle-inline");
}

stopsAndRefreshes().then(togglesLiveControlInTheMainWindow).then(followsTheWindowsTaskbar).then(() => console.log("worker tray: ok"));
