const assert = require("node:assert/strict");

const {
  windowIsLive,
  createMainWindowGate,
  focusExistingWindow,
  registerSingleMainWindow,
} = require("../../main/windows/window-lifecycle");

function liveWin(id) {
  let destroyed = false;
  return {
    id,
    isDestroyed: () => destroyed,
    destroy() { destroyed = true; },
    isMinimized: () => false,
    restore() { this.restored = true; },
    show() { this.shown = true; },
    focus() { this.focused = true; },
  };
}

function checkReuseLiveMain() {
  const win = liveWin("a");
  const windows = new Map([["main", { win }]]);
  let creates = 0;
  const ensure = createMainWindowGate({
    windows,
    createWindow: () => {
      creates += 1;
      return { win: liveWin("b") };
    },
  });
  return Promise.resolve(ensure()).then((first) => {
    assert.equal(first.win, win);
    return Promise.resolve(ensure()).then((second) => {
      assert.equal(second.win, win);
      assert.equal(creates, 0, "live main is reused, never created again");
    });
  });
}

function checkShareInFlightCreate() {
  const windows = new Map();
  let creates = 0;
  let resolveCreate;
  const pending = new Promise((resolve) => { resolveCreate = resolve; });
  const ensure = createMainWindowGate({
    windows,
    createWindow: () => {
      creates += 1;
      return pending;
    },
  });
  const a = ensure();
  const b = ensure();
  assert.equal(a, b, "concurrent callers share one promise");
  assert.equal(creates, 1);
  const ctx = { win: liveWin("main") };
  windows.set("main", ctx);
  resolveCreate(ctx);
  return a.then((got) => {
    assert.equal(got, ctx);
    return Promise.resolve(ensure()).then((again) => {
      assert.equal(again, ctx);
      assert.equal(creates, 1);
    });
  });
}

function checkRecreateAfterDestroy() {
  const first = liveWin("old");
  const windows = new Map([["main", { win: first }]]);
  let creates = 0;
  const ensure = createMainWindowGate({
    windows,
    createWindow: () => {
      creates += 1;
      const next = { win: liveWin("new") };
      windows.set("main", next);
      return next;
    },
  });
  first.destroy();
  return Promise.resolve(ensure()).then((got) => {
    assert.equal(creates, 1);
    assert.equal(got.win.id, "new");
  });
}

function checkFocusExisting() {
  const win = liveWin("f");
  win.isMinimized = () => true;
  focusExistingWindow(win);
  assert.equal(win.restored, true);
  assert.equal(win.shown, true);
  assert.equal(win.focused, true);
  focusExistingWindow(null);
  focusExistingWindow({ isDestroyed: () => true });
}

function checkSecondInstanceReusesGate() {
  const listeners = new Map();
  const all = [];
  const app = {
    requestSingleInstanceLock: () => true,
    on(event, fn) { listeners.set(event, fn); },
    whenReady() { return Promise.resolve(); },
    quit() { this.quitCalled = true; },
  };
  const BrowserWindow = {
    getAllWindows: () => all,
    getFocusedWindow: () => all[0] || null,
  };
  let ensures = 0;
  const secondArgs = [];
  const result = registerSingleMainWindow({
    app,
    BrowserWindow,
    ensureMainWindow: () => { ensures += 1; },
    recoverErroredWindows: () => { throw new Error("should not recover when empty"); },
    onReady: () => {},
    onSecondInstance: (argv) => { secondArgs.push(argv); },
  });
  assert.equal(result.primary, true);
  listeners.get("second-instance")({}, ["OpenProgram", "--open-session=s1"]);
  assert.equal(ensures, 1);
  assert.deepEqual(secondArgs, [["OpenProgram", "--open-session=s1"]]);
}

// A hidden Quick Entry or screenshot window is not the App's own window.
function checkHiddenHelperWindowsAreNotTheApp() {
  const shell = (platform) => {
    const listeners = new Map();
    const helper = { ...liveWin("overlay"), visible: false, isVisible() { return this.visible; } };
    const main = { ...liveWin("main"), isVisible: () => true, closed: [], on(event, fn) { if (event === "closed") this.closed.push(fn); } };
    const state = { app: [main], ensures: 0, order: [] };
    const app = {
      requestSingleInstanceLock: () => true,
      on(event, fn) { listeners.set(event, fn); },
      whenReady: () => Promise.resolve(),
      quit() {},
    };
    registerSingleMainWindow({
      app,
      BrowserWindow: { getAllWindows: () => [main, helper], getFocusedWindow: () => helper },
      ensureMainWindow: () => { state.ensures += 1; state.order.push("create"); },
      onSecondInstance: () => { state.order.push("session"); },
      appWindows: () => state.app,
      fullWindows: () => state.full ?? state.app,
      platform,
    });
    return { listeners, helper, main, state };
  };

  const open = shell("win32");
  open.listeners.get("second-instance")({}, []);
  assert.equal(open.main.focused, true, "the App's own window is shown, not the focused helper");
  assert.equal(open.helper.shown, undefined);

  const closed = shell("win32");
  closed.state.app = [];
  closed.listeners.get("second-instance")({}, ["OpenProgram", "--open-session=s1"]);
  assert.equal(closed.helper.shown, undefined, "a hidden helper stays hidden");
  assert.deepEqual(closed.state.order, ["session", "create"], "the new window can start on the session asked for");

  const onlySmall = shell("win32");
  onlySmall.state.full = [];
  onlySmall.listeners.get("second-instance")({}, []);
  assert.deepEqual(onlySmall.state.order, ["session", "create"], "starting the App again opens the main window beside a small one");

  // Closing the last App window destroys what is hidden, so window-all-closed can fire.
  for (const [visible, left, destroyed] of [[false, false, true], [true, false, false], [false, true, false]]) {
    const { listeners, helper, main, state } = shell("win32");
    listeners.get("browser-window-created")({}, main);
    helper.visible = visible;
    if (!left) { main.destroy(); state.app = []; }
    for (const fn of main.closed) fn();
    assert.equal(helper.isDestroyed(), destroyed, `visible ${visible}, App window left ${left}`);
  }
  assert.equal(shell("darwin").listeners.has("browser-window-created"), false, "macOS keeps running without a window");
}

async function checkActivateIgnoresHiddenHelperWindows() {
  const listeners = new Map();
  let ensures = 0;
  registerSingleMainWindow({
    app: { requestSingleInstanceLock: () => true, on(event, fn) { listeners.set(event, fn); }, whenReady: () => Promise.resolve() },
    BrowserWindow: { getAllWindows: () => [liveWin("overlay")], getFocusedWindow: () => null },
    ensureMainWindow: () => { ensures += 1; },
    recoverErroredWindows: () => {},
    appWindows: () => [],
    platform: "darwin",
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(ensures, 1);
  listeners.get("activate")();
  assert.equal(ensures, 2);
}

async function checkMacEnablesAccessibilityBeforeWindowCreation() {
  const calls = [];
  const app = {
    requestSingleInstanceLock: () => true,
    on() {},
    whenReady: () => Promise.resolve(),
    setAccessibilitySupportEnabled(enabled) {
      calls.push(["accessibility", enabled]);
    },
  };
  registerSingleMainWindow({
    app,
    BrowserWindow: { getAllWindows: () => [], getFocusedWindow: () => null },
    ensureMainWindow: () => { calls.push(["window"]); },
    platform: "darwin",
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(calls, [["accessibility", true], ["window"]]);
}

async function checkOtherPlatformsLeaveAccessibilityUnchanged() {
  const calls = [];
  const app = {
    requestSingleInstanceLock: () => true,
    on() {},
    whenReady: () => Promise.resolve(),
    setAccessibilitySupportEnabled(enabled) {
      calls.push(["accessibility", enabled]);
    },
  };
  registerSingleMainWindow({
    app,
    BrowserWindow: { getAllWindows: () => [], getFocusedWindow: () => null },
    ensureMainWindow: () => { calls.push(["window"]); },
    platform: "linux",
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(calls, [["window"]]);
}

function checkSecondaryInstanceQuits() {
  const app = {
    requestSingleInstanceLock: () => false,
    on() { throw new Error("secondary must not listen"); },
    whenReady() { throw new Error("secondary must not ready"); },
    quit() { this.quitCalled = true; },
  };
  const result = registerSingleMainWindow({
    app,
    BrowserWindow: { getAllWindows: () => [] },
    ensureMainWindow: () => { throw new Error("no window"); },
  });
  assert.equal(result.primary, false);
  assert.equal(app.quitCalled, true);
}

function checkTrialInstanceTakesNoLock() {
  const app = {
    requestSingleInstanceLock() { throw new Error("a trial must not take the running App's lock"); },
    on() {},
    whenReady: () => new Promise(() => {}),
  };
  const result = registerSingleMainWindow({
    app,
    BrowserWindow: { getAllWindows: () => [] },
    ensureMainWindow: () => {},
    singleInstance: false,
  });
  assert.equal(result.primary, true);
}

// An update's trial starts Chromium only where its helper service may be registered.
function checkTrialStartsChromiumOnlyWhereAllowed() {
  const { chromiumCanStart, inTrial, REFUSED } = require("../../main/self-update/trial-sandbox");
  assert.equal(inTrial({ OPENPROGRAM_TRIAL: "1" }), true);
  assert.equal(inTrial({}), false);
  let asked = 0;
  const run = (status) => () => { asked += 1; return { status }; };
  assert.equal(chromiumCanStart({ platform: "darwin", run: run(0) }), true);
  assert.equal(chromiumCanStart({ platform: "darwin", run: run(REFUSED) }), false);
  // A probe that could not run (no Python, a timeout) leaves the window to be tried.
  assert.equal(chromiumCanStart({ platform: "darwin", run: run(null) }), true);
  assert.equal(chromiumCanStart({ platform: "darwin", run: run(1) }), true);
  asked = 0;
  assert.equal(chromiumCanStart({ platform: "linux", run: run(REFUSED) }), true);
  assert.equal(asked, 0);
}

function checkDestroyedIsNotLive() {
  assert.equal(windowIsLive(null), false);
  assert.equal(windowIsLive({}), false);
  const win = liveWin("x");
  assert.equal(windowIsLive(win), true);
  win.destroy();
  assert.equal(windowIsLive(win), false);
}

Promise.resolve()
  .then(checkReuseLiveMain)
  .then(checkShareInFlightCreate)
  .then(checkRecreateAfterDestroy)
  .then(() => { checkFocusExisting(); })
  .then(checkSecondInstanceReusesGate)
  .then(() => { checkHiddenHelperWindowsAreNotTheApp(); })
  .then(checkActivateIgnoresHiddenHelperWindows)
  .then(checkMacEnablesAccessibilityBeforeWindowCreation)
  .then(checkOtherPlatformsLeaveAccessibilityUnchanged)
  .then(() => { checkSecondaryInstanceQuits(); checkTrialInstanceTakesNoLock(); checkTrialStartsChromiumOnlyWhereAllowed(); })
  .then(() => { checkDestroyedIsNotLive(); })
  .then(() => {
    console.log("window lifecycle check passed");
  })
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  });
