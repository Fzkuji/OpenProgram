// The control overlay over a desktop app an Agent operates: one
// click-through window per conversation laid over the controlled window,
// following its reports; the cursor keeps the step's point relative to the
// window; steps every App window forwards play once; the end of control
// fades the overlay and closes it. The overlay sits in the stack right
// above the controlled window, not above every app.
const assert = require("node:assert/strict");
const { createAgentControl, OVERLAY_TITLE, MARGIN } = require("../../main/worker/agent-control");

const windows = [];
class FakeWindow {
  constructor(options) {
    this.options = options;
    this.bounds = null;
    this.visible = false;
    this.destroyed = false;
    this.ignoresMouse = false;
    this.sent = [];
    this.onTop = false;
    this.above = [];
    this.orderOps = [];
    this.webContents = { send: (channel, payload) => this.sent.push([channel, payload]) };
    windows.push(this);
  }
  setIgnoreMouseEvents(value) { this.ignoresMouse = value; }
  setAlwaysOnTop(value) { this.onTop = value; this.orderOps.push(`top:${value}`); }
  setVisibleOnAllWorkspaces(value, opts) { this.allWorkspaces = { value, opts }; }
  moveAbove(source) {
    if (FakeWindow.refuse) throw new Error("Invalid media source id");
    this.above.push(source);
    this.orderOps.push(`above:${source}`);
  }
  on() {}
  loadURL(url) { this.url = url; return Promise.resolve(); }
  setBounds(bounds) { this.bounds = bounds; }
  showInactive() { this.visible = true; }
  hide() { this.visible = false; }
  isVisible() { return this.visible; }
  destroy() { this.destroyed = true; }
  isDestroyed() { return this.destroyed; }
}

const timers = [];
const control = createAgentControl({
  BrowserWindow: FakeWindow,
  nativeTheme: { prefersReducedMotion: false },
  overlayUiOrigin: () => "http://127.0.0.1:18100",
  path: require("node:path"),
  __dirname,
  setTimeout: (fn, ms) => { const timer = { fn, ms, cleared: false }; timers.push(timer); return timer; },
  clearTimeout: (timer) => { if (timer) timer.cleared = true; },
});

const report = { session_id: "s", window_id: 7, active: true, app_name: "Calculator",
  frame: [100, 200, 400, 300], buttons: [8, 6, 52, 14], occluders: [[450, 250, 200, 100]] };
assert.equal(control.showControl(report), true);
assert.equal(windows.length, 1);
const [win] = windows;
assert.equal(win.options.title, OVERLAY_TITLE, "the worker recognises its own overlay by title");
assert.equal(win.options.focusable, false, "the overlay never takes focus");
assert.equal(win.ignoresMouse, true, "clicks go through to the app");
assert.ok(win.url.endsWith("/menu-overlay/agent-control"));
assert.deepEqual(win.bounds, { x: 100 - MARGIN, y: 200 - MARGIN, width: 400 + 2 * MARGIN, height: 300 + 2 * MARGIN });
assert.equal(win.visible, true);
assert.equal(win.options.alwaysOnTop, undefined, "the overlay does not float over every app");
assert.equal(win.onTop, false);
assert.deepEqual(win.above, ["window:7:0"], "ordered right above the controlled window");

// Nothing is sent before the page is ready; then the whole place.
assert.equal(win.sent.length, 0);
assert.equal(control.markReady({ sender: win.webContents }), true);
let [channel, payload] = win.sent.at(-1);
assert.equal(channel, "agent-control:update");
assert.deepEqual(payload.buttons, [8 + MARGIN, 6 + MARGIN, 52, 14], "buttons are placed inside the margin");
assert.deepEqual(payload.occluders, [[450 - 100 + MARGIN, 250 - 200 + MARGIN, 200, 100]], "covers are in overlay space");

// A step: the cursor goes to its point relative to the window.
const cue = { session_id: "s", x: 300, y: 260, sequence: 1, at: 10, action: "click" };
assert.equal(control.showAction(cue), true);
assert.deepEqual(win.sent.at(-1)[1].cursor, { x: 200, y: 60, screen: null, action: "click", seq: 1 });
// Every App window forwards the same step: it plays once.
assert.equal(control.showAction({ ...cue }), false);
assert.equal(control.showAction({ ...cue, x: Number.NaN, sequence: 2 }), false);

// The window moves: the overlay follows and the cursor stays on its spot.
control.showControl({ ...report, frame: [150, 220, 400, 300] });
assert.deepEqual(win.bounds, { x: 150 - MARGIN, y: 220 - MARGIN, width: 400 + 2 * MARGIN, height: 300 + 2 * MARGIN });
assert.deepEqual(win.sent.at(-1)[1].cursor, { x: 200, y: 60, screen: null, action: "click", seq: 1 });

assert.deepEqual(win.above.at(-1), "window:7:0", "each report orders it again, as the user switches apps");
assert.ok(win.above.length >= 2);

// A named window that cannot be ordered never falls back to a global overlay.
FakeWindow.refuse = true;
control.showControl({ ...report, frame: [150, 220, 400, 300] });
assert.equal(win.onTop, false);
assert.equal(win.visible, false);
FakeWindow.refuse = false;
control.showControl({ ...report, window_id: 8, at: 20 });
assert.ok(win.visible);
assert.equal(win.sent.at(-1)[1].cursor, null, "the previous window's cursor stays behind");
assert.equal(control.showAction({ ...cue, window_id: 7, sequence: 2 }), false, "no late cursor on another app");
assert.equal(control.showAction({ ...cue, window_id: 8, sequence: 3 }), true);
const pane = win.sent.at(-1);
control.showControl({ ...report, at: 19 });
control.showControl({ ...report, window_id: 8, at: 20 });
assert.equal(win.sent.at(-1), pane, "late and duplicate control reports do not change a newer target");
control.showControl({ ...report, window_id: 0 });
assert.equal(win.onTop, true, "a desktop action still uses a desktop overlay");
win.orderOps.length = 0;
control.showControl(report);
assert.equal(win.onTop, false);
assert.equal(win.allWorkspaces.value, false);
assert.deepEqual(win.orderOps, ["top:false", "above:window:7:0"]);
// Minimized: hidden until it is back.
control.showControl({ ...report, frame: null });
assert.equal(win.visible, false);
control.showControl(report);
assert.equal(win.visible, true);

// Control ends: the page fades, late showAction cues do NOT reopen it, then the window closes.
control.showControl({ ...report, active: false, frame: null, at: 25 });
control.showControl({ ...report, at: 24 });
assert.equal(win.sent.at(-1)[1].ending, true);
assert.equal(control.showAction({ session_id: "s", x: 310, y: 270, sequence: 99, at: 50, action: "click" }), false,
  "a late action cue during fade must not reopen a closing/ended overlay");
assert.equal(win.sent.at(-1)[1].ending, true);
timers.filter((timer) => !timer.cleared).at(-1).fn();
assert.equal(win.destroyed, true);

// Even AFTER the 360ms fade destroys the overlay window (or when active:false ran before any window existed),
// late native.action cues must NOT spawn a leaked BrowserWindow; a subsequent active:true turn clears endedSessions.
const countAfterDestroy = windows.length;
assert.equal(control.showAction({ session_id: "s", x: 320, y: 280, sequence: 100, at: 60, action: "click" }), false,
  "a late action cue after FADE_MS destroy must not spawn a new overlay window");
assert.equal(windows.length, countAfterDestroy);

assert.equal(control.showControl({ session_id: "ended-early", window_id: 0, active: false, frame: null }), true);
assert.equal(control.showAction({ session_id: "ended-early", x: 100, y: 100, sequence: 1, at: 70, action: "click" }), false,
  "a late action cue after active:false without prior window must not spawn a new overlay window");
assert.equal(windows.length, countAfterDestroy);

// Starting a new turn on "s" clears endedSessions and creates/drives a fresh overlay normally:
assert.equal(control.showControl({ ...report, session_id: "s", active: true }), true);
const reopened = windows.at(-1);
assert.notEqual(reopened, win);
control.markReady({ sender: reopened.webContents });
assert.equal(control.showAction({ session_id: "s", x: 250, y: 250, sequence: 101, at: 80, action: "click" }), true);
assert.deepEqual(reopened.sent.at(-1)[1].cursor, { x: 150, y: 50, screen: null, action: "click", seq: 101 });
control.showControl({ ...report, session_id: "s", active: false, frame: null });
timers.filter((timer) => !timer.cleared).at(-1).fn();

// A step that arrives before the window's place is kept until it is known.
control.showAction({ session_id: "t", x: 520, y: 330, sequence: 1, at: 11, action: "type_text" });
const second = windows.at(-1);
assert.notEqual(second, win);
control.markReady({ sender: second.webContents });
control.showControl({
  ...report,
  session_id: "t",
  frame: [500, 300, 200, 100],
  glow: false,
  companionState: "error",
  annotations: [
    { id: "a1", x: 540, y: 320, width: 60, height: 24, label: "Search", kind: "box" },
    { id: "a2", x: Number.NaN, y: 10, width: 0, height: 0, label: "drop" },
  ],
});
assert.deepEqual(second.sent.at(-1)[1].cursor, { x: 20, y: 30, screen: null, action: "type_text", seq: 1 });
assert.equal(second.sent.at(-1)[1].companionState, "error");
assert.equal(second.sent.at(-1)[1].glow, false);
assert.deepEqual(second.sent.at(-1)[1].annotations, [
  { id: "a1", x: 40 + MARGIN, y: 20 + MARGIN, width: 60, height: 24, label: "Search", kind: "box" },
]);
control.showControl({ ...report, session_id: "t", frame: [500, 300, 200, 100], glow: true, companionState: "stopped" });
assert.equal(second.sent.at(-1)[1].companionState, "stopped");
assert.equal(second.sent.at(-1)[1].glow, true);

// Skydive-style on-screen overlay canvas items (text, card, circle, arrow)
// preserve safe visual attributes, drop unsafe CSS strings, and keep
// desktop-wide overlays (window_id: 0) visible across fullscreen Spaces.
control.showControl({
  session_id: "t",
  window_id: 0,
  active: true,
  frame: [0, 0, 1440, 900],
  glow: false,
  annotations: [
    {
      id: "hero",
      kind: "text",
      x: 720,
      y: 450,
      width: 0,
      height: 0,
      text: "福",
      fontSize: 180,
      color: "#ef4444",
      bg: "glass",
      weight: 700,
      opacity: 0.95,
    },
    {
      id: "arr1",
      kind: "arrow",
      x: 100,
      y: 200,
      x2: 400,
      y2: 350,
      width: 0,
      height: 0,
      label: "Look here",
      color: "url(javascript:alert(1))",
    },
  ],
});
const canvasAnnotations = second.sent.at(-1)[1].annotations;
assert.equal(canvasAnnotations.length, 2);
assert.equal(canvasAnnotations[0].kind, "text");
assert.equal(canvasAnnotations[0].text, "福");
assert.equal(canvasAnnotations[0].fontSize, 180);
assert.equal(canvasAnnotations[0].color, "#ef4444");
assert.equal(canvasAnnotations[0].bg, "glass");
assert.equal(canvasAnnotations[0].weight, 700);
assert.equal(canvasAnnotations[1].kind, "arrow");
assert.equal(canvasAnnotations[1].x2, 400 + MARGIN);
assert.equal(canvasAnnotations[1].y2, 350 + MARGIN);
assert.equal(canvasAnnotations[1].color, undefined, "unsafe CSS color string must be stripped");
assert.equal(second.allWorkspaces?.value, true, "desktop-wide overlay stays visible across Spaces");

// A theme change paints App windows only: a background colour on this
// transparent window would draw the overlay on an opaque tile.
const mainSource = require("node:fs").readFileSync(require("node:path").join(__dirname, "..", "..", "main.js"), "utf8");
const start = mainSource.indexOf("function applyWindowChrome");
const chrome = mainSource.slice(start, mainSource.indexOf("\n}\n", start));
assert.ok(chrome.includes("setBackgroundColor") && !chrome.includes("getAllWindows"),
  "applyWindowChrome repaints the App's own windows, not the transparent overlays");

console.log("agent control overlay: placed, followed, deduped, closed and kept transparent");
