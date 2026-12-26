const assert = require("node:assert/strict");
const path = require("node:path");
const {
  createLiveControlBar,
  BAR_WIDTH,
  DEFAULT_HEIGHT,
  MIN_HEIGHT,
  MAX_HEIGHT,
  MIN_DESKTOP_VIEWPORT_WIDTH,
  LIVE_STRIP_HEADROOM,
  FLOATING_BOTTOM_INSET,
  GUTTER,
} = require("../../main/windows/live-control-bar");

const windows = [];
class FakeWindow {
  constructor(options) {
    this.options = options;
    this.bounds = { x: options.x, y: options.y, width: options.width, height: options.height };
    this.visible = false;
    this.opacity = 1;
    this.destroyed = false;
    this.onTopLevel = null;
    this.allWorkspaces = null;
    this.handlers = new Map();
    this.wcHandlers = new Map();
    this.sent = [];
    this.positionCalls = [];
    this.zoomFactor = 1;
    this.webContents = {
      id: windows.length + 1,
      setZoomFactor: (z) => { this.zoomFactor = z; },
      on: (event, cb) => { this.wcHandlers.set(event, cb); },
      send: (ch, payload) => { this.sent.push({ ch, payload }); },
    };
    windows.push(this);
  }
  setAlwaysOnTop(_v, level) { this.onTopLevel = level; }
  setContentProtection(value) { this.contentProtected = value; }
  setVisibleOnAllWorkspaces(flag, opts) { this.allWorkspaces = { flag, opts }; }
  setMenuBarVisibility() {}
  once(event, cb) { this.handlers.set(event, cb); }
  on(event, cb) { this.handlers.set(event, cb); }
  loadURL(url) { this.url = url; return Promise.resolve(); }
  getBounds() { return { ...this.bounds }; }
  setBounds(bounds) { this.bounds = { ...bounds }; }
  setPosition(x, y) {
    this.positionCalls.push({ x, y });
    this.bounds = { ...this.bounds, x, y };
  }
  setOpacity(v) { this.opacity = v; }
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
const mainEvents = [];
let mainFocused = 0;
let mainHidden = 0;
let mainShown = 0;
let mainOpacity = 1;
const mainWin = {
  isDestroyed: () => false,
  isMinimized: () => false,
  getBounds: () => ({ x: 100, y: 50, width: 1200, height: 800 }),
  getContentBounds: () => ({ x: 100, y: 50, width: 1200, height: 800 }),
  setOpacity: (v) => { mainOpacity = v; mainEvents.push({ op: "opacity", v }); },
  hide: () => { mainHidden += 1; mainEvents.push({ op: "hide" }); },
  showInactive: () => { mainShown += 1; mainEvents.push({ op: "showInactive", opacity: mainOpacity }); },
  show: () => { mainShown += 1; mainEvents.push({ op: "show", opacity: mainOpacity }); },
  focus: () => { mainFocused += 1; mainEvents.push({ op: "focus", opacity: mainOpacity }); },
  webContents: { send: (ch, payload) => mainSent.push({ ch, payload }) },
};
const bar = createLiveControlBar({
  BrowserWindow: FakeWindow,
  ipcMain,
  path,
  platform: "darwin",
  morphMs: 0,
  fadeMs: 0,
  readyFallbackMs: 5000,
  onCloseSession: () => { closedSessions += 1; },
  microphoneGranted: () => true,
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

// Frameless floating Composer continuous handoff:
// - `ready-to-show` MUST NOT hide mainWin before renderer signals `floating-ready`
// - exact 1:1 coordinate alignment (0px shift horizontally and vertically)
// - handoff IPC carries draft text & minHeight only to the floating window
// - `exit-floating` glides back, fades mainWin 0->1 underneath, syncs draft, then closes
const shownBefore = mainShown;
assert.equal(ipcHandlers.get("live-control:enter-floating")({ trusted: false }), false);
assert.equal(
  ipcHandlers.get("live-control:enter-floating")(
    { trusted: true },
    {
      sessionId: "conv_99",
      windowId: "second",
      draftKey: "conv_99",
      draftText: "open Safari and search",
      composerBounds: { x: 300, y: 620, width: 794, height: 150, clientLeft: 200, clientTop: 570, clientBottom: 708 },
    },
  ),
  true,
);
const floatWin = windows[windows.length - 1];
assert.ok(floatWin.url.endsWith("/menu-overlay/live-composer?sessionId=conv_99&width=794"));
assert.equal(floatWin.bounds.width, 794 + GUTTER * 2);
assert.equal(floatWin.options.frame, false);
assert.equal(floatWin.options.transparent, true);
assert.equal(floatWin.options.webPreferences.backgroundThrottling, false);
// Exact 1:1 overlap before reveal:
// left = contentBounds.x(100) + clientLeft(200) = 300; sidePadPx = 24 -> win.x = 276
assert.equal(floatWin.bounds.x, 100 + 200 - GUTTER);
// bottom of controlsRow = contentBounds.y(50) + clientBottom(708) = 758 -> win bottom = 758 + 24 = 782
assert.equal(floatWin.bounds.y + floatWin.bounds.height, 50 + 708 + FLOATING_BOTTOM_INSET);
// Height includes pre-allocated strip headroom
assert.equal(floatWin.bounds.height, 150 + LIVE_STRIP_HEADROOM + GUTTER * 2);

// Handoff IPC gated to floating window only
assert.equal(ipcHandlers.get("live-control:get-handoff")({ sender: {} }), null);
const handoff = ipcHandlers.get("live-control:get-handoff")({ sender: floatWin.webContents });
assert.equal(handoff.sessionId, "conv_99");
assert.equal(handoff.draftText, "open Safari and search");
assert.equal(handoff.windowId, "second");
assert.equal(handoff.microphoneGranted, true, "the page listens at once only where the system allows it already");
assert.equal(handoff.minHeight, 150 + LIVE_STRIP_HEADROOM);

// `ready-to-show` MUST NOT hide main window or show blank floating window
floatWin.handlers.get("ready-to-show")();
assert.equal(floatWin.visible, false, "floating window must wait for live-control:floating-ready before showing");
assert.equal(mainHidden, 0, "main window must stay visible until floating Composer is hydrated and painted");

// Renderer signals `live-control:floating-ready` after hydration + 2x rAF paint
ipcListeners.get("live-control:floating-ready")({ sender: floatWin.webContents });
assert.equal(floatWin.visible, true);
assert.ok(floatWin.sent.some((m) => m.ch === "live-control:floating-revealed"));
assert.equal(mainHidden, 1);
assert.equal(mainOpacity, 1, "mainWin opacity resets to 1 after hiding");

// Live draft sync + smooth exit-floating returns updated draft to main window
ipcListeners.get("live-control:sync-draft")(
  { sender: floatWin.webContents },
  { draftKey: "conv_99", draftText: "open Safari and check tabs" },
);
mainEvents.length = 0;
assert.equal(
  ipcHandlers.get("live-control:exit-floating")(
    { sender: floatWin.webContents },
    { draftKey: "conv_99", draftText: "open Safari and check tabs!", reason: "double_escape" },
  ),
  true,
);
assert.ok(floatWin.sent.some((m) => m.ch === "live-control:floating-exiting"));
assert.equal(floatWin.destroyed, true);
assert.equal(mainShown, shownBefore + 1);
assert.equal(mainOpacity, 1);
const exitMsg = mainSent.find((m) => m.ch === "live-control:floating-exited");
assert.deepEqual(exitMsg?.payload, { draftKey: "conv_99", draftText: "open Safari and check tabs!", reason: "double_escape" });

// A page Live Control opened brings the main window back behind the bar, without the keyboard; the end of the
// session then leaves it as it is instead of fading it in once more.
assert.equal(ipcHandlers.get("live-control:show-page")({ trusted: true, sender: mainWin.webContents }), false, "no bar is open");
ipcHandlers.get("live-control:enter-floating")({ trusted: true }, { sessionId: "conv_page" });
const pageBar = windows[windows.length - 1];
ipcListeners.get("live-control:floating-ready")({ sender: pageBar.webContents });
FakeWindow.fromWebContents = (contents) => (contents === mainWin.webContents ? mainWin : null);
const focusedBefore = mainFocused;
mainEvents.length = 0;
assert.equal(ipcHandlers.get("live-control:show-page")({ sender: mainWin.webContents }), false);
assert.equal(ipcHandlers.get("live-control:show-page")({ trusted: true, sender: mainWin.webContents }), true);
assert.equal(mainFocused, focusedBefore);
assert.deepEqual(mainEvents, [{ op: "opacity", v: 1 }, { op: "showInactive", opacity: 1 }]);
ipcHandlers.get("live-control:exit-floating")({ sender: pageBar.webContents });
assert.ok(mainEvents.every((event) => event.op !== "opacity" || event.v === 1), "the window must not blink");
delete FakeWindow.fromWebContents;

// Early cancel before `floating-ready`: main window NEVER hides or blinks, draft preserved
const hiddenBeforeCancel = mainHidden;
assert.equal(
  ipcHandlers.get("live-control:enter-floating")(
    { trusted: true },
    { sessionId: "conv_early", draftKey: "conv_early", draftText: "keep me", composerBounds: { x: 200, y: 600, width: 780, height: 140 } },
  ),
  true,
);
const earlyWin = windows[windows.length - 1];
assert.equal(ipcHandlers.get("live-control:exit-floating")({ trusted: true }), true);
assert.equal(earlyWin.destroyed, true);
assert.equal(mainHidden, hiddenBeforeCancel);
assert.equal(mainOpacity, 1);

// Narrow composer + zoomed main window + provisional draftKey:
// preserves exact box width via ?width=, passes ?draftKey=, syncs zoomFactor,
// keeps CSS viewport >= 780px (> 760px phone breakpoint), and aligns at exact zoom coordinates
assert.equal(
  ipcHandlers.get("live-control:enter-floating")(
    { trusted: true, sender: { getZoomFactor: () => 0.8 } },
    {
      draftKey: "local_draft_1",
      draftText: "multiline\ndraft",
      composerBounds: { x: 200, y: 600, width: 620, height: 240, clientLeft: 200, clientTop: 460, clientBottom: 688 },
    },
  ),
  true,
);
const narrowFloatWin = windows[windows.length - 1];
assert.ok(narrowFloatWin.url.includes("draftKey=local_draft_1"));
assert.ok(narrowFloatWin.url.includes("width=620"));
assert.equal(narrowFloatWin.zoomFactor, 0.8);
assert.ok(
  Math.round(narrowFloatWin.bounds.width / 0.8) >= MIN_DESKTOP_VIEWPORT_WIDTH,
  `CSS viewport must stay >= ${MIN_DESKTOP_VIEWPORT_WIDTH}px so phone.css never triggers`,
);
// Multi-line draft height pre-allocated so 0 clipping on frame 0
assert.equal(
  narrowFloatWin.bounds.height,
  Math.round((240 + LIVE_STRIP_HEADROOM + GUTTER * 2) * 0.8),
);
// Unexpected close (Cmd+W) still restores main window cleanly with draft
ipcListeners.get("live-control:floating-ready")({ sender: narrowFloatWin.webContents });
narrowFloatWin.close();
assert.equal(mainOpacity, 1);
assert.ok(
  mainSent.some((m) => m.ch === "live-control:floating-exited" && m.payload?.draftKey === "local_draft_1" && m.payload?.draftText === "multiline\ndraft"),
);

// Async crossfade test: verify mainWin fades 0 -> 1 BEFORE floatWin closes on exit
const asyncMainOps = [];
let asyncMainOpacity = 1;
const asyncMain = {
  isDestroyed: () => false,
  isMinimized: () => false,
  getBounds: () => ({ x: 0, y: 25, width: 1200, height: 800 }),
  getContentBounds: () => ({ x: 0, y: 25, width: 1200, height: 800 }),
  setOpacity: (v) => { asyncMainOpacity = v; asyncMainOps.push(`opacity:${v.toFixed(2)}`); },
  hide: () => { asyncMainOps.push("hide"); },
  showInactive: () => { asyncMainOps.push("showInactive"); },
  show: () => { asyncMainOps.push("show"); },
  focus: () => { asyncMainOps.push("focus"); },
  webContents: { send: () => {} },
};
const asyncHandlers = new Map();
const asyncListeners = new Map();
createLiveControlBar({
  BrowserWindow: FakeWindow,
  ipcMain: {
    handle: (ch, fn) => asyncHandlers.set(ch, fn),
    on: (ch, fn) => asyncListeners.set(ch, fn),
  },
  path,
  platform: "darwin",
  morphMs: 20,
  fadeMs: 32,
  readyFallbackMs: 5000,
  targetWindow: () => asyncMain,
  screen: {
    getPrimaryDisplay: () => ({ workArea: { x: 0, y: 25, width: 1440, height: 875 } }),
    getDisplayMatching: () => ({ workArea: { x: 0, y: 25, width: 1440, height: 875 } }),
  },
  uiOrigin: () => "http://127.0.0.1:18200",
  ownsPage: (event) => Boolean(event?.trusted),
});

// Linux, where nothing operates the desktop, refuses open/toggle/enterFloating
const linuxBar = createLiveControlBar({
  BrowserWindow: FakeWindow,
  ipcMain: { handle() {}, on() {} },
  path,
  platform: "linux",
  screen: { getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1000, height: 800 } }) },
  uiOrigin: () => "http://127.0.0.1:18200",
});
assert.equal(linuxBar.open({ trusted: true }), false);
assert.equal(linuxBar.enterFloating({ trusted: true }), false);
assert.equal(linuxBar.toggle({ trusted: true }), false);

(async () => {
  assert.equal(
    asyncHandlers.get("live-control:enter-floating")(
      { trusted: true },
      { sessionId: "conv_async", composerBounds: { x: 200, y: 600, width: 800, height: 150 } },
    ),
    true,
  );
  const asyncFloat = windows[windows.length - 1];
  asyncListeners.get("live-control:floating-ready")({ sender: asyncFloat.webContents });
  // Wait for fade-out + glide to complete, longer on a busy computer
  for (const until = Date.now() + 5000; !asyncMainOps.includes("hide") && Date.now() < until;) {
    await new Promise((r) => setTimeout(r, 10));
  }
  assert.ok(asyncMainOps.includes("hide"), "main window hides after opacity fade-out");
  assert.equal(asyncMainOpacity, 1, "main window opacity resets to 1 after hide");
  assert.ok(asyncFloat.positionCalls.length > 0, "glide uses setPosition() for zero backing-store reallocation");

  asyncMainOps.length = 0;
  asyncHandlers.get("live-control:exit-floating")({ sender: asyncFloat.webContents });
  // Immediately after starting exit, floatWin MUST still be open (never disappears early)
  assert.equal(asyncFloat.destroyed, false, "floating window must stay painted during return glide & crossfade");
  await new Promise((r) => setTimeout(r, 120));
  assert.equal(asyncFloat.destroyed, true, "floating window closes once main window reaches full opacity");
  assert.equal(asyncMainOpacity, 1);
  assert.ok(asyncMainOps.includes("opacity:0.00"), "main window restores at opacity 0 underneath floating Composer");
  assert.ok(asyncMainOps.indexOf("showInactive") < asyncMainOps.indexOf("focus"), "main window fades in underneath before focusing");

  // With no App window, the conversation opens in the window the main-window
  // gate makes, which it returns inside a context.
  const gateHandlers = new Map();
  const createdWin = { isDestroyed: () => false };
  const delivered = [];
  createLiveControlBar({
    BrowserWindow: FakeWindow, path, platform: "darwin", screen: {}, uiOrigin: () => "http://127.0.0.1:18200",
    ipcMain: { handle: (ch, fn) => gateHandlers.set(ch, fn), on: () => {} },
    ownsPage: () => true, targetWindow: () => null,
    ensureMainWindow: async () => ({ id: "main", win: createdWin }),
    deliver: async (...message) => { delivered.push(message); return true; },
  });
  assert.equal(await gateHandlers.get("live-control:open-session")({ sender: {} }, "conv_7"), true);
  assert.equal(delivered[0][0], createdWin);
  assert.deepEqual(delivered[0].slice(1), ["live-control:open-session", { sessionId: "conv_7" }]);

  // Windows: above the border and full-screen programs, out of the model's
  // pictures. The tray and the shortcut start it in the conversation shown
  // and end the session before the bar has gone back.
  const winSent = [];
  const states = [];
  const order = [];
  const keys = new Map();
  const winHandlers = new Map();
  const winBar = createLiveControlBar({
    BrowserWindow: FakeWindow, path, platform: "win32", uiOrigin: () => "http://127.0.0.1:18200", morphMs: 0, fadeMs: 0,
    ipcMain: { handle: (ch, fn) => winHandlers.set(ch, fn), on: () => {} },
    screen: {
      getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1707, height: 920 } }),
      getDisplayMatching: () => ({ workArea: { x: 0, y: 0, width: 1707, height: 920 } }),
    },
    ownsPage: () => true, targetWindow: () => null, onCloseSession: () => { order.push("stopped"); },
    ensureMainWindow: async () => ({ id: "main", win: createdWin }),
    deliver: async (...message) => { winSent.push(message); return true; },
    onChange: (open) => { states.push(open); if (!open) order.push("closed"); },
    globalShortcut: { register: (key, run) => Boolean(keys.set(key, run)), unregister: (key) => keys.delete(key) },
  });
  assert.equal(winBar.registerShortcut("F8"), true);
  keys.get("F8")();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(winSent, [[createdWin, "live-control:toggle-inline"]]);
  assert.equal(winHandlers.get("live-control:enter-floating")({ sender: {} }, {}), true);
  const winFloat = windows.at(-1);
  assert.equal(winFloat.onTopLevel, "screen-saver");
  assert.equal(winFloat.contentProtected, true);
  assert.equal(winFloat.allWorkspaces, null);
  assert.equal(await winBar.startOrStop(), false);
  assert.equal(winFloat.destroyed, true);
  assert.deepEqual(states, [true, false]);
  assert.deepEqual(order.slice(0, 2), ["stopped", "closed"]);
  winBar.registerShortcut(null);
  assert.equal(keys.size, 0);

  // A second window that starts it while the bar is open is told of the end too, or its input box would go on
  // belonging to a session that is over. A bar whose page crashes closes, which ends the session.
  const told = [];
  const other = { send: (channel) => told.push(channel) };
  assert.equal(winHandlers.get("live-control:enter-floating")({ sender: {} }, {}), true);
  assert.equal(winHandlers.get("live-control:enter-floating")({ sender: other }, {}), true);
  const crashing = windows.at(-1);
  crashing.destroy = () => crashing.close();
  assert.deepEqual(told, []);
  order.length = 0;
  crashing.wcHandlers.get("render-process-gone")();
  assert.deepEqual(told, ["live-control:floating-exited"]);
  assert.deepEqual(order, ["closed", "stopped"]);
  assert.equal(winBar.isOpen(), false);

  console.log("live control bar: continuous morph, 1:1 geometry, ready handshake, crossfade, draft sync, zoom/viewport guard, and platform gate OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
