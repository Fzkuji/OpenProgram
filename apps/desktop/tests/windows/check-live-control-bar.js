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
  readyFallbackMs: 5000,
  onCloseSession: () => { closedSessions += 1; },
  microphoneGranted: () => true,
  targetWindow: () => mainWin,
  screen: {
    getDisplayNearestPoint: (point) => ({ workArea: { x: point.x >= 1440 ? 1440 : 0, y: 25, width: 1440, height: 875 } }),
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
const spaces = { flag: true, opts: { visibleOnFullScreen: true, skipTransformProcessType: true } };
assert.deepEqual(win.allWorkspaces, spaces, "joining all Spaces must not briefly hide the app and Dock");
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
assert.equal(floatWin.bounds.width, 900 + GUTTER * 2, "the native surface fits both endpoints without resizing");
assert.deepEqual(floatWin.allWorkspaces, spaces, "creating the first composer must not hide the original");
assert.equal(floatWin.options.frame, false);
assert.equal(floatWin.options.transparent, true);
assert.equal(floatWin.options.webPreferences.backgroundThrottling, false);
// Exact 1:1 overlap before reveal:
assert.equal(floatWin.bounds.x + (floatWin.bounds.width - 794) / 2, 100 + 200);
// bottom of controlsRow = contentBounds.y(50) + clientBottom(708) = 758 -> win bottom = 758 + 24 = 782
assert.equal(floatWin.bounds.y + floatWin.bounds.height, 50 + 708 + FLOATING_BOTTOM_INSET);
// Height includes pre-allocated strip headroom
assert.equal(floatWin.bounds.height, 150 + LIVE_STRIP_HEADROOM + GUTTER * 2);

// Handoff IPC gated to floating window only
assert.equal(ipcHandlers.get("live-control:get-handoff")({ sender: {} }), null);
const handoff = ipcHandlers.get("live-control:get-handoff")({ sender: floatWin.webContents });
assert.equal(handoff.targetWidth, 900);
assert.equal(handoff.sessionId, "conv_99");
assert.equal(handoff.draftText, "open Safari and search");
assert.equal(handoff.windowId, "second");
assert.equal(handoff.microphoneGranted, true, "the page listens at once only where the system allows it already");
assert.equal(handoff.minHeight, 150 + LIVE_STRIP_HEADROOM);

// `ready-to-show` MUST NOT hide main window or show blank floating window
floatWin.handlers.get("ready-to-show")();
assert.equal(floatWin.visible, false, "floating window must wait for live-control:floating-ready before showing");
assert.equal(mainHidden, 0, "main window must stay visible until floating Composer is hydrated and painted");

// Edits during startup must survive, and only the initiating window can supply them.
const sendHomeEdit = (sender, key) => ipcListeners.get("live-control:sync-draft")(
  { trusted: true, sender }, { draftKey: key, draftText: "edited while loading" },
);
sendHomeEdit({}, "conv_99");
sendHomeEdit(mainWin.webContents, "another");
assert.equal(floatWin.sent.some((m) => m.ch === "live-control:handoff-draft"), false);
sendHomeEdit(mainWin.webContents, "conv_99");
assert.equal(floatWin.sent.find((m) => m.ch === "live-control:handoff-draft")?.payload?.draftText, "edited while loading");
assert.equal(ipcHandlers.get("live-control:get-handoff")({ sender: floatWin.webContents }).draftText, "edited while loading");

const files = { images: [], docs: [{ id: "doc" }] };
ipcListeners.get("live-control:sync-draft")({ trusted: true, sender: mainWin.webContents }, { draftKey: "conv_99", files });
const takeFiles = ipcHandlers.get("live-control:take-handoff-files");
assert.equal(takeFiles({ sender: {} }), null);
assert.deepEqual(takeFiles({ sender: floatWin.webContents }), { draftKey: "conv_99", files });
assert.equal(takeFiles({ sender: floatWin.webContents }), null);

function confirmShown(win, listeners) {
  const request = win.sent.find((m) => m.ch === "live-control:floating-shown");
  assert.ok(request && win.visible, "request a visible frame after showing the prepared surface");
  listeners.get("live-control:composer-painted")({ sender: win.webContents }, request.payload);
}

// The six dots move only their own revealed window, in screen coordinates.
const homeBounds = floatWin.getBounds();
const moveBar = ipcListeners.get("live-control:move-bar-by");
assert.equal(typeof moveBar, "function", "the six-dot button needs a floating-window move handler");
const frame = { url: floatWin.url };
floatWin.webContents.mainFrame = frame;
const ownGrip = { sender: floatWin.webContents, senderFrame: frame };
moveBar(ownGrip, 20, 10, 42, 142);
assert.equal(floatWin.positionCalls.length, 0);

// The hidden renderer's first paint alone cannot cover the home editor.
ipcListeners.get("live-control:floating-ready")({ sender: floatWin.webContents });
confirmShown(floatWin, ipcListeners);
assert.equal(floatWin.visible, true);
assert.ok(floatWin.sent.some((m) => m.ch === "live-control:floating-revealed"));
assert.equal(mainHidden, 1);
assert.equal(mainOpacity, 1, "mainWin opacity resets to 1 after hiding");

const beforeDrag = floatWin.getBounds();
moveBar({ sender: mainWin.webContents, senderFrame: frame }, 50, 10, 42, 142);
moveBar({ ...ownGrip, senderFrame: {} }, 50, 10, 42, 142);
moveBar(ownGrip, NaN, 10, 42, 142);
moveBar(ownGrip, 30, Infinity, 42, 142);
moveBar(ownGrip, 20, 10, -5, 142);
assert.deepEqual(floatWin.getBounds(), beforeDrag);
moveBar(ownGrip, 36, -24, 42, 142);
assert.deepEqual(floatWin.getBounds(), { ...beforeDrag, x: beforeDrag.x + 36, y: beforeDrag.y - 24 });
// Successive 4-point moves cross the inset on adjacent displays without sticking.
const origin = { x: 1428 - 42, y: 150 };
moveBar(ownGrip, NaN, 0, 42, 142, origin);
moveBar(ownGrip, 4, 0, 42, 142, { x: 1, y: Infinity });
assert.equal(floatWin.bounds.x, beforeDrag.x + 36);
for (const dx of [4, 8, 12, 16]) moveBar(ownGrip, dx, 0, 42, 142, origin);
assert.equal(floatWin.bounds.x + 42, 1452);
moveBar(ownGrip, 0, 0, 42, 142, origin);
assert.equal(floatWin.bounds.x + 42, 1428);
moveBar(ownGrip, -1600, -1200, 42, 142);
assert.ok(floatWin.bounds.x + 42 >= 12 && floatWin.bounds.y + 142 >= 25 + 12, "the grip stays reachable");

sendHomeEdit(mainWin.webContents, "conv_99");
assert.equal(floatWin.sent.filter((m) => m.ch === "live-control:handoff-draft").length, 1);
ipcListeners.get("live-control:sync-draft")({ trusted: true, sender: mainWin.webContents }, { draftKey: "conv_99", files });
assert.deepEqual(floatWin.sent.at(-1), {
  ch: "live-control:handoff-files", payload: { draftKey: "conv_99", files, pendingOnly: true },
});

ipcListeners.get("live-control:sync-draft")({ sender: floatWin.webContents }, { draftKey: "conv_99", files: { images: [], docs: [] } });
assert.deepEqual(mainSent.at(-1), { ch: "live-control:handoff-files", payload: { draftKey: "conv_99", files: { images: [], docs: [] } } });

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
assert.deepEqual(floatWin.getBounds(), homeBounds, "return to the same composer after a drag");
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
confirmShown(pageBar, ipcListeners);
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
assert.equal(mainSent.at(-1).payload, undefined, "cancelling before display cannot overwrite newer typing");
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
// AppKit can pull the transparent bottom padding above the Dock on show.
// Only the correctly aligned window may become visible over the original.
const originalBounds = narrowFloatWin.getBounds();
const visibleBounds = [];
narrowFloatWin.show = function () {
  this.visible = true;
  this.bounds.y -= 4;
  if (this.opacity) visibleBounds.push(this.getBounds());
};
narrowFloatWin.setOpacity = function (opacity) {
  this.opacity = opacity;
  if (this.visible && opacity) visibleBounds.push(this.getBounds());
};
ipcListeners.get("live-control:floating-ready")({ sender: narrowFloatWin.webContents });
assert.deepEqual(visibleBounds, [originalBounds], "first visible frame must cover the zoomed editor exactly");
confirmShown(narrowFloatWin, ipcListeners);

// Unexpected close (Cmd+W) still restores main window cleanly with draft
narrowFloatWin.close();
assert.equal(mainOpacity, 1);
assert.ok(
  mainSent.some((m) => m.ch === "live-control:floating-exited" && m.payload?.draftKey === "local_draft_1" && m.payload?.draftText === "multiline\ndraft"),
);

// Sample the host opacity at each position, in both directions.
const asyncMainOps = [];
const returnedEdits = [];
let asyncMainOpacity = 1;
let asyncVisible = true;
let autoPaint = false;
const asyncMain = {
  isDestroyed: () => false,
  isMinimized: () => false,
  getBounds: () => ({ x: 0, y: 25, width: 1200, height: 800 }),
  getContentBounds: () => ({ x: 0, y: 25, width: 1200, height: 800 }),
  setOpacity: (v) => { asyncMainOpacity = v; asyncMainOps.push(`opacity:${v.toFixed(2)}`); },
  isVisible: () => asyncVisible,
  getOpacity: () => asyncMainOpacity,
  hide: () => { asyncVisible = false; asyncMainOps.push("hide"); },
  showInactive: () => { asyncVisible = true; asyncMainOps.push("showInactive"); },
  show: () => { asyncMainOps.push("show"); },
  focus: () => { asyncMainOps.push("focus"); },
  webContents: { send: (ch, payload) => {
    returnedEdits.push({ ch, payload });
    if (autoPaint && ch === "live-control:composer-motion" && payload.draftKey && payload.paintId) {
      queueMicrotask(() => asyncListeners.get("live-control:composer-painted")({ sender: asyncMain.webContents }, payload.paintId));
    }
  } },
};
let stopCalls = 0;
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
  morphMs: 64,
  onCloseSession: () => { stopCalls += 1; },
  readyFallbackMs: 35,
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
  const stalled = windows[windows.length - 1];
  stalled.handlers.get("ready-to-show")?.();
  asyncHandlers.get("live-control:enter-floating")({ trusted: true }, {});
  assert.equal(stalled.visible, false, "a second request cannot expose an unpainted surface");
  await new Promise((r) => setTimeout(r, 70));
  assert.equal(stalled.destroyed, true, "a timeout cancels instead of revealing an empty window");
  returnedEdits.length = 0;
  assert.equal(asyncMainOps.includes("hide"), false);
  asyncMainOps.length = 0;
  asyncHandlers.get("live-control:enter-floating")(
    { trusted: true }, { sessionId: "conv_async", composerBounds: { x: 200, y: 600, width: 800, height: 150 } },
  );
  const asyncFloat = windows[windows.length - 1];
  const position = asyncFloat.setPosition.bind(asyncFloat);
  const start = asyncFloat.getBounds();
  const samples = [];
  const phases = [];
  const sendFrame = asyncFloat.webContents.send;
  asyncFloat.webContents.send = (ch, value) => {
    if (["live-control:composer-width", "live-control:floating-revealed", "live-control:floating-exiting"].includes(ch)) {
      phases.push({ ch, value, bounds: asyncFloat.getBounds() });
    }
    sendFrame(ch, value);
  };
  asyncFloat.setPosition = (x, y) => {
    const moving = returnedEdits.filter((m) => m.ch === "live-control:composer-motion").at(-1);
    const width = asyncFloat.sent.filter((m) => m.ch === "live-control:composer-width").at(-1)?.payload;
    samples.push({ x, y, alpha: asyncMainOpacity, width, key: moving?.payload?.draftKey, opaque: asyncFloat.opacity });
    position(x, y);
  };
  asyncListeners.get("live-control:floating-ready")({ sender: asyncFloat.webContents });
  const painted = asyncListeners.get("live-control:composer-painted");
  const showId = asyncFloat.sent.find((m) => m.ch === "live-control:floating-shown")?.payload;
  painted({ sender: asyncMain.webContents }, showId);
  await new Promise((resolve) => setTimeout(resolve, 85));
  assert.equal(returnedEdits.length, 0, "never suppress the source on a timer or another window's paint");
  assert.equal(asyncMainOpacity, 1);
  assert.equal(asyncFloat.positionCalls.length, 0);
  confirmShown(asyncFloat, asyncListeners);
  // Let a slow home renderer miss several frames. Until its acknowledgement,
  // the floating editor must stay opaque and coincident with its original.
  await new Promise((r) => setTimeout(r, 180));
  assert.equal(asyncFloat.visible, true);
  assert.equal(asyncFloat.opacity, 1);
  assert.deepEqual(asyncFloat.getBounds(), start);
  assert.equal(asyncMainOpacity, 1);
  assert.equal(asyncMainOps.includes("hide"), false);
  assert.ok(!asyncFloat.sent.some((m) => m.ch === "live-control:floating-revealed"));
  const cover = returnedEdits.at(-1)?.payload;
  assert.equal(cover?.draftKey, "conv_async");
  assert.ok(cover?.paintId);
  autoPaint = true;
  painted({ sender: asyncMain.webContents }, cover.paintId);
  for (const until = Date.now() + 1500; !asyncMainOps.includes("hide") && Date.now() < until;) {
    await new Promise((r) => setTimeout(r, 10));
  }
  const end = asyncFloat.getBounds();
  for (const till = Date.now() + 1000; phases.at(-1)?.value !== 900 && Date.now() < till;) {
    await new Promise((resolve) => setTimeout(resolve, 6));
  }
  const checkProgress = (at, expected, target, signal) => {
    assert.equal(phases.filter((p) => p.ch === signal).length, 1);
    assert.equal(phases.at(-1)?.value, target);
    assert.ok(phases.some((p) => p.value > 800 && p.value < 900));
    for (const p of phases) assert.deepEqual(p.bounds, at, "change width and voice details only at the destination");
    phases.length = 0;
    assert.ok(samples.some((s) => s.alpha > 0 && s.alpha < 1 && s.x !== start.x && s.x !== end.x),
      "movement and fading must overlap instead of running in sequence");
    for (const { x, y, alpha, width, key, opaque } of samples) {
      assert.equal(width ?? 800, expected, "hold the width until movement finishes");
      assert.equal(key, "conv_async", "only the source pane is under the floating editor");
      assert.equal(opaque, 1);
      assert.ok(Math.abs(x - (start.x * alpha + end.x * (1 - alpha))) <= 0.51);
      assert.ok(Math.abs(y - (start.y * alpha + end.y * (1 - alpha))) <= 0.51);
    }
    samples.length = 0;
  };
  checkProgress(end, 800, 900, "live-control:floating-revealed");
  assert.ok(asyncMainOps.includes("hide"), "hide the main window only at the destination");
  assert.equal(asyncMainOpacity, 1, "main window opacity resets to 1 after hide");
  assert.ok(asyncFloat.positionCalls.length > 0, "glide uses setPosition() for zero backing-store reallocation");

  asyncMainOps.length = 0;
  const stops = stopCalls;
  asyncHandlers.get("live-control:exit-floating")({ trusted: true, sender: asyncMain.webContents });
  assert.equal(stopCalls, stops + 1, "the home window stops the session before travel");
  assert.equal(asyncFloat.sent.at(-1).ch, "live-control:floating-returning", "stop audio without collapsing");
  asyncHandlers.get("live-control:exit-floating")({ sender: asyncFloat.webContents });
  assert.equal(asyncFloat.sent.filter((m) => m.ch === "live-control:floating-returning").length, 1);
  assert.ok(!returnedEdits.some((m) => m.ch === "live-control:floating-exited"), "allow file reads to finish during the return");
  asyncListeners.get("live-control:sync-draft")(
    { sender: asyncFloat.webContents }, { draftKey: "conv_async", draftText: "last keystroke" },
  );
  assert.equal(returnedEdits.at(-1)?.payload?.draftText, "last keystroke", "the returning editor still owns typing");
  // Immediately after starting exit, floatWin MUST still be open (never disappears early)
  assert.equal(asyncFloat.destroyed, false, "floating window must stay painted during return glide & crossfade");
  for (const until = Date.now() + 1500; !returnedEdits.at(-1)?.payload?.paintId && Date.now() < until;) {
    await new Promise((r) => setTimeout(r, 5));
  }
  checkProgress(start, 900, 800, "live-control:floating-exiting");
  assert.deepEqual(asyncFloat.getBounds(), start);
  const restore = returnedEdits.at(-1)?.payload;
  assert.equal(restore?.draftKey, null);
  assert.ok(restore?.paintId);
  painted({ sender: asyncFloat.webContents }, restore.paintId);
  painted({ sender: asyncMain.webContents }, restore.paintId - 1);
  assert.equal(asyncFloat.destroyed, false, "only the correct origin and paint can complete the return");
  painted({ sender: asyncMain.webContents }, restore.paintId);
  assert.equal(asyncFloat.destroyed, true, "close after the origin has painted underneath");
  assert.equal(stopCalls, stops + 1, "a completed return does not send a second stop");
  const exits = returnedEdits.filter((m) => m.ch === "live-control:floating-exited");
  assert.equal(exits.length, 1);
  assert.equal(exits[0].payload.draftText, "last keystroke");
  assert.equal(asyncMainOpacity, 1);
  assert.ok(asyncMainOps.includes("opacity:0.00"), "main window restores at opacity 0 underneath floating Composer");
  assert.ok(asyncMainOps.indexOf("showInactive") < asyncMainOps.indexOf("focus"), "main window fades in underneath before focusing");

  // Closing before the home editor has acknowledged must cancel the pending
  // glide. Delayed callbacks from that entry cannot start it afterwards.
  autoPaint = false;
  asyncMainOps.length = 0;
  asyncHandlers.get("live-control:enter-floating")(
    { trusted: true }, { sessionId: "early", composerBounds: { x: 215, y: 600, width: 620, height: 146 } },
  );
  const early = windows.at(-1);
  asyncListeners.get("live-control:floating-ready")({ sender: early.webContents });
  confirmShown(early, asyncListeners);
  for (const until = Date.now() + 1000; returnedEdits.at(-1)?.payload?.draftKey !== "early" && Date.now() < until;) {
    await new Promise((r) => setTimeout(r, 5));
  }
  const late = returnedEdits.at(-1).payload.paintId;
  asyncHandlers.get("live-control:exit-floating")({ sender: early.webContents });
  painted({ sender: asyncMain.webContents }, late);
  assert.ok(!early.sent.some((m) => m.ch === "live-control:floating-revealed"));
  assert.equal(early.positionCalls.length, 0);
  const restored = returnedEdits.at(-1).payload;
  assert.equal(restored.draftKey, null);
  painted({ sender: asyncMain.webContents }, restored.paintId);
  assert.equal(early.destroyed, true);
  assert.equal(asyncMainOpacity, 1);
  autoPaint = true;

  // Even if the editor is already centred, fade the window and allow a
  // reversal from the exact opacity on screen. Closing mid-return restores it.
  asyncMainOps.length = 0;
  asyncHandlers.get("live-control:enter-floating")(
    { trusted: true },
    { sessionId: "stationary", composerBounds: { clientLeft: 270, clientBottom: 857, width: 900, height: 150 } },
  );
  const stationary = windows.at(-1);
  asyncListeners.get("live-control:floating-ready")({ sender: stationary.webContents });
  confirmShown(stationary, asyncListeners);
  for (const till = Date.now() + 1500; asyncMainOpacity === 1 && Date.now() < till;) {
    await new Promise((resolve) => setTimeout(resolve, 3));
  }
  assert.ok(asyncMainOpacity > 0 && asyncMainOpacity < 1);
  assert.deepEqual(stationary.getBounds(), { x: 246, y: 536, width: 948, height: 370 });
  const partial = asyncMainOpacity;
  asyncHandlers.get("live-control:exit-floating")({ sender: stationary.webContents });
  assert.equal(asyncMainOpacity, partial, "reversing must not reset the current fade");
  stationary.close();
  assert.equal(asyncMainOpacity, 1);
  assert.equal(returnedEdits.filter((m) => m.ch === "live-control:composer-motion").at(-1)?.payload?.draftKey, null);

  // Reverse during expansion. Preserve that exact width until reaching home.
  asyncHandlers.get("live-control:enter-floating")(
    { trusted: true }, { sessionId: "reverse", composerBounds: { x: 160, y: 500, width: 620, height: 146 } },
  );
  const reversing = windows.at(-1);
  const widths = [];
  const original = reversing.getBounds();
  const send = reversing.webContents.send;
  reversing.webContents.send = (ch, value) => {
    if (ch === "live-control:composer-width") widths.push({ value, bounds: reversing.getBounds() });
    send(ch, value);
  };
  asyncListeners.get("live-control:floating-ready")({ sender: reversing.webContents });
  confirmShown(reversing, asyncListeners);
  for (const till = Date.now() + 1500; !(widths.at(-1)?.value > 620) && Date.now() < till;) {
    await new Promise((resolve) => setTimeout(resolve, 3));
  }
  const turning = widths.length;
  const arrived = reversing.getBounds();
  assert.equal(asyncVisible, false, "the main window fades during movement, before expanding");
  assert.notDeepEqual(arrived, original);
  assert.ok(turning && widths.at(-1).value < 900 && widths.at(-1).value > 620);
  asyncHandlers.get("live-control:exit-floating")({ sender: reversing.webContents });
  for (const till = Date.now() + 1500; !returnedEdits.at(-1)?.payload?.paintId && Date.now() < till;) {
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  assert.ok(widths.length > turning);
  for (const [i, frame] of widths.entries()) assert.deepEqual(frame.bounds, i < turning ? arrived : original);
  assert.equal(widths.at(-1).value, 620);
  painted({ sender: asyncMain.webContents }, returnedEdits.at(-1).payload.paintId);
  assert.equal(reversing.destroyed, true);

  // A page requested in the middle of the entry fade must stay fully visible.
  FakeWindow.fromWebContents = (sender) => sender === asyncMain.webContents ? asyncMain : null;
  asyncHandlers.get("live-control:enter-floating")(
    { trusted: true }, { sessionId: "page", composerBounds: { x: 150, y: 400, width: 600, height: 150 } },
  );
  const opening = windows.at(-1);
  asyncListeners.get("live-control:floating-ready")({ sender: opening.webContents });
  confirmShown(opening, asyncListeners);
  for (const till = Date.now() + 1500; asyncMainOpacity === 1 && Date.now() < till;) {
    await new Promise((resolve) => setTimeout(resolve, 3));
  }
  assert.ok(asyncMainOpacity < 1 && asyncMainOpacity > 0);
  asyncHandlers.get("live-control:show-page")({ trusted: true, sender: asyncMain.webContents });
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.equal(asyncMainOpacity, 1, "show-page cancels the fade without cancelling the glide");
  assert.equal(returnedEdits.filter((m) => m.ch === "live-control:composer-motion").at(-1)?.payload?.draftKey, null);
  assert.equal(opening.sent.filter((msg) => msg.ch === "live-control:floating-revealed").length, 1);
  assert.ok(opening.positionCalls.length > 0);
  asyncHandlers.get("live-control:exit-floating")({ sender: opening.webContents });
  for (const till = Date.now() + 1000; !opening.destroyed && Date.now() < till;) {
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  assert.ok(opening.destroyed);
  delete FakeWindow.fromWebContents;

  asyncHandlers.get("live-control:enter-floating")({ trusted: true }, { reducedMotion: true });
  const instant = windows.at(-1);
  assert.equal(instant.visible, false);
  asyncListeners.get("live-control:floating-ready")({ sender: instant.webContents });
  confirmShown(instant, asyncListeners);
  assert.ok(instant.sent.some((m) => m.ch === "live-control:floating-revealed"));
  asyncHandlers.get("live-control:exit-floating")({ sender: instant.webContents });
  assert.equal(instant.destroyed, true, "reduced motion skips both the fade and the glide");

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
    BrowserWindow: FakeWindow, path, platform: "win32", uiOrigin: () => "http://127.0.0.1:18200", morphMs: 0,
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
  assert.deepEqual(order, ["stopped", "closed"]);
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
