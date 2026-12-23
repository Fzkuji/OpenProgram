"use strict";
// The App's own switches in Windows: a window kept above the others, and the
// App started when the user signs in. Elsewhere neither is offered.

// The value under HKCU\Software\Microsoft\Windows\CurrentVersion\Run; the
// uninstaller (build/installer.nsh) removes the one of this name.
const LOGIN_ITEM_NAME = "OpenProgram";

/**
 * `appDocumentWindow(event)` is the window whose own App page sent the event.
 * The development App and a source checkout are never started at sign-in.
 */
function registerWindowShellIpc({ ipcMain, app, appDocumentWindow, development = false, platform = process.platform }) {
  const windows = platform === "win32";
  const startsAtLogin = windows && app.isPackaged && !development;

  // Asked without a value it answers the state; the pin lasts as long as the window.
  ipcMain.handle("window:pin", (event, pinned) => {
    const win = appDocumentWindow(event);
    if (!windows || !win) return false;
    if (typeof pinned === "boolean") win.setAlwaysOnTop(pinned);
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
}

module.exports = { LOGIN_ITEM_NAME, registerWindowShellIpc };
