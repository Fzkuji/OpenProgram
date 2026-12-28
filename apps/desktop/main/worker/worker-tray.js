"use strict";

// The background worker in the menu bar (macOS) or the notification area
// (Windows, Linux), so it is visible after every window is closed. The
// Assistant and the Butler keep running there, which is why closing a window
// or quitting the App does not stop the worker and asks nothing.
//
// The menu is the system's own: a status line, Open OpenProgram, Take
// Screenshot (main/windows/screenshot.js), Live Control or Stop Live Control
// (main/windows/live-control-bar.js, macOS and Windows), the check boxes for the simple view and for hiding personal
// information (main/app-interface.js), and Stop background. Its icon is a single-colour version of the App icon
// (main/worker/tray/trayTemplate.png, packaged with the main process);
// without that file no tray is created, so nothing appears before the icon
// is approved. Its texts follow the App's language (main/app-language.js). macOS inverts it for a dark menu bar itself; on Windows the
// white trayLight.png takes its place while the taskbar is dark. There a left
// click opens the App, and the menu is on the right button.

const path = require("path");
const fs = require("fs");
const { text } = require("../app-language");

const REFRESH_MS = 10_000;

/** The status line for a worker that answers its health probe, or not. */
function statusLabel(state) {
  return state && state.running ? text("Background: running", "后台：运行中") : text("Background: not running", "后台：未运行");
}

/** The native menu's template for one worker state. */
function trayMenuTemplate(state, actions, platform = process.platform) {
  const interfaceItems = actions.interfaceItems?.() || [];
  return [
    { label: statusLabel(state), enabled: false },
    { type: "separator" },
    { label: text("Open OpenProgram", "打开 OpenProgram"), click: actions.open },
    ...(actions.screenshot ? [{ label: text("Take Screenshot", "截图"), accelerator: actions.screenshotAccelerator?.(), click: actions.screenshot }] : []),
    ...((platform === "darwin" || platform === "win32") && actions.liveControl ? [{
      label: actions.liveControlOn?.() ? text("Stop Live Control", "结束实时控制") : text("Live Control", "实时控制"),
      accelerator: actions.liveControlAccelerator?.(),
      click: actions.liveControl,
    }] : []),
    ...(interfaceItems.length ? [{ type: "separator" }, ...interfaceItems, { type: "separator" }] : []),
    ...(actions.selectionToolbar ? [{
      label: text("Toolbar for Selected Text", "选中文字工具栏"),
      type: "checkbox",
      checked: actions.selectionToolbar.enabled(),
      click: (item) => actions.selectionToolbar.set(item.checked),
    }] : []),
    {
      label: text("Stop background", "停止后台"),
      enabled: Boolean(state && state.running),
      toolTip: text("Stops the background worker and quits OpenProgram", "停止后台 Worker 并退出 OpenProgram"),
      click: actions.stop,
    },
  ];
}

function trayIconPath(iconRoot, darkTaskbar = false) {
  return path.join(iconRoot, darkTaskbar ? "trayLight.png" : "trayTemplate.png");
}

/**
 * Create the tray when its icon exists. `probe()` resolves to
 * `{running}`; `open()` shows the main window; `screenshot()` starts the
 * screenshot tool; `liveControl()` starts or stops Live Control and
 * `liveControlOn()` says which; `interfaceItems()` gives the check boxes of the view and of
 * hiding personal information; `selectionToolbar` reads and sets the switch of the
 * toolbar for selected text (main/windows/selection-toolbar.js); `stop()` stops the worker.
 * Returns `{refresh, destroy}`, or null without an icon.
 */
function createWorkerTray({ Tray, Menu, nativeImage, iconRoot, probe, open, stop, screenshot, screenshotAccelerator, liveControl, liveControlOn, liveControlAccelerator, interfaceItems, selectionToolbar, nativeTheme,
  platform = process.platform, setInterval: every = setInterval, clearInterval: cancel = clearInterval, exists = fs.existsSync }) {
  const icon = trayIconPath(iconRoot);
  if (!exists(icon)) return null;
  // The taskbar follows Windows' own mode, which is set apart from the mode of the apps.
  const darkTaskbar = () => platform === "win32" && Boolean(nativeTheme?.shouldUseDarkColorsForSystemIntegratedUI);
  let dark = darkTaskbar();
  const image = nativeImage.createFromPath(trayIconPath(iconRoot, dark));
  if (platform === "darwin" && image.setTemplateImage) image.setTemplateImage(true);
  const tray = new Tray(image);
  tray.setToolTip("OpenProgram");
  if (platform === "win32") tray.on("click", () => { void open(); });
  const followTaskbar = () => {
    if (darkTaskbar() === dark) return;
    dark = !dark;
    tray.setImage(nativeImage.createFromPath(trayIconPath(iconRoot, dark)));
  };
  nativeTheme?.on?.("updated", followTaskbar);
  let state = { running: false };
  let renderedRunning = null;
  const render = () => {
    renderedRunning = Boolean(state && state.running);
    tray.setContextMenu(Menu.buildFromTemplate(trayMenuTemplate(state, {
      open,
      screenshot,
      screenshotAccelerator,
      liveControl,
      liveControlOn,
      liveControlAccelerator,
      interfaceItems,
      selectionToolbar,
      stop: async () => {
        await stop();
        await refresh();
      },
    }, platform)));
  };
  async function refresh() {
    try {
      state = await probe();
    } catch {
      state = { running: false };
    }
    followTaskbar();
    if (Boolean(state && state.running) !== renderedRunning) render();
    return state;
  }
  render();
  void refresh();
  const timer = every(() => { void refresh(); }, REFRESH_MS);
  return {
    refresh,
    // The screenshot key (Settings → Keyboard shortcuts) or the language changed.
    render,
    destroy() {
      cancel(timer);
      nativeTheme?.removeListener?.("updated", followTaskbar);
      tray.destroy();
    },
  };
}

module.exports = { REFRESH_MS, createWorkerTray, statusLabel, trayIconPath, trayMenuTemplate };
