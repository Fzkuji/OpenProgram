const assert = require("node:assert/strict");
const path = require("node:path");
const { createLiveControlBar, BAR_WIDTH, DEFAULT_HEIGHT, MIN_HEIGHT, MAX_HEIGHT, GUTTER } = require("../../main/windows/live-control-bar");

const windows = [];
class FakeWindow {
  constructor(options) {
    this.options = options;
    this.bounds = { x: options.x, y: options.y, width: options.width, height: options.height };
    this.visible = false;
    this.destroyed = false;
    this.onTopLevel = null;
    this.allWorkspaces = null;
    this.handlers = new Map();
    this.webContents = { id: windows.length + 1 };
    windows.push(this);
  }
  setAlwaysOnTop(_v, level) { this.onTopLevel = level; }
  setVisibleOnAllWorkspaces(flag, opts) { this.allWorkspaces = { flag, opts }; }
  setMenuBarVisibility() {}
  once(event, cb) { this.handlers.set(event, cb); }
  on(event, cb) { this.handlers.set(event, cb); }
  loadURL(url) { this.url = url; return Promise.resolve(); }
  getBounds() { return { ...this.bounds }; }
  setBounds(bounds) { this.bounds = { ...bounds }; }
  showInactive() { this.visible = true; }
  show() { this.visible = true; }
  close() {
    this.destroyed = true;
    this.handlers.get("closed")?.();
  }
  isDestroyed() { return this.destroyed; }
}

const ipcHandlers = new Map();
const ipcListeners = new Map();
const ipcMain = {
  handle: (ch, fn) => ipcHandlers.set(ch, fn),
  on: (ch, fn) => ipcListeners.set(ch, fn),
};

let closedSessions = 0;
const mainSent = [];
let mainFocused = 0;
const mainWin = {
  isDestroyed: () => false,
  isMinimized: () => false,
  getBounds: () => ({ x: 0, y: 25, width: 1200, height: 800 }),
  show: () => {},
  focus: () => { mainFocused += 1; },
  webContents: { send: (ch, payload) => mainSent.push({ ch, payload }) },
};
const bar = createLiveControlBar({
  BrowserWindow: FakeWindow,
  ipcMain,
  path,
  platform: "darwin",
  onCloseSession: () => { closedSessions += 1; },
  targetWindow: () => mainWin,
  screen: {
    getPrimaryDisplay: () => ({ workArea: { x: 0, y: 25, width: 1440, height: 875 } }),
    getDisplayMatching: () => ({ workArea: { x: 0, y: 25, width: 1440, height: 875 } }),
  },
  uiOrigin: () => "http://127.0.0.1:18200",
  ownsPage: (event) => Boolean(event?.trusted),
});

// Untrusted open/toggle refused
assert.equal(ipcHandlers.get("live-control:open-bar")({ trusted: false }), false);
assert.equal(windows.length, 0);

// Trusted open creates bottom-center frameless non-stealing HUD
assert.equal(ipcHandlers.get("live-control:open-bar")({ trusted: true }, { mode: "dry-run" }), true);
assert.equal(windows.length, 1);
const [win] = windows;
assert.equal(win.options.frame, false);
assert.equal(win.options.transparent, true);
assert.equal(win.onTopLevel, "floating");
assert.deepEqual(win.allWorkspaces, { flag: true, opts: { visibleOnFullScreen: true } });
assert.equal(bar.ownsSender({ sender: win.webContents }), true);
assert.equal(bar.ownsSender({ sender: {} }), false);
assert.equal(win.bounds.width, BAR_WIDTH + GUTTER * 2);
assert.equal(win.bounds.height, DEFAULT_HEIGHT + GUTTER * 2);
assert.ok(win.url.endsWith("/menu-overlay/live-control?mode=dry-run"));
win.handlers.get("ready-to-show")();
assert.equal(win.visible, true);

// Single-instance check
assert.equal(ipcHandlers.get("live-control:open-bar")({ trusted: true }), true);
assert.equal(windows.length, 1);
assert.equal(ipcHandlers.get("live-control:is-open")({ trusted: true }), true);

// Resize clamps and keeps bottom edge anchored
const bottomBefore = win.bounds.y + win.bounds.height;
ipcListeners.get("live-control:resize-bar")({ sender: win.webContents }, 200);
assert.equal(win.bounds.height, 200 + GUTTER * 2);
assert.equal(win.bounds.y + win.bounds.height, bottomBefore);

ipcListeners.get("live-control:resize-bar")({ sender: win.webContents }, 9999);
assert.equal(win.bounds.height, MAX_HEIGHT + GUTTER * 2);

ipcListeners.get("live-control:resize-bar")({ sender: win.webContents }, 10);
assert.equal(win.bounds.height, MIN_HEIGHT + GUTTER * 2);

// Untrusted sender cannot resize
const heightBefore = win.bounds.height;
ipcListeners.get("live-control:resize-bar")({ sender: {} }, 250);
assert.equal(win.bounds.height, heightBefore);

// Open target conversation IPC: untrusted rejected, HUD sender focuses main window and emits open-session
assert.equal(ipcHandlers.get("live-control:open-session")({ trusted: false, sender: {} }, "conv_42"), false);
assert.equal(mainSent.length, 0);
assert.equal(ipcHandlers.get("live-control:open-session")({ sender: win.webContents }, ""), false);
assert.equal(ipcHandlers.get("live-control:open-session")({ sender: win.webContents }, "conv_42"), true);
assert.equal(mainFocused, 1);
assert.deepEqual(mainSent, [{ ch: "live-control:open-session", payload: { sessionId: "conv_42" } }]);

// Toggle closes open bar and stops active session cleanly
assert.equal(ipcHandlers.get("live-control:toggle")({ trusted: true }), false);
assert.equal(win.destroyed, true);
assert.equal(bar.isOpen(), false);
assert.equal(closedSessions, 1);

// Non-macOS platform refuses open/toggle
const linuxBar = createLiveControlBar({
  BrowserWindow: FakeWindow,
  ipcMain: { handle() {}, on() {} },
  path,
  platform: "linux",
  screen: { getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1000, height: 800 } }) },
  uiOrigin: () => "http://127.0.0.1:18200",
});
assert.equal(linuxBar.open({ trusted: true }), false);
assert.equal(linuxBar.toggle({ trusted: true }), false);

console.log("live control bar: opened, anchored, workspace-visible, resized, clamped, cleaned up, and platform-gated");
