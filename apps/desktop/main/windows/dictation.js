// Dictation in any program: the small box a system-wide shortcut opens.
//
// "dictate" shows a bar that records and never takes the keyboard, so the
// cursor stays where it is; "rewrite" shows a box with a field for the
// request, spoken or typed. Pressing the shortcut again ends the recording.
// The page /menu-overlay/dictation records, transcribes and asks the model;
// this module asks the Worker where the user is, then has it write the text
// at the cursor. Where the Worker cannot write (macOS, Linux, a password
// field, an elevated program) the text goes to the clipboard and the box says so.

const { systemDarkArgument } = require("./system-appearance");

const SIZE = {
  dictate: { width: 340, height: 44 },
  rewrite: { width: 460, height: 132 },
};
// Transparent room around the box for its shadow; the page leaves it too.
const GUTTER = 24;
const ABOVE_EDGE = 32;
const NOTICE_MS = 5000;
const LOAD_TIMEOUT_MS = 5000;
const NOTHING = Object.freeze({ window: 0, app: "", selection: "", selection_too_long: false, refused: "" });

function createDictation({
  app,
  BrowserWindow,
  ipcMain,
  globalShortcut,
  screen,
  clipboard,
  path,
  uiOrigin,
  fetchJson,
  postJson,
  platform = process.platform,
}) {
  let box = null;
  let loadedUrl = "";
  let run = null; // the open box: { id, mode, window, app, selection, copied, refused, state }
  let runs = 0;
  let noticeTimer = null;
  let registered = [];
  let willQuitHooked = false;

  const live = () => Boolean(box && !box.isDestroyed());
  const fromBox = (event) => live() && event?.sender === box.webContents;

  /** What the page needs of the run. */
  function forPage() {
    if (!run) return null;
    const { id, mode, app: program, selection, copied, refused } = run;
    return { id, mode, app: program, selection, copied, refused };
  }

  function ensureWindow() {
    if (live()) return box;
    loadedUrl = "";
    const win = new BrowserWindow({
      width: SIZE.dictate.width + GUTTER * 2,
      height: SIZE.dictate.height + GUTTER * 2,
      show: false,
      frame: false,
      transparent: true,
      backgroundColor: "#00000000",
      resizable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      hasShadow: false,
      alwaysOnTop: true,
      focusable: false,
      ...(platform === "darwin" ? { type: "panel" } : {}),
      webPreferences: {
        preload: path.join(__dirname, "..", "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        backgroundThrottling: false,
        additionalArguments: [
          "--openprogram-window-id=dictation",
          "--openprogram-surface=dictation",
          systemDarkArgument(),
        ],
      },
    });
    win.setMenuBarVisibility?.(false);
    win.setAlwaysOnTop(true, "screen-saver");
    win.on("closed", () => {
      if (box !== win) return;
      box = null;
      run = null;
    });
    box = win;
    return win;
  }

  async function load(win) {
    const url = `${uiOrigin()}/menu-overlay/dictation`;
    if (loadedUrl === url) return true;
    let timer;
    const late = new Promise((resolve) => { timer = setTimeout(() => resolve(false), LOAD_TIMEOUT_MS); });
    const loaded = Promise.resolve(win.loadURL(url)).then(() => true, () => false);
    const ok = await Promise.race([loaded, late]);
    clearTimeout(timer);
    loadedUrl = ok ? url : "";
    return ok;
  }

  /** Show the box at the bottom of the screen the cursor is on; only a box that is typed into takes the keyboard. */
  function reveal(win, mode, takesKeyboard) {
    const zoom = Number(win.webContents.getZoomFactor?.()) || 1;
    const width = Math.round((SIZE[mode].width + GUTTER * 2) * zoom);
    const height = Math.round((SIZE[mode].height + GUTTER * 2) * zoom);
    const area = screen.getDisplayNearestPoint(screen.getCursorScreenPoint()).workArea;
    win.setBounds({
      x: Math.round(area.x + (area.width - width) / 2),
      y: Math.round(area.y + area.height - height - (ABOVE_EDGE - GUTTER) * zoom),
      width,
      height,
    });
    win.setFocusable?.(takesKeyboard);
    // A window that becomes focusable gets a taskbar button on Windows.
    win.setSkipTaskbar?.(true);
    if (platform === "darwin") {
      win.setVisibleOnAllWorkspaces?.(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
    }
    if (takesKeyboard) {
      win.show();
      win.focus();
    } else {
      win.showInactive();
    }
  }

  function close() {
    clearTimeout(noticeTimer);
    run = null;
    if (!live()) return;
    // The page stops the microphone when its run ends.
    box.webContents.send("dictation:run", null);
    box.hide();
  }

  async function open(mode) {
    clearTimeout(noticeTimer);
    const mine = { id: ++runs, mode, ...NOTHING, copied: false, state: "opening" };
    run = mine;
    const found = platform === "win32"
      ? (await Promise.resolve(fetchJson("/api/dictation/target")).catch(() => null))?.target
      : null;
    if (run !== mine) return;
    const target = found || NOTHING;
    Object.assign(mine, { window: Number(target.window) || 0, app: String(target.app || "") });
    // Only these two are certain before the text exists: the cursor can move until then.
    if (["password", "elevated"].includes(target.refused)) mine.refused = target.refused;
    if (mode === "rewrite" && !mine.refused) {
      if (target.selection_too_long) mine.refused = "too-long";
      else if (String(target.selection || "").trim()) mine.selection = String(target.selection);
      else {
        // The program does not say what is selected: the text the user copied stands in, and the result is copied.
        mine.selection = String(clipboard.readText() || "");
        mine.copied = true;
        if (!mine.selection.trim()) mine.refused = "no-selection";
        else if (mine.selection.length > 20_000) mine.refused = "too-long";
      }
    }
    const win = ensureWindow();
    if (!(await load(win)) || run !== mine) {
      if (run === mine) close();
      return;
    }
    mine.state = "open";
    win.webContents.send("dictation:run", forPage());
    reveal(win, mode, mode === "rewrite" && !mine.refused);
    if (mine.refused) notice(mine);
  }

  /** Leave the box up long enough to read, then hide it. */
  function notice(mine) {
    mine.state = "notice";
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { if (run === mine) close(); }, NOTICE_MS);
  }

  /** The shortcut of `mode`: opens the box, or ends the recording of the one that is open. */
  function press(mode) {
    if (run?.state === "opening" || run?.state === "writing") return Promise.resolve();
    if (run?.state === "open") {
      box.webContents.send("dictation:finish");
      return Promise.resolve();
    }
    return open(mode);
  }

  function registerShortcuts(accelerators) {
    for (const accelerator of registered) {
      try { globalShortcut.unregister(accelerator); } catch (_error) { /* gone with the system's own release */ }
    }
    registered = [];
    for (const mode of ["dictate", "rewrite"]) {
      const accelerator = accelerators?.[mode];
      if (!accelerator) continue;
      try {
        if (globalShortcut.register(accelerator, () => { void press(mode); })) registered.push(accelerator);
      } catch (_error) { /* a key Electron cannot register */ }
    }
    if (registered.length && !willQuitHooked) {
      willQuitHooked = true;
      app.on("will-quit", () => registerShortcuts(null));
    }
    return registered.length;
  }

  ipcMain.handle("dictation:current", (event) => (fromBox(event) ? forPage() : null));

  // The finished text of a run. Answers null when it was written, else why it is on the clipboard instead.
  ipcMain.handle("dictation:insert", async (event, payload) => {
    const mine = run;
    if (!fromBox(event) || !mine || payload?.id !== mine.id || mine.state !== "open") return null;
    const text = typeof payload.text === "string" ? payload.text : "";
    if (!text.trim()) {
      close();
      return null;
    }
    mine.state = "writing";
    let result = null;
    if (platform === "win32" && !mine.copied) {
      const rewriting = mine.mode === "rewrite";
      // Hiding the box gives the keyboard back to the program.
      if (rewriting) box.hide();
      result = await Promise.resolve(postJson("/api/dictation/insert", rewriting
        ? { text, window: mine.window, selection: mine.selection, paste: true }
        : { text })).catch(() => null);
    }
    if (result?.inserted) {
      if (run === mine) close();
      return null;
    }
    clipboard.writeText(text);
    if (run !== mine || !live()) return null;
    reveal(box, mine.mode, false);
    notice(mine);
    return String(result?.reason || "copied");
  });

  ipcMain.on("dictation:close", (event) => {
    if (fromBox(event)) close();
  });

  // An error the box shows by itself: it stays long enough to read.
  ipcMain.on("dictation:failed", (event, id) => {
    if (fromBox(event) && run && run.id === id && run.state === "open") notice(run);
  });

  return { close, press, registerShortcuts };
}

module.exports = { createDictation };
