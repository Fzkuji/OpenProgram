// Tests for apps/desktop/main/windows/quick-entry.js (F1 floating Quick Entry):
// shortcut registration & rebind & will-quit cleanup, frontmost app context
// filtering, hide() ghost-flicker cleanup, resize bounds preservation, and routing.

const assert = require("node:assert/strict");
const path = require("node:path");
const { createQuickEntry } = require("../../main/windows/quick-entry");

async function main() {
  const registered = new Map();
  const unregistered = [];
  const appListeners = {};
  const handlers = new Map();
  const onHandlers = new Map();

  class FakeWindow {
    static all = [];
    constructor(opts) {
      this.opts = opts;
      this.visible = false;
      this.focused = false;
      this.opacity = opts.opacity ?? 1;
      this.alwaysOnTop = [Boolean(opts.alwaysOnTop)];
      this.menuBarVisible = true;
      this.bounds = null;
      this.workspaces = null;
      this.url = "";
      this.sent = [];
      this.events = {};
      this.onceEvents = {};
      this.webContents = {
        send: (ch, payload) => this.sent.push([ch, payload]),
      };
      FakeWindow.all.push(this);
    }
    loadURL(url) {
      this.url = url;
      const list = this.onceEvents["ready-to-show"] || [];
      this.onceEvents["ready-to-show"] = [];
      for (const fn of list) fn();
      return Promise.resolve();
    }
    setBounds(b) { this.bounds = b; }
    getBounds() { return this.bounds; }
    setOpacity(v) { this.opacity = v; }
    setAlwaysOnTop(flag, level) { this.alwaysOnTop = level ? [flag, level] : [flag]; }
    setMenuBarVisibility(v) { this.menuBarVisible = v; }
    setVisibleOnAllWorkspaces(flag, opts) { this.workspaces = opts ? [flag, opts] : [flag]; }
    on(ev, fn) { (this.events[ev] ||= []).push(fn); }
    once(ev, fn) { (this.onceEvents[ev] ||= []).push(fn); }
    show() { this.visible = true; }
    hide() { this.visible = false; }
    focus() { this.focused = true; }
    restore() {}
    isMinimized() { return false; }
    isVisible() { return this.visible; }
    isDestroyed() { return false; }
  }

  const targetWin = new FakeWindow({});
  const strangerSender = { send() {} };

  let frontStdout = "Xcode\tContentView.swift — OpenProgram";
  const qe = createQuickEntry({
    app: {
      on: (ev, fn) => { (appListeners[ev] ||= []).push(fn); },
    },
    BrowserWindow: FakeWindow,
    ipcMain: {
      handle: (ch, fn) => handlers.set(ch, fn),
      on: (ch, fn) => onHandlers.set(ch, fn),
    },
    globalShortcut: {
      register: (accel, fn) => { registered.set(accel, fn); return true; },
      unregister: (accel) => { unregistered.push(accel); registered.delete(accel); },
    },
    screen: {
      getCursorScreenPoint: () => ({ x: 400, y: 200 }),
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }),
    },
    path,
    uiOrigin: () => "http://127.0.0.1:18200",
    targetWindow: () => targetWin,
    execFile: (_cmd, _args, _opts, cb) => cb(null, frontStdout),
    platform: "darwin",
  });

  // 1. Shortcut registration + rebind + will-quit unregister
  assert.equal(qe.registerShortcut("Alt+Shift+Space"), true);
  assert.ok(registered.has("Alt+Shift+Space"));
  assert.equal(qe.registerShortcut("CmdOrCtrl+Alt+Space"), true);
  assert.ok(unregistered.includes("Alt+Shift+Space"));
  assert.ok(registered.has("CmdOrCtrl+Alt+Space"));

  // 2. Toggle opens cleanly above fullscreen spaces
  const opened = await qe.toggle();
  assert.equal(opened, true);
  const overlay = FakeWindow.all.find((w) => w.url.endsWith("/menu-overlay/quick-entry"));
  assert.ok(overlay, "overlay window created and loaded quick-entry route");
  assert.equal(overlay.visible, true);
  assert.equal(overlay.opacity, 1);
  assert.equal(overlay.bounds.x, 420); // (1440 - 600) / 2
  assert.equal(overlay.bounds.height, 172);
  assert.equal(overlay.opts.type, "panel");
  assert.equal(overlay.opts.backgroundColor, "#00000000");
  assert.equal(overlay.opts.hasShadow, true);
  assert.deepEqual(overlay.alwaysOnTop, [true, "screen-saver"]);
  assert.deepEqual(overlay.workspaces, [true, { visibleOnFullScreen: true, skipTransformProcessType: true }]);
  assert.equal(overlay.menuBarVisible, false);
  assert.ok(overlay.opts.webPreferences.additionalArguments.includes("--openprogram-surface=quick-entry"));
  const showMsg = overlay.sent.find(([ch]) => ch === "quick-entry:show");
  assert.deepEqual(showMsg[1], { appName: "Xcode", windowTitle: "ContentView.swift — OpenProgram" });

  // 3. Resize downward preserves top-left (x, y) and rejects stranger sender
  const initY = overlay.bounds.y;
  onHandlers.get("quick-entry:resize")({ sender: strangerSender }, 376);
  assert.equal(overlay.bounds.height, 172);
  onHandlers.get("quick-entry:resize")({ sender: overlay.webContents }, 376);
  assert.equal(overlay.bounds.x, 420);
  assert.equal(overlay.bounds.y, initY);
  assert.equal(overlay.bounds.height, 376);

  // 4. Toggle hides cleanly and strips opacity/alwaysOnTop/allWorkspaces
  assert.equal(await qe.toggle(), false);
  assert.equal(overlay.visible, false);
  assert.equal(overlay.opacity, 0);
  assert.deepEqual(overlay.alwaysOnTop, [false]);
  assert.deepEqual(overlay.workspaces, [false]);

  // Own app name should yield null context
  frontStdout = "OpenProgram Dev\tChat";
  assert.equal(await qe.captureFrontAppContext(), null);

  // 5. Submit rejects stranger sender; forwards projectId for new-chat and sessionId for session
  assert.equal(await handlers.get("quick-entry:submit")({ sender: strangerSender }, { text: "hi" }), false);
  frontStdout = "Terminal\tzsh";
  await qe.open();
  const okNew = await handlers.get("quick-entry:submit")(
    { sender: overlay.webContents },
    { text: "Explain this trace", mode: "new-chat", projectId: "proj-op", includeContext: true },
  );
  assert.equal(okNew, true);
  assert.equal(overlay.visible, false);
  assert.equal(targetWin.visible, true);
  assert.equal(targetWin.focused, true);
  const deliveredNew = targetWin.sent.filter(([ch]) => ch === "quick-entry:deliver").pop();
  assert.deepEqual(deliveredNew[1], {
    text: "Explain this trace",
    mode: "new-chat",
    projectId: "proj-op",
    sessionId: null,
    appContext: { appName: "Terminal", windowTitle: "zsh" },
    autoSend: true,
  });

  await qe.open();
  const okSession = await handlers.get("quick-entry:submit")(
    { sender: overlay.webContents },
    { text: "Follow up", mode: "session", sessionId: "s-42", includeContext: false },
  );
  assert.equal(okSession, true);
  const deliveredSession = targetWin.sent.filter(([ch]) => ch === "quick-entry:deliver").pop();
  assert.deepEqual(deliveredSession[1], {
    text: "Follow up",
    mode: "session",
    projectId: null,
    sessionId: "s-42",
    appContext: null,
    autoSend: true,
  });

  // 6. Close IPC from overlay hides cleanly
  await qe.open();
  assert.equal(overlay.visible, true);
  onHandlers.get("quick-entry:close")({ sender: overlay.webContents });
  assert.equal(overlay.visible, false);
  assert.equal(overlay.opacity, 0);

  // 7. will-quit cleans up accelerator
  for (const fn of appListeners["will-quit"] || []) fn();
  assert.equal(registered.size, 0);

  console.log("quick-entry: fullscreen panel, hide flicker cleanup, resize, and routing OK");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
