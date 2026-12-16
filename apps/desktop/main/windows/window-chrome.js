"use strict";

const WINDOWS_TITLEBAR_HEIGHT = 40;
const MACOS_BUTTON_FRAME_HEIGHT = 16;
const lastWindowsOverlay = new WeakMap();
const lastDarwinButtonPos = new WeakMap();

function normalizedZoom(zoom) {
  const value = Number(zoom);
  return Number.isFinite(value) && value > 0 ? value : 1;
}

function macOSButtonPosition(zoom = 1) {
  const inset = Math.max(0, Math.round((WINDOWS_TITLEBAR_HEIGHT * zoom - MACOS_BUTTON_FRAME_HEIGHT) / 2));
  return {
    // The native circle's vertical frame inset is 1 DIP larger than its
    // horizontal inset. Compensate so its visible top and left margins match.
    x: inset + 1,
    y: inset,
  };
}

function windowsTitleBarOverlay(chrome, zoom = 1) {
  return {
    color: "#00000000",
    symbolColor: chrome.text,
    height: Math.max(24, Math.round(WINDOWS_TITLEBAR_HEIGHT * normalizedZoom(zoom))),
  };
}

/** Native-window options that make the product tab strip the title bar.
 *
 * Windows uses Electron's Window Controls Overlay instead of a fully
 * frameless window. That keeps Snap Layouts, resize borders, DWM shadow and
 * accessibility while placing the caption buttons inside our 40px tab row.
 */
function browserWindowChromeOptions(platform, chrome) {
  if (platform === "darwin") {
    return {
      titleBarStyle: "hiddenInset",
      trafficLightPosition: macOSButtonPosition(),
    };
  }
  if (platform === "win32") {
    return {
      titleBarStyle: "hidden",
      titleBarOverlay: windowsTitleBarOverlay(chrome, 1),
      autoHideMenuBar: true,
    };
  }
  return { autoHideMenuBar: true };
}

function applyNativeTitleBarChrome(win, platform, chrome, { onlyIfChanged = false } = {}) {
  if (!win || win.isDestroyed?.()) return;
  if (platform === "darwin") {
    if (win.webContents?.isDestroyed?.()) return;
    const pos = macOSButtonPosition(normalizedZoom(win.webContents?.getZoomFactor?.()));
    const key = `${pos.x}:${pos.y}`;
    if (onlyIfChanged && lastDarwinButtonPos.get(win) === key) return;
    lastDarwinButtonPos.set(win, key);
    win.setWindowButtonPosition?.(pos);
  }
  if (platform === "win32") {
    if (win.webContents?.isDestroyed?.()) return;
    const overlay = windowsTitleBarOverlay(chrome, normalizedZoom(win.webContents?.getZoomFactor?.()));
    const key = `${overlay.symbolColor}:${overlay.height}`;
    if (onlyIfChanged && lastWindowsOverlay.get(win) === key) return;
    lastWindowsOverlay.set(win, key);
    // Keep the application menu for keyboard accelerators, but never spend a
    // permanent second row on File/Edit/View/Window. Scale overlay height with
    // renderer zoom so Windows caption controls stay aligned to the 40px tab row.
    win.setMenuBarVisibility?.(false);
    win.setTitleBarOverlay?.(overlay);
  }
  if (platform === "linux") {
    // Accelerators keep working from the hidden application menu.
    win.setMenuBarVisibility?.(false);
  }
}

function registerNativeTitleBarIpc({ ipcMain, BrowserWindow, platform, getChrome }) {
  if (platform !== "darwin" && platform !== "win32") return;
  ipcMain.on("window:sync-chrome", (event) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    // Overlay views and subframes must not reposition their host window.
    if (!win || win.webContents !== event.sender || event.senderFrame !== event.sender.mainFrame) return;
    applyNativeTitleBarChrome(win, platform, getChrome(), { onlyIfChanged: true });
  });
}

module.exports = {
  WINDOWS_TITLEBAR_HEIGHT,
  windowsTitleBarOverlay,
  browserWindowChromeOptions,
  applyNativeTitleBarChrome,
  registerNativeTitleBarIpc,
};
