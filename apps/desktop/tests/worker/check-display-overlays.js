// What Live Control draws on Windows: one click-through window for each
// display that has something to show, the border on the display in use, hints
// converted with the scaling factor of the display they lie on, and nothing
// left when the session ends or its bar is closed.
const assert = require("node:assert/strict");
const { createDisplayOverlays } = require("../../main/worker/display-overlays");

const windows = [];
class FakeWindow {
  constructor(options) {
    Object.assign(this, { options, bounds: null, visible: false, destroyed: false, sent: [], handlers: new Map() });
    this.webContents = { send: (channel, payload) => this.sent.push([channel, payload]) };
    windows.push(this);
  }
  setIgnoreMouseEvents(value) { this.ignoresMouse = value; }
  setAlwaysOnTop(value, level) { this.level = value && level; }
  setContentProtection(value) { this.protected = value; }
  on(event, fn) { this.handlers.set(event, fn); }
  loadURL(url) { this.url = url; return Promise.resolve(); }
  setBounds(bounds) { this.bounds = { ...bounds }; }
  showInactive() { this.visible = true; }
  hide() { this.visible = false; }
  isVisible() { return this.visible; }
  destroy() { this.destroyed = true; this.handlers.get("closed")?.(); }
  isDestroyed() { return this.destroyed; }
  get last() { return this.sent.at(-1)[1]; }
}

// 2560x1440 at 150 % beside, to the left, 1920x1080 at 100 %. Windows places
// them side by side in physical pixels; the DIP origins are Electron's.
const main = { id: 1, bounds: { x: 0, y: 0, width: 1707, height: 960 }, scaleFactor: 1.5, origin: { x: 0, y: 0 } };
const left = { id: 2, bounds: { x: -1920, y: 0, width: 1920, height: 1080 }, scaleFactor: 1, origin: { x: -1920, y: 0 } };
let shown = [main, left];
const screenEvents = new Map();
const timers = [];
const overlays = createDisplayOverlays({
  BrowserWindow: FakeWindow,
  nativeTheme: { prefersReducedMotion: false },
  screen: {
    getAllDisplays: () => shown,
    dipToScreenPoint: ({ x, y }) => shown.find((d) => d.bounds.x === x && d.bounds.y === y).origin,
    on: (event, fn) => screenEvents.set(event, fn),
  },
  overlayUiOrigin: () => "http://127.0.0.1:18100",
  path: require("node:path"),
  setTimeout: (fn, ms) => { const timer = { fn, ms, cleared: false }; timers.push(timer); return timer; },
  clearTimeout: (timer) => { timer.cleared = true; },
});
const report = { session_id: "lc_1", window_id: 0, active: true, border: true, glow: false, frame: [0, 0, 2560, 1440],
  companionState: "idle", annotations: [] };

// A desktop window an Agent holds is not this module's.
assert.equal(overlays.showControl({ ...report, session_id: "conversation" }), false);
assert.equal(overlays.showAction({ session_id: "conversation", x: 1, y: 1, sequence: 1, at: 1 }), false);

assert.equal(overlays.showControl(report), true);
assert.equal(windows.length, 1, "a display with nothing to show gets no window");
const [border] = windows;
assert.deepEqual(border.bounds, main.bounds, "it covers the whole display");
assert.equal(border.options.focusable, false);
assert.equal(border.options.transparent, true);
assert.equal(border.ignoresMouse, true);
assert.equal(border.protected, true, "the model's pictures are without it");
assert.equal(border.level, "screen-saver", "above full-screen programs");
assert.equal(border.visible, true);
assert.equal(border.sent.length, 0, "nothing is sent to a page that is still loading");
assert.equal(overlays.markReady({ sender: {} }), false);
assert.equal(overlays.markReady({ sender: border.webContents }), true);
assert.equal(border.last.border, true);
assert.equal(border.last.width, 1707);
assert.equal(border.last.margin, 0);
assert.equal(border.last.glow, false);

// Hints: physical pixels in, DIPs of the display they lie on out.
overlays.showControl({ ...report, companionState: "working", glow: true, annotations: [
  { id: "a", kind: "box", x: 300, y: 150, width: 600, height: 90, label: "Search" },
  { id: "b", kind: "arrow", x: -960, y: 540, x2: -900, y2: 600, label: "" },
  { id: "c", kind: "text", x: 1280, y: 720, text: "Here", fontSize: 96 },
] });
assert.deepEqual(border.last.annotations.map(({ id, x, y, width, fontSize }) => ({ id, x, y, width, fontSize })), [
  { id: "a", x: 200, y: 100, width: 400, fontSize: undefined },
  { id: "c", x: 1280 / 1.5, y: 480, width: 0, fontSize: 64 },
]);
assert.equal(border.last.glow, true, "with the real pointer the edge glows while the Agent works");
assert.equal(windows.length, 2);
const second = windows[1];
overlays.markReady({ sender: second.webContents });
assert.deepEqual(second.bounds, left.bounds);
assert.equal(second.last.border, false, "the border is on the display in use alone");
const [arrow] = second.last.annotations;
assert.deepEqual([arrow.x, arrow.y, arrow.x2, arrow.y2], [960, 540, 1020, 600]);

// The cursor goes to the display of the step, once, however many pages report it.
const cue = { session_id: "lc_1", x: 600, y: 300, sequence: 4, at: 10, action: "click" };
overlays.showAction(cue);
const count = border.sent.length;
overlays.showAction({ ...cue });
assert.equal(border.sent.length, count);
assert.deepEqual(border.last.cursor, { x: 400, y: 200, action: "click", seq: 4 });
assert.equal(second.last.cursor, null);

// Paused: the border stays and the page is told.
overlays.showControl({ ...report, companionState: "paused", glow: true });
assert.equal(border.last.companionState, "paused");
assert.equal(border.last.border, true);
assert.equal(border.last.glow, false);
assert.equal(second.visible, false, "a display without hints shows nothing");

// The work moves to the other display, and so does the border.
overlays.showControl({ ...report, frame: [-1920, 0, 1920, 1080] });
assert.equal(second.last.border, true);
assert.equal(second.visible, true);
assert.equal(border.last.border, false);

// A display is disconnected, and the scaling factor of the other one changes.
shown = [{ ...main, bounds: { x: 0, y: 0, width: 1280, height: 720 }, scaleFactor: 2 }];
screenEvents.get("display-removed")();
assert.equal(second.destroyed, true);
assert.deepEqual(border.bounds, { x: 0, y: 0, width: 1280, height: 720 });
assert.equal(border.last.width, 1280);
assert.equal(border.last.border, true, "the nearest display takes the border");
assert.deepEqual([border.last.cursor.x, border.last.cursor.y], [300, 150]);

// The end: it fades, is gone, and a late report does not bring it back.
overlays.showControl({ session_id: "lc_1", active: false });
assert.equal(border.last.ending, true);
overlays.showControl(report);
assert.equal(border.last.ending, true);
timers.at(-1).fn();
assert.equal(border.destroyed, true);
assert.equal(windows.length, 2);

// The next session starts while the last one still fades, as when the microphone is switched on: its border stays up.
overlays.showControl({ ...report, session_id: "lc_2" });
overlays.closeAll();
const third = windows.at(-1);
overlays.showControl({ ...report, session_id: "lc_3" });
assert.equal(third.destroyed, false);
assert.equal(timers.at(-1).cleared, true);
assert.equal(windows.at(-1), third);
assert.equal(third.visible, true);
overlays.markReady({ sender: third.webContents });
assert.equal(third.last.border, true);
assert.equal(third.last.ending, undefined);
screenEvents.get("display-added")();
overlays.closeAll();
timers.at(-1).fn();
assert.ok(windows.every((win) => win.destroyed));
console.log("display overlays: border, scaling, several displays, layout changes and the end OK");
