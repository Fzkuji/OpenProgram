"use strict";
// The App's own switches: a window kept above the others, and on Windows the
// App started when the user signs in and its entries in the Explorer menu
// (explorer-menu.js).

const fs = require("node:fs");
const path = require("node:path");

/** Under Wayland a program cannot place its own window above others: the user does that in the window's menu. */
function canPinWindows({ platform = process.platform, env = process.env, argv = process.argv } = {}) {
  if (platform !== "linux") return true;
  // Electron is a Wayland program in a Wayland session unless it is started for X11.
  return env.XDG_SESSION_TYPE !== "wayland" || argv.includes("--ozone-platform=x11");
}

const PINS_NAME = "window-pins.json";
const MAX_PINS = 40;

/** The windows that are kept above the others, by their id, which a window
 * has again when it is reopened. */
function createWindowPins({ filePath, fileSystem = fs, available = canPinWindows() }) {
  let ids = [];
  try {
    const stored = JSON.parse(fileSystem.readFileSync(filePath, "utf8")).windows;
    if (Array.isArray(stored)) ids = stored.filter((id) => typeof id === "string").slice(-MAX_PINS);
  } catch { /* none was pinned */ }
  function write(next) {
    ids = next;
    try {
      fileSystem.mkdirSync(path.dirname(filePath), { recursive: true });
      fileSystem.writeFileSync(filePath, `${JSON.stringify({ windows: ids })}\n`, "utf8");
    } catch { /* the pin then lasts as long as the window */ }
  }
  return {
    available,
    has: (id) => Boolean(id) && ids.includes(id),
    /** Forget the pins of windows that cannot come back; else those of old small windows would push out the others. */
    keep(known) {
      const kept = ids.filter((id) => known.includes(id));
      if (kept.length !== ids.length) write(kept);
    },
    /** Keep a window that is made for it above the others. */
    pin(win, id) {
      if (available) win.setAlwaysOnTop(true);
      this.set(id, true);
    },
    set(id, pinned) {
      if (!id || ids.includes(id) === pinned) return;
      write(pinned ? [...ids, id].slice(-MAX_PINS) : ids.filter((other) => other !== id));
    },
  };
}

// The value under HKCU\Software\Microsoft\Windows\CurrentVersion\Run; the
// uninstaller (build/installer.nsh) removes the one of this name.
const LOGIN_ITEM_NAME = "OpenProgram";

/**
 * `appDocumentWindow(event)` is the window whose own App page sent the event,
 * `windowId(win)` the id it keeps when it is opened again.
 * The development App and a source checkout are never started at sign-in.
 */
function registerWindowShellIpc({ ipcMain, app, appDocumentWindow, windowId = () => null, pins = null, explorerMenu = null,
  development = false, platform = process.platform }) {
  const pinnable = pins ? pins.available : canPinWindows({ platform });
  const startsAtLogin = platform === "win32" && app.isPackaged && !development;

  /** Give a window that opens again the pin it had. */
  const restorePin = (win) => {
    if (!win.isDestroyed?.() && !win.isAlwaysOnTop() && pins?.has(windowId(win))) win.setAlwaysOnTop(true);
  };
  if (pinnable && pins) app.on("browser-window-created", (_event, win) => win.once("show", () => restorePin(win)));

  // Asked without a value it answers the state; null: this desktop does not let a program do it.
  ipcMain.handle("window:pin", (event, pinned) => {
    const win = appDocumentWindow(event);
    if (!win) return false;
    if (!pinnable) return null;
    if (typeof pinned === "boolean") {
      win.setAlwaysOnTop(pinned);
      pins?.set(windowId(win), pinned);
    } else restorePin(win);
    return win.isAlwaysOnTop();
  });

  // Also false when the user switched the App off under Task Manager → Startup apps.
  const atLogin = () => Boolean(app.getLoginItemSettings().executableWillLaunchAtLogin);

  // null: this App cannot be started at sign-in.
  ipcMain.handle("app:start-at-login", (event, enabled) => {
    if (!startsAtLogin || !appDocumentWindow(event)) return null;
    if (typeof enabled === "boolean") {
      app.setLoginItemSettings({ openAtLogin: enabled, enabled, name: LOGIN_ITEM_NAME });
    }
    return atLogin();
  });

  // null: this App has no entries in the Explorer menu.
  ipcMain.handle("app:explorer-menu", (event, enabled) => {
    if (!explorerMenu || !appDocumentWindow(event)) return null;
    return typeof enabled === "boolean" ? explorerMenu.set(enabled) : explorerMenu.state();
  });
}

module.exports = { LOGIN_ITEM_NAME, PINS_NAME, canPinWindows, createWindowPins, registerWindowShellIpc };
