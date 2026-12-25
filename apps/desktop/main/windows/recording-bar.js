// The floating bar of a demonstration recording.
//
// A window asks for the bar when the worker has started a recording. The
// bar is a small frameless window above every other window; the window
// that asked is minimized so the user can work in other apps. A recording
// of the App's browser (`browser`) leaves that window where it is, since the
// work is done in its web tabs, and records those (webtab-recorder.js) for
// as long as the bar is open. When the bar reports the result (stopped or
// discarded) it closes, the asking window comes back and hears the result on
// "recording:finished".
const { text } = require("../app-language");
const { systemDarkArgument } = require("./system-appearance");

// The bar's own size, and the transparent room around it for the popover
// shadow (the menus' GUTTER); the page centres the bar in the window.
const BAR_WIDTH = 340;
const BAR_HEIGHT = 44;
const GUTTER = 24;
const WIN_WIDTH = BAR_WIDTH + GUTTER * 2;
const WIN_HEIGHT = BAR_HEIGHT + GUTTER * 2;

function createRecordingBar({ BrowserWindow, ipcMain, path, screen, uiOrigin, ownsPage = () => true, pages = null }) {
  let bar = null;
  let owner = null;      // the webContents that opened the bar
  let ownerWindow = null;

  /** The window that asked, or another one of the App when it was closed meanwhile. */
  function receiver() {
    if (owner && !owner.isDestroyed()) return [owner, ownerWindow];
    const other = BrowserWindow.getAllWindows?.().find((win) => win !== bar && !win.isDestroyed() && ownsPage({ sender: win.webContents }));
    return other ? [other.webContents, other] : [null, null];
  }

  function deliver(result) {
    const [target, win] = receiver();
    owner = null;
    ownerWindow = null;
    pages?.stop();
    if (win && !win.isDestroyed()) {
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
    }
    target?.send("recording:finished", result);
  }

  function close() {
    const win = bar;
    bar = null;
    if (win && !win.isDestroyed()) win.close();
  }

  function open(event, options) {
    const id = String(options?.id || "");
    if (!/^[0-9a-f]{6,32}$/.test(id)) return false;
    if (bar && !bar.isDestroyed()) return false;
    const browser = options?.browser === true;
    if (browser && !pages) return false;
    owner = event.sender;
    ownerWindow = BrowserWindow.fromWebContents(event.sender);
    const near = ownerWindow && !ownerWindow.isDestroyed() ? ownerWindow.getBounds() : null;
    const display = near ? screen.getDisplayMatching(near) : screen.getPrimaryDisplay();
    const area = display.workArea;
    // The bar renders at the App's zoom (same origin), so the window grows with it.
    const zoom = Number(event.sender.getZoomFactor?.()) || 1;
    const winWidth = Math.round(WIN_WIDTH * zoom);
    const winHeight = Math.round(WIN_HEIGHT * zoom);
    const query = new URLSearchParams({
      id,
      max: String(Math.max(1, Number(options?.maxSeconds) || 600)),
      mic: options?.mic ? "1" : "0",
      device: String(options?.deviceId || ""),
      ...(browser ? { browser: "1" } : {}),
    });
    // At the top of the screen; over the App it is at the window's lower edge, clear of the tabs and the toolbar.
    const x = browser && near ? near.x + (near.width - winWidth) / 2 : area.x + (area.width - winWidth) / 2;
    const y = browser && near
      ? Math.min(near.y + near.height, area.y + area.height) - winHeight + 8 : area.y + 12 - GUTTER * zoom;
    const win = new BrowserWindow({
      width: winWidth,
      height: winHeight,
      x: Math.round(x),
      y: Math.round(y),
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
          "--openprogram-window-id=recording-bar",
          "--openprogram-surface=recording-bar",
          systemDarkArgument(),
        ],
      },
    });
    win.setAlwaysOnTop(true, "floating");
    if (typeof win.setMenuBarVisibility === "function") win.setMenuBarVisibility(false);
    bar = win;
    win.once("ready-to-show", () => {
      if (!win.isDestroyed()) win.showInactive();
      if (!browser && ownerWindow && !ownerWindow.isDestroyed()) ownerWindow.minimize();
    });
    win.on("closed", () => {
      if (bar === win) bar = null;
      // Closed without a result (crash, quit): bring the window back anyway.
      if (owner) deliver({ id, summary: null, error: text("The recording bar closed.", "录制条已关闭。") });
    });
    if (browser) pages.start(id);
    win.loadURL(`${uiOrigin()}/menu-overlay/recording-bar?${query}`).catch(() => {});
    return true;
  }

  ipcMain.handle("recording:open-bar", (event, options) => {
    if (!ownsPage(event)) return false;
    return open(event, options);
  });
  // Whether a bar is open anywhere in the App: a recording without one was left behind by an App that ended.
  ipcMain.handle("recording:bar-open", (event) => ownsPage(event) && Boolean(bar && !bar.isDestroyed()));
  // Stop from the App itself, by the command palette or the Routines tab: the bar ends the recording as its own button does.
  ipcMain.handle("recording:ask-stop", (event) => {
    if (!ownsPage(event) || !bar || bar.isDestroyed()) return false;
    bar.webContents.send("recording:stop-asked");
    return true;
  });
  // The bar asks for this before it stops the recording: the last steps are still on their way.
  ipcMain.handle("recording:flush", async (event) => {
    if (bar && !bar.isDestroyed() && event.sender === bar.webContents) await pages?.flush();
    return true;
  });
  ipcMain.on("recording:finish", (event, result) => {
    if (!bar || bar.isDestroyed() || event.sender !== bar.webContents) return;
    const summary = result && typeof result === "object" ? result : {};
    deliver({
      id: String(summary.id || ""),
      summary: summary.summary && typeof summary.summary === "object" ? summary.summary : null,
      ...(summary.error ? { error: String(summary.error).slice(0, 500) } : {}),
    });
    close();
  });
}

module.exports = { createRecordingBar };
