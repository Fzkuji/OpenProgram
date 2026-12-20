"use strict";

// The background worker in the menu bar (macOS) or the notification area
// (Windows, Linux), so it is visible after every window is closed. The
// Assistant and the Butler keep running there, which is why closing a window
// or quitting the App does not stop the worker and asks nothing.
//
// The menu is the system's own: a status line, Open OpenProgram, Take
// Screenshot (main/windows/screenshot.js) and Stop background. Its icon is a single-colour version of the App icon
// (main/worker/tray/trayTemplate.png, packaged with the main process);
// without that file no tray is created, so nothing appears before the icon
// is approved.

const path = require("path");
const fs = require("fs");

const REFRESH_MS = 10_000;

/** The status line for a worker that answers its health probe, or not. */
function statusLabel(state) {
  if (!state || !state.running) return "Background: not running";
  return "Background: running";
}

/** The native menu's template for one worker state. */
function trayMenuTemplate(state, actions, platform = process.platform) {
  return [
    { label: statusLabel(state), enabled: false },
    { type: "separator" },
    { label: "Open OpenProgram", click: actions.open },
    ...(actions.screenshot ? [{ label: "Take Screenshot", accelerator: actions.screenshotAccelerator?.(), click: actions.screenshot }] : []),
    ...(platform === "darwin" && actions.liveControl ? [{ label: "Live Control", click: actions.liveControl }] : []),
    {
      label: "Stop background",
      enabled: Boolean(state && state.running),
      toolTip: "Stops the background worker and quits OpenProgram",
      click: actions.stop,
    },
  ];
}

function trayIconPath(iconRoot) {
  return path.join(iconRoot, "trayTemplate.png");
}

/**
 * Create the tray when its icon exists. `probe()` resolves to
 * `{running}`; `open()` shows the main window; `screenshot()` starts the
 * screenshot tool; `stop()` stops the worker.
 * Returns `{refresh, destroy}`, or null without an icon.
 */
function createWorkerTray({ Tray, Menu, nativeImage, iconRoot, probe, open, stop, screenshot, screenshotAccelerator, liveControl,
  platform = process.platform, setInterval: every = setInterval, clearInterval: cancel = clearInterval, exists = fs.existsSync }) {
  const icon = trayIconPath(iconRoot);
  if (!exists(icon)) return null;
  const image = nativeImage.createFromPath(icon);
  if (platform === "darwin" && image.setTemplateImage) image.setTemplateImage(true);
  const tray = new Tray(image);
  tray.setToolTip("OpenProgram");
  let state = { running: false };
  const render = () => tray.setContextMenu(Menu.buildFromTemplate(trayMenuTemplate(state, {
    open,
    screenshot,
    screenshotAccelerator,
    liveControl,
    stop: async () => {
      await stop();
      await refresh();
    },
  }, platform)));
  async function refresh() {
    try {
      state = await probe();
    } catch {
      state = { running: false };
    }
    render();
    return state;
  }
  render();
  void refresh();
  const timer = every(() => { void refresh(); }, REFRESH_MS);
  return {
    refresh,
    // The screenshot key changed (Settings → Keyboard shortcuts).
    render,
    destroy() {
      cancel(timer);
      tray.destroy();
    },
  };
}

module.exports = { REFRESH_MS, createWorkerTray, statusLabel, trayIconPath, trayMenuTemplate };
