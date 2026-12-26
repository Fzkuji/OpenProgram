// Dictation in any program: the small box a system-wide shortcut opens.
//
// "dictate" shows a bar that records and never takes the keyboard, so the
// cursor stays where it is; "rewrite" shows a box with a field for the
// request, spoken or typed. Pressing the shortcut again ends the recording,
// and so does releasing it when it was held while speaking: Electron reports
// only the press, so the Worker watches the key. Esc discards a dictation.
// The page /menu-overlay/dictation records, transcribes and asks the model;
// this module asks the Worker where the user is, then has it write the text
// at the cursor. Where the Worker cannot write (Wayland, a missing
// permission, a password field, an elevated program, a program that ignores
// the paste) the text goes to the clipboard and the box says so. When the box
// itself cannot open, a system notification gives the reason.

const { text } = require("../app-language");
const { systemDarkArgument } = require("./system-appearance");

const SIZE = {
  // The bar is 340 wide while it records, and takes all of this for a reason.
  dictate: { width: 420, height: 44 },
  rewrite: { width: 460, height: 132 },
};
// Transparent room around the box for its shadow; the page leaves it too.
const GUTTER = 24;
const ABOVE_EDGE = 32;
const NOTICE_MS = 5000;
// A reason is a sentence or two, some with a button that opens the settings.
const REASON_MS = 12_000;
const LOAD_TIMEOUT_MS = 5000;
// A shortcut that stays down this long is held while speaking; a shorter press starts the recording.
const HOLD_MS = 400;
// The Worker answers after 15 seconds at the latest while the key stays down.
const HELD_TIMEOUT_MS = 20_000;
// Where the key cannot be watched: presses closer than this are the key repeating, not a second press.
const REPEAT_MS = 700;
const NOTHING = Object.freeze({ window: 0, app: "", selection: "", selection_too_long: false, refused: "" });

/** The key of an accelerator without its modifiers: "D" of "CmdOrCtrl+Alt+D". */
function mainKey(accelerator) {
  return String(accelerator).split("+").filter(Boolean).at(-1) || "Plus";
}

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
  notify = () => {},
  openSettings = () => {},
  platform = process.platform,
  now = Date.now,
}) {
  let box = null;
  let loadedUrl = "";
  let run = null; // the open box: { id, mode, window, app, selection, copied, refused, state }
  let runs = 0;
  let noticeTimer = null;
  let registered = [];
  let refusedKeys = new Set(); // shortcuts another program holds, each reported once
  let escapeTaken = false;
  let lastPress = 0;
  let pageReady = null; // settles when the loaded page asks for its run
  let loading = null; // the load under way
  let warm = false; // the first press finds the box and what the Worker needs for it loaded
  let appListens = false; // a page of the App runs, so the Worker answers
  let willQuitHooked = false;

  /** A system notification; `page` is the settings page a click on it opens. */
  const say = (en, zh, page = "") => notify(text(en, zh), page);

  const live = () => Boolean(box && !box.isDestroyed());
  const fromBox = (event) => live() && event?.sender === box.webContents;

  /** What the page needs of the run. */
  function forPage() {
    if (!run) return null;
    const { id, mode, app: program, selection, copied, typed, refused } = run;
    return { id, mode, app: program, selection, copied, typed, refused };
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
      takeEscape(false);
      box = null;
      run = null;
    });
    box = win;
    return win;
  }

  /** Whether the page is there and listens. An error page loads as well, but never asks for its run. */
  function load(win) {
    return loading ??= loadPage(win).finally(() => { loading = null; });
  }

  async function loadPage(win) {
    const url = `${uiOrigin()}/menu-overlay/dictation`;
    if (loadedUrl === url) return true;
    let timer;
    const late = new Promise((resolve) => { timer = setTimeout(() => resolve(false), LOAD_TIMEOUT_MS); });
    const asked = new Promise((resolve) => { pageReady = () => resolve(true); });
    const loaded = Promise.resolve(win.loadURL(url)).then(() => asked, () => false);
    const ok = await Promise.race([loaded, late]);
    clearTimeout(timer);
    loadedUrl = ok ? url : "";
    return ok;
  }

  /** Load the box and the Worker's desktop modules ahead: that takes seconds, in which the user already speaks. */
  async function prepare() {
    if (warm || !appListens || !registered.length) return;
    warm = true;
    await Promise.resolve(fetchJson("/api/dictation/target")).catch(() => null);
    if (!run) await load(ensureWindow());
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

  /** Esc discards a dictation. Its bar never has the keyboard, so the key is taken system-wide while it records. */
  function takeEscape(take) {
    if (take === escapeTaken) return;
    try {
      if (take) escapeTaken = Boolean(globalShortcut.register("Escape", close));
      else {
        escapeTaken = false;
        globalShortcut.unregister("Escape");
      }
    } catch (_error) { /* the × on the bar does the same */ }
  }

  function close() {
    clearTimeout(noticeTimer);
    takeEscape(false);
    run = null;
    if (!live()) return;
    // The page stops the microphone when its run ends.
    box.webContents.send("dictation:run", null);
    box.hide();
  }

  /** End the recording when a shortcut that was held while speaking is released. */
  async function watchKey(mine, key) {
    const pressed = now();
    let seen = false;
    mine.watching = true;
    for (;;) {
      const answer = await Promise.resolve(
        fetchJson(`/api/dictation/held?key=${encodeURIComponent(key)}`, HELD_TIMEOUT_MS)).catch(() => null);
      if (run !== mine) return;
      if (answer?.seconds > 0) seen = true;
      if (answer?.known && answer.down) continue;
      mine.watching = false;
      mine.unwatched = !answer?.known;
      // Released before the box was there: nothing was recorded, so the recording goes on until the next press.
      if (answer?.known && seen && now() - pressed >= HOLD_MS && mine.state === "open") {
        box.webContents.send("dictation:finish");
      }
      return;
    }
  }

  /** `given` is what a caller has already read of the program in front (selection-toolbar.js). */
  async function open(mode, key, given = null) {
    clearTimeout(noticeTimer);
    const mine = { id: ++runs, mode, ...NOTHING, copied: false, typed: Boolean(given), state: "opening", watching: false };
    run = mine;
    if (key) void watchKey(mine, key);
    const found = given || (await Promise.resolve(fetchJson("/api/dictation/target")).catch(() => null))?.target;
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
      if (run === mine) {
        close();
        say("Dictation did not start: OpenProgram's Worker does not answer. Open OpenProgram and try again.",
          "听写没有开始：OpenProgram 的后台没有响应。请打开 OpenProgram 后再试。");
      }
      return;
    }
    mine.state = "open";
    win.webContents.send("dictation:run", forPage());
    reveal(win, mode, mode === "rewrite" && !mine.refused);
    if (mine.refused) notice(mine, REASON_MS);
    else takeEscape(mode === "dictate");
  }

  /** Leave the box up long enough to read, then hide it. */
  function notice(mine, time = NOTICE_MS) {
    mine.state = "notice";
    takeEscape(false);
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { if (run === mine) close(); }, time);
  }

  /** The shortcut of `mode`: opens the box, or ends the recording of the one that is open. */
  function press(mode, accelerator = "") {
    const repeats = now() - lastPress < REPEAT_MS;
    lastPress = now();
    // A key that stays down can be reported again and again.
    if (run?.state === "opening" || run?.state === "writing" || run?.watching) return Promise.resolve();
    if (run?.state === "open" && run.unwatched && repeats) return Promise.resolve();
    if (run?.state === "open") {
      box.webContents.send("dictation:finish");
      return Promise.resolve();
    }
    return open(mode, accelerator && mainKey(accelerator));
  }

  /** The rewrite box for text another part of the App has read; the microphone waits until it is pressed. */
  function rewrite(target) {
    if (run) close();
    return open("rewrite", "", target);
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
        if (globalShortcut.register(accelerator, () => { void press(mode, accelerator); })) {
          registered.push(accelerator);
          refusedKeys.delete(accelerator);
          continue;
        }
      } catch (_error) { /* a key Electron cannot register */ }
      if (refusedKeys.has(accelerator)) continue;
      refusedKeys.add(accelerator);
      say(`Another program uses ${accelerator}. Choose another dictation shortcut in Settings → Keyboard shortcuts.`,
        `${accelerator} 已被其他程序占用，请在 设置 → 快捷键 里为听写换一个。`, "keyboard");
    }
    void prepare();
    if (registered.length && !willQuitHooked) {
      willQuitHooked = true;
      app.on("will-quit", () => registerShortcuts(null));
    }
    return registered.length;
  }

  // A page of the App has started (main/preload.js).
  ipcMain.on("quick-entry:listening", () => {
    appListens = true;
    void prepare();
  });

  ipcMain.handle("dictation:current", (event) => {
    if (!fromBox(event)) return null;
    pageReady?.();
    // The run is sent once the box opens; one that is still opening is not the page's yet.
    return run?.state === "opening" ? null : forPage();
  });

  // The finished text of a run. Answers null when it was written, else why it is on the clipboard instead;
  // "written" when it was and `keep` leaves the box open for what the page has to say about it.
  ipcMain.handle("dictation:insert", async (event, payload) => {
    const mine = run;
    if (!fromBox(event) || !mine || payload?.id !== mine.id || mine.state !== "open") return null;
    const text = typeof payload.text === "string" ? payload.text : "";
    if (!text.trim()) {
      close();
      return null;
    }
    mine.state = "writing";
    takeEscape(false);
    let result = null;
    if (!mine.copied) {
      const rewriting = mine.mode === "rewrite";
      // Hiding the box gives the keyboard back to the program.
      if (rewriting) box.hide();
      result = await Promise.resolve(postJson("/api/dictation/insert", rewriting
        ? { text, window: mine.window, selection: mine.selection, paste: true }
        : { text })).catch(() => null);
    }
    if (result?.inserted) {
      if (run !== mine) return null;
      if (payload.keep === true) {
        notice(mine, REASON_MS);
        return "written";
      }
      close();
      return null;
    }
    clipboard.writeText(text);
    if (run !== mine || !live()) return null;
    reveal(box, mine.mode, false);
    const reason = String(result?.reason || "copied");
    notice(mine, reason === "copied" || reason === "unsupported" ? NOTICE_MS : REASON_MS);
    return reason;
  });

  ipcMain.on("dictation:close", (event) => {
    if (fromBox(event)) close();
  });

  // An error the box shows by itself: it stays long enough to read.
  ipcMain.on("dictation:failed", (event, id) => {
    if (fromBox(event) && run && run.id === id && run.state === "open") notice(run, REASON_MS);
  });

  ipcMain.on("dictation:settings", (event, page) => {
    if (!fromBox(event) || !/^[a-z-]{1,40}$/.test(String(page))) return;
    close();
    void openSettings(String(page));
  });

  return { close, press, registerShortcuts, rewrite };
}

module.exports = { createDictation };
