"use strict";
// The small window above other programs, opening a closed window again, and links that prepare a conversation.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");
const { createClosedWindows, MAX_CLOSED } = require("../../main/windows/closed-windows");
const { createChatLinks, newChatLink, parseSessionFromUrl } = require("../../main/windows/deep-link");
const small = require("../../main/windows/small-window");
const { canPinWindows, createWindowPins } = require("../../main/windows/window-shell");

const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "op-small-window-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));
const main = fs.readFileSync(path.join(__dirname, "..", "..", "main.js"), "utf8");

function window({ bounds = { x: 0, y: 0, width: 1200, height: 800 } } = {}) {
  return {
    bounds, onTop: false, focused: 0,
    isDestroyed: () => false, isMinimized: () => false, show() {}, focus() { this.focused += 1; },
    getBounds() { return this.bounds; }, setBounds(next) { this.bounds = next; }, setAlwaysOnTop(next) { this.onTop = next; },
  };
}

function placesItOnTheScreen() {
  const area = { x: 100, y: 30, width: 1000, height: 700 };
  const screen = { getDisplayMatching: () => ({ workArea: area }), getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 380, height: 500 } }) };
  const win = window();
  small.placeSmallWindow(win, { screen, beside: window() });
  assert.deepEqual(win.bounds, { x: 656, y: 54, width: 420, height: 640 });
  small.placeSmallWindow(win, { screen, beside: window(), others: 1 });
  assert.deepEqual(win.bounds, { x: 624, y: 86, width: 420, height: 640 }, "the next one leaves the first in sight");
  small.placeSmallWindow(win, { screen });
  assert.deepEqual(win.bounds, { x: 0, y: 0, width: 380, height: 500 }, "never larger than the screen");
  assert.match(small.newSmallWindowId(), /^window-small-[0-9a-f]{32}$/);
  assert.equal(small.isSmallWindow("window-abc"), false);
  assert.equal(small.isSmallWindow("main"), false);
}

function staysAboveWhereTheDesktopAllowsIt() {
  assert.equal(canPinWindows({ platform: "win32", env: {}, argv: [] }), true);
  assert.equal(canPinWindows({ platform: "darwin", env: {}, argv: [] }), true);
  const wayland = { XDG_SESSION_TYPE: "wayland" };
  assert.equal(canPinWindows({ platform: "linux", env: { XDG_SESSION_TYPE: "x11" }, argv: [] }), true);
  assert.equal(canPinWindows({ platform: "linux", env: wayland, argv: [] }), false);
  assert.equal(canPinWindows({ platform: "linux", env: wayland, argv: ["app", "--ozone-platform=x11"] }), true);
  const win = window();
  const pins = createWindowPins({ filePath: path.join(scratch, "pins.json"), available: true });
  pins.pin(win, "window-small-a");
  assert.equal(win.onTop, true);
  assert.equal(createWindowPins({ filePath: path.join(scratch, "pins.json") }).has("window-small-a"), true, "kept for the next start");
  pins.set("window-old", true);
  pins.keep(["main", "window-small-a"]);
  const kept = createWindowPins({ filePath: path.join(scratch, "pins.json") });
  assert.deepEqual([kept.has("window-small-a"), kept.has("window-old")], [true, false], "a window that cannot come back has none");
  const waylandWin = window();
  createWindowPins({ filePath: path.join(scratch, "none.json"), available: false }).pin(waylandWin, "window-small-b");
  assert.equal(waylandWin.onTop, false);
}

function remembersClosedWindows() {
  const filePath = path.join(scratch, "state", "closed-windows.json");
  let now = 100;
  const closed = createClosedWindows({ filePath, now: () => now });
  assert.equal(closed.take(), null, "none was closed yet");
  closed.record("window-a", { x: 1, y: 2, width: 300, height: 400 });
  now = 200;
  closed.record("window-b", null);
  closed.record("window-../x", null);
  assert.deepEqual(closed.ids(), ["window-a", "window-b"]);
  assert.equal(closed.take({ newerThan: 200 }), null, "a tab was closed later");
  assert.equal(closed.take({ newerThan: 199 }).windowId, "window-b");
  const next = createClosedWindows({ filePath });
  assert.deepEqual(next.take(), { windowId: "window-a", bounds: { x: 1, y: 2, width: 300, height: 400 }, closedAt: 100 }, "after a restart");
  assert.equal(next.take(), null);
  for (let i = 0; i < MAX_CLOSED + 3; i += 1) next.record(`window-${i}`, null);
  assert.equal(next.ids().length, MAX_CLOSED);
  next.record("main", null);
  assert.equal(next.take({ isOpen: (id) => id === "main" }).windowId, "window-12", "an open window is skipped");
  fs.writeFileSync(filePath, "{broken");
  assert.equal(createClosedWindows({ filePath }).take(), null);
}

async function mainOpensThem() {
  const from = main.indexOf("let closedWindowList = null;");
  const code = main.slice(from, main.indexOf("function registerSmallWindowIpc()", from))
    + main.slice(main.indexOf("async function reopenWindow("), from);
  const windows = new Map([["main", { id: "main", win: window() }]]);
  const made = [];
  let broken = false;
  const context = vm.createContext({
    ...small, windows, path, console: { error() {} }, OPEN_SESSION_ID: /^[A-Za-z0-9_-]{1,256}$/, CLOSED_WINDOWS_NAME: "closed.json",
    app: { getPath: () => scratch }, createClosedWindows, boundsOnScreen: Boolean,
    require: () => ({ screen: { getDisplayMatching: () => ({ workArea: { x: 0, y: 0, width: 1920, height: 1000 } }) } }),
    windowPins: createWindowPins({ filePath: path.join(scratch, "pins2.json"), available: true }),
    focusExistingWindow: (win) => win.focus(), ensureMainWindow: async () => windows.get("main"),
    createWindow: async (options) => {
      if (broken) throw new Error("no window");
      made.push(options);
      const ctx = { id: options.windowId, win: window(), readyToShow: true, openSession: options.openSession, madeAt: Date.now() };
      windows.set(ctx.id, ctx);
      return ctx;
    },
  });
  vm.runInContext(`${code}\nthis.api = { openSmallWindow, reopenClosedWindow, closedWindows };`, context);
  const { api } = context;
  assert.equal(await api.openSmallWindow(windows.get("main"), "../x", []), false, "not a conversation");
  assert.equal(await api.openSmallWindow(windows.get("main"), "s1", ["window-gone", 5]), true);
  const [first] = made;
  assert.equal(first.openSession, "s1");
  assert.equal(first.size.width, 420);
  const ctx = windows.get(first.windowId);
  assert.equal(ctx.win.onTop, true);
  assert.equal(ctx.win.focused, 1);
  assert.equal(await api.openSmallWindow(windows.get("main"), "s1", [first.windowId]), true);
  assert.equal(made.length, 1, "the small window that has it comes to the front");
  assert.equal(ctx.win.focused, 2);
  assert.equal(await api.openSmallWindow(windows.get("main"), "s1", []), true);
  assert.equal(made.length, 1, "nor is a second one made while the first has not saved its tabs");
  assert.equal(ctx.win.focused, 3);

  assert.equal(await api.reopenClosedWindow(), false);
  windows.delete(first.windowId);
  api.closedWindows().record(first.windowId, { x: 5, y: 6, width: 400, height: 500 });
  assert.equal(await api.reopenClosedWindow(Date.now() + 1000), false, "the last closed tab is newer");
  assert.equal(await api.reopenClosedWindow(), true);
  assert.equal(made[1].windowId, first.windowId);
  assert.equal(made[1].size.minWidth, 360, "a small window comes back as one");
  assert.deepEqual(windows.get(first.windowId).win.bounds, { x: 5, y: 6, width: 400, height: 500 });
  broken = true;
  windows.delete(first.windowId);
  api.closedWindows().record(first.windowId, { x: 5, y: 6, width: 400, height: 500 });
  assert.equal(await api.reopenClosedWindow(), false);
  assert.deepEqual([...api.closedWindows().ids()], [first.windowId], "one that failed to open can be tried again");
  // An emptied window and one closed by a failed move are not remembered; quitting records the open ones apart.
  assert.match(main, /ctx\.closedBounds = tabTransfers\.closesWindow\(ctx\.id\) \? null/);
  assert.match(main, /if \(ctx\.closedBounds && !appQuitting\) closedWindows\(\)\.record/);
}

/** The list of open windows is right after a crash or the system's shutdown too, which send no `before-quit`. */
async function keepsTheListOfOpenWindows() {
  const from = main.indexOf("const sessionWindowsFile = ");
  const code = main.slice(from, main.indexOf("/** Open a window again under its id", from));
  const sessionWindows = require("../../main/windows/session-windows");
  const windows = new Map([["main", { id: "main", win: window() }]]);
  const timers = [], opened = [];
  const context = vm.createContext({
    windows, path, console, sessionWindows, appQuitting: false, flushHistorySync() {}, currentDisplays: () => [],
    app: { on() {}, getPath: () => path.join(scratch, "session") },
    setTimeout: (fn) => { timers.push(fn); return { unref() {} }; }, clearTimeout: () => { timers.length = 0; },
    reopenWindow: async (entry) => {
      opened.push(entry.windowId);
      context.api.recordSessionWindows(); // the App quits before the second is open
      windows.set(entry.windowId, { id: entry.windowId, win: window() });
    },
  });
  vm.runInContext(`${code}\nthis.api = { recordSessionWindows, recordSessionWindowsSoon, reopenSessionWindows, sessionWindowsFile };`, context);
  const { api } = context;
  const minimized = window({ bounds: { x: -32000, y: -32000, width: 160, height: 28 } });
  minimized.getNormalBounds = () => ({ x: 10, y: 20, width: 420, height: 640 });
  windows.set("window-small-1", { id: "window-small-1", win: minimized });
  windows.set("window-2", { id: "window-2", win: window() });
  api.recordSessionWindowsSoon();
  api.recordSessionWindowsSoon();
  assert.equal(timers.length, 1, "many moves are written once");
  timers.shift()();
  const stored = () => JSON.parse(fs.readFileSync(api.sessionWindowsFile(), "utf8")).windows;
  assert.deepEqual(stored().map(({ windowId }) => windowId), ["window-small-1", "window-2"], "without quitting");
  assert.equal(stored()[0].bounds.x, 10, "a minimized window's place");

  windows.delete("window-small-1");
  windows.delete("window-2");
  await api.reopenSessionWindows();
  assert.deepEqual(opened, ["window-small-1", "window-2"]);
  assert.deepEqual(stored().map(({ windowId }) => windowId), ["window-small-1", "window-2"], "one still to be opened is not lost");
  assert.match(main, /for \(const change of \["move", "resize", "closed"\]\) win\.on\(change, recordSessionWindowsSoon\);/);
}

/** What comes from outside goes to a full window, never into the one conversation a small window holds. */
function outsideNeedsAFullWindow() {
  const from = main.indexOf("function pageWindow()"), full = main.indexOf("function fullWindows()");
  const code = main.slice(from, main.indexOf("/** Show a settings page", from)) + main.slice(full, main.indexOf("\n}\n", full) + 3);
  const wins = { small: { id: "window-small-1", isDestroyed: () => false }, full: { id: "main", isDestroyed: () => false } };
  const context = vm.createContext({
    ...small, focusedContext: () => context.focused && { win: context.focused },
    windows: { values: () => context.open.map((win) => ({ id: win.id, win })) },
  });
  vm.runInContext(`${code}\nthis.pageWindow = pageWindow;`, context);
  Object.assign(context, { focused: wins.small, open: [wins.small, wins.full] });
  assert.equal(context.pageWindow(), wins.full);
  Object.assign(context, { open: [wins.small] });
  assert.equal(context.pageWindow(), null, "the main window is opened then");
  Object.assign(context, { focused: wins.full, open: [wins.small, wins.full] });
  assert.equal(context.pageWindow(), wins.full);
}

async function handsOverLinks() {
  const link = "openprogram://new?message=a%20b&project=p";
  assert.equal(newChatLink(link), link);
  assert.equal(newChatLink("OPENPROGRAM-DEV://new/?message=x"), "openprogram-dev://new/?message=x");
  for (const other of ["openprogram://s/abc", "openprogram://new/x", "https://new?message=x", "new?message=x", "", null,
    `openprogram://new?message=${"x".repeat(200_000)}`]) assert.equal(newChatLink(other), null, String(other).slice(0, 40));
  assert.equal(parseSessionFromUrl(link), null, "it opens no conversation");

  const delivered = [];
  const links = createChatLinks({ argv: ["app", link], deliver: async (value) => { delivered.push(value); } });
  assert.deepEqual(delivered, [], "nothing is prepared before a page can take it");
  await links.start();
  assert.deepEqual(delivered, [link]);
  assert.equal(links.add(["app", "--flag"]), false);
  assert.equal(links.add(["app", "--flag", link]), true, "a second instance");
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(delivered.length, 2);
  assert.match(main, /if \(sid\) openSessionInMainWindow\(sid\);\n\s+else chatLinks\.open\(url\);/, "macOS");
  assert.match(main, /else chatLinks\.add\(argv\);/);
}

(async () => {
  placesItOnTheScreen();
  staysAboveWhereTheDesktopAllowsIt();
  remembersClosedWindows();
  await mainOpensThem();
  await keepsTheListOfOpenWindows();
  outsideNeedsAFullWindow();
  await handsOverLinks();
  console.log("small window, closed windows and chat link checks passed");
})().catch((error) => { console.error(error); process.exit(1); });
