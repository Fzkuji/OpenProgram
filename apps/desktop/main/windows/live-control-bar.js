// Floating bottom-center HUD window for Live Control.
//
// Frameless, transparent, always-on-top ("floating"), visible across macOS
// Spaces and full-screen workspaces, and shown without stealing focus
// (showInactive) so the user stays in their current app while speaking,
// watching step chips, or answering confirmation countdowns.
const { systemDarkArgument } = require("./system-appearance");

const BAR_WIDTH = 560;
const DEFAULT_HEIGHT = 76;
const MIN_HEIGHT = 64;
const MAX_HEIGHT = 340;
const GUTTER = 24;
const BOTTOM_MARGIN = 12;

function createLiveControlBar({
  BrowserWindow,
  ipcMain,
  path,
  screen,
  uiOrigin,
  ownsPage = () => true,
  targetWindow = () => null,
  ensureMainWindow = null,
  onCloseSession = null,
  platform = process.platform,
}) {
  let bar = null;
  let closingBar = null;
  let currentHeight = DEFAULT_HEIGHT;
  let currentZoom = 1;

  function isOpen() {
    return Boolean(bar && !bar.isDestroyed());
  }

  function anchorBounds(area, height, zoom) {
    const winWidth = Math.round((BAR_WIDTH + GUTTER * 2) * zoom);
    const winHeight = Math.round((height + GUTTER * 2) * zoom);
    return {
      width: winWidth,
      height: winHeight,
      x: Math.round(area.x + (area.width - winWidth) / 2),
      y: Math.round(area.y + area.height - winHeight + GUTTER * zoom - BOTTOM_MARGIN),
    };
  }

  function open(event, options = {}) {
    if (platform !== "darwin") return false;
    if (isOpen()) {
      if (typeof bar.showInactive === "function") bar.showInactive();
      return true;
    }
    const nearWin = event?.sender ? BrowserWindow.fromWebContents(event.sender) : targetWindow();
    const near = nearWin && !nearWin.isDestroyed?.() ? nearWin.getBounds() : null;
    const display = near ? screen.getDisplayMatching(near) : screen.getPrimaryDisplay();
    const area = display.workArea;
    currentZoom = Number(event?.sender?.getZoomFactor?.()) || 1;
    currentHeight = DEFAULT_HEIGHT;
    const bounds = anchorBounds(area, currentHeight, currentZoom);

    const query = new URLSearchParams();
    if (typeof options?.mode === "string" && options.mode) query.set("mode", options.mode);
    if (typeof options?.targetApp === "string" && options.targetApp) query.set("targetApp", options.targetApp);
    if (typeof options?.sessionId === "string" && options.sessionId.trim()) {
      query.set("sessionId", options.sessionId.trim());
    }
    const suffix = query.toString() ? `?${query.toString()}` : "";

    const win = new BrowserWindow({
      ...bounds,
      frame: false,
      transparent: true,
      resizable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      hasShadow: false,
      alwaysOnTop: true,
      show: false,
      webPreferences: {
        preload: path.join(__dirname, "..", "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        additionalArguments: [
          "--openprogram-window-id=live-control-bar",
          "--openprogram-surface=live-control-bar",
          systemDarkArgument(),
        ],
      },
    });
    win.setAlwaysOnTop(true, "floating");
    if (platform === "darwin" && typeof win.setVisibleOnAllWorkspaces === "function") {
      win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    }
    if (typeof win.setMenuBarVisibility === "function") win.setMenuBarVisibility(false);
    bar = win;
    win.once("ready-to-show", () => {
      if (!win.isDestroyed()) {
        if (typeof win.showInactive === "function") win.showInactive();
        else win.show();
      }
    });
    win.on("closed", () => {
      if (bar === win) bar = null;
      if (closingBar === win) closingBar = null;
      if (typeof onCloseSession === "function") {
        try { void onCloseSession(); } catch { /* best-effort cleanup */ }
      }
    });
    win.loadURL(`${uiOrigin()}/menu-overlay/live-control${suffix}`).catch(() => {});
    return true;
  }

  function close() {
    const win = bar;
    bar = null;
    if (win && !win.isDestroyed()) {
      closingBar = win;
      win.close();
    } else if (typeof onCloseSession === "function") {
      try { void onCloseSession(); } catch { /* best-effort cleanup */ }
    }
    return true;
  }

  function toggle(event, options) {
    if (platform !== "darwin") return false;
    if (isOpen()) {
      close();
      return false;
    }
    open(event, options);
    return true;
  }

  function resize(height) {
    if (!isOpen()) return false;
    const numeric = Number(height);
    if (!Number.isFinite(numeric)) return false;
    const clamped = Math.max(MIN_HEIGHT, Math.min(MAX_HEIGHT, Math.round(numeric)));
    if (clamped === currentHeight) return true;
    currentHeight = clamped;
    const oldBounds = bar.getBounds();
    const newWinHeight = Math.round((currentHeight + GUTTER * 2) * currentZoom);
    const newY = Math.round(oldBounds.y + oldBounds.height - newWinHeight);
    bar.setBounds({ x: oldBounds.x, y: newY, width: oldBounds.width, height: newWinHeight });
    return true;
  }

  function openSession(sessionId) {
    const sid = typeof sessionId === "string" ? sessionId.trim() : "";
    if (!sid) return false;
    const deliver = (target) => {
      if (!target || target.isDestroyed?.()) return false;
      if (target.isMinimized?.()) target.restore();
      target.show?.();
      target.focus?.();
      target.webContents?.send?.("live-control:open-session", { sessionId: sid });
      return true;
    };
    const existing = typeof targetWindow === "function" ? targetWindow() : null;
    if (existing && !existing.isDestroyed?.()) return deliver(existing);
    if (typeof ensureMainWindow === "function") {
      return Promise.resolve(ensureMainWindow()).then(deliver, () => false);
    }
    return false;
  }

  const fromBar = (event) => Boolean(isOpen() && event?.sender === bar.webContents);
  const ownsSender = (event) => Boolean(
    fromBar(event)
    || (closingBar && !closingBar.isDestroyed() && event?.sender === closingBar.webContents)
  );

  ipcMain.handle("live-control:open-bar", (event, options) => {
    if (!ownsPage(event)) return false;
    return open(event, options);
  });
  ipcMain.handle("live-control:toggle", (event, options) => {
    if (!ownsPage(event)) return false;
    return toggle(event, options);
  });
  ipcMain.handle("live-control:is-open", (event) => {
    if (!ownsPage(event) && !fromBar(event)) return false;
    return isOpen();
  });
  ipcMain.handle("live-control:open-session", (event, sessionId) => {
    if (!ownsPage(event) && !fromBar(event)) return false;
    return openSession(sessionId);
  });
  ipcMain.on("live-control:close-bar", (event) => {
    if (!ownsPage(event) && !fromBar(event)) return;
    close();
  });
  ipcMain.on("live-control:resize-bar", (event, height) => {
    if (!fromBar(event)) return;
    resize(height);
  });

  return { open, close, toggle, resize, isOpen, openSession, ownsSender };
}

module.exports = {
  BAR_WIDTH,
  DEFAULT_HEIGHT,
  MIN_HEIGHT,
  MAX_HEIGHT,
  GUTTER,
  createLiveControlBar,
};
