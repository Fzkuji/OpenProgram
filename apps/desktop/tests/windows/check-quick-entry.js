// Tests for apps/desktop/main/windows/quick-entry.js (F1 floating Quick Entry):
// shortcut registration & rebind & will-quit cleanup, frontmost app context
// filtering, hide() ghost-flicker cleanup, resize bounds preservation, and routing.

const assert = require("node:assert/strict");
const path = require("node:path");
const { createQuickEntry } = require("../../main/windows/quick-entry");

/** Quick Entry as Windows runs it: the Worker answers for the front window, the shell takes its picture. */
async function windowsContext() {
  const handlers = new Map();
  const listeners = new Map();
  const asked = [];
  let front = { id: 4242, pid: 7, app: "Notepad", title: "notes.txt - Notepad", selection: "one\ntwo" };
  let sources = [
    { id: "window:1:0", thumbnail: { isEmpty: () => false, toPNG: () => "other" } },
    { id: "window:4242:0", thumbnail: { isEmpty: () => false, toPNG: () => "png" } },
  ];
  const sent = [];
  class Win {
    constructor() { this.webContents = { send: (channel, payload) => sent.push([channel, payload]) }; }
    loadURL() { return Promise.resolve(); }
    once(event, fn) { if (event === "ready-to-show") fn(); }
    on() {} show() {} hide() {} focus() {}
    isDestroyed() { return false; }
  }
  let overlay = null;
  const app = new Win();
  const entry = createQuickEntry({
    BrowserWindow: class extends Win { constructor() { super(); overlay = this; } },
    ipcMain: { handle: (channel, fn) => handlers.set(channel, fn), on: (channel, fn) => listeners.set(channel, fn) },
    path,
    uiOrigin: () => "http://127.0.0.1:18200",
    targetWindow: () => app,
    fetchJson: async (route) => { asked.push(route); return { window: front }; },
    desktopCapturer: { getSources: async () => sources },
    execFile: () => assert.fail("no AppleScript on Windows"),
    platform: "win32",
  });
  listeners.get("quick-entry:listening")({ sender: app.webContents });
  listeners.get("quick-entry:listening")({ sender: app.webContents });
  assert.deepEqual(asked, [`/api/screenshot/front-window?exclude_pid=${process.pid}`], "asked once ahead of the first use");
  await entry.open();
  const context = { appName: "Notepad", windowTitle: "notes.txt - Notepad", windowId: 4242, selection: "one\ntwo" };
  assert.deepEqual(sent.pop(), ["quick-entry:show", context]);
  const submit = (extra) => handlers.get("quick-entry:submit")({ sender: overlay.webContents }, { text: "What is this?", ...extra });
  assert.equal(await submit({ includePicture: true }), true);
  assert.deepEqual(sent.pop()[1].picture, { png: "png", name: "Notepad.png" });
  assert.equal(await submit({}), true);
  assert.equal("picture" in sent.pop()[1], false);
  assert.equal(await submit({ includePicture: true, includeContext: false }), true);
  assert.equal("picture" in sent.pop()[1], false, "a removed window sends no picture");
  sources = [];
  assert.equal(await submit({ includePicture: true }), true);
  assert.equal(sent.pop()[1].picture, null, "a window that closed is reported");
  front = null;
  assert.equal(await entry.captureFrontAppContext(), null);
}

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
  let target = targetWin;
  let created = null;
  const strangerSender = { send() {} };

  let frontStdout = "Xcode\tContentView.swift — OpenProgram";
  let selectedStdout = "let x = 1\n";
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
    targetWindow: () => target,
    ensureMainWindow: async () => created,
    execFile: (_cmd, args, _opts, cb) => (args[1].includes("AXSelectedText")
      ? (selectedStdout === null ? cb(new Error("no selection")) : cb(null, selectedStdout)) : cb(null, frontStdout)),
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
  assert.deepEqual(showMsg[1], { appName: "Xcode", windowTitle: "ContentView.swift — OpenProgram", selection: "let x = 1" });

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
  selectedStdout = null;
  await qe.open();
  onHandlers.get("quick-entry:listening")({ sender: targetWin.webContents });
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

  // The selection toolbar hands over what it has read; the program in front is not read again.
  const given = { appName: "Word", selection: "bonjour", windowId: 5 };
  await qe.open(given);
  assert.deepEqual(await handlers.get("quick-entry:context")({ sender: overlay.webContents }), given);

  // 6. Close IPC from overlay hides cleanly
  await qe.open();
  assert.equal(overlay.visible, true);
  onHandlers.get("quick-entry:close")({ sender: overlay.webContents });
  assert.equal(overlay.visible, false);
  assert.equal(overlay.opacity, 0);

  // 7. With no App window the prompt waits for the new window's page to listen
  target = null;
  const newWin = new FakeWindow({});
  created = { id: "main", win: newWin };
  await qe.open();
  const waitingSubmit = handlers.get("quick-entry:submit")({ sender: overlay.webContents }, { text: "First thing", mode: "new-chat" });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(newWin.sent.length, 0, "nothing is sent to a page that is still loading");
  onHandlers.get("quick-entry:listening")({ sender: newWin.webContents });
  assert.equal(await waitingSubmit, true);
  assert.deepEqual(newWin.sent.map(([ch, payload]) => [ch, payload.text]), [["quick-entry:deliver", "First thing"]]);
  assert.equal(overlay.visible, false);

  // 8. A prompt no window took is reported and stays in the box
  for (const gone of [new FakeWindow({}), null]) {
    created = gone && { id: "main", win: gone };
    await qe.open();
    const shows = overlay.sent.filter(([ch]) => ch === "quick-entry:show").length;
    const lost = handlers.get("quick-entry:submit")({ sender: overlay.webContents }, { text: "Keep me", mode: "new-chat" });
    await new Promise((resolve) => setImmediate(resolve));
    for (const fn of gone?.onceEvents.closed || []) fn();
    assert.equal(await lost, false);
    assert.equal(overlay.visible, true);
    assert.equal(overlay.sent.filter(([ch]) => ch === "quick-entry:show").length, shows, "the page is not told to clear its text");
  }

  // 9. Another module's message waits for the page the same way
  assert.equal(await qe.deliver(undefined, "live-control:toggle-inline"), false);
  const freshWin = new FakeWindow({});
  const waitingMessage = qe.deliver(freshWin, "live-control:toggle-inline");
  assert.equal(freshWin.sent.length, 0);
  onHandlers.get("quick-entry:listening")({ sender: freshWin.webContents });
  assert.equal(await waitingMessage, true);
  assert.deepEqual(freshWin.sent.map(([ch]) => ch), ["live-control:toggle-inline"]);

  // 10. On Windows the Worker names the window in front; its picture goes along when asked for
  await windowsContext();

  // 11. will-quit cleans up accelerator
  for (const fn of appListeners["will-quit"] || []) fn();
  assert.equal(registered.size, 0);

  console.log("quick-entry: fullscreen panel, hide flicker cleanup, resize, and routing OK");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
