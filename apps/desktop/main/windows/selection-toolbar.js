// A small toolbar beside text the user has selected in any program:
// Translate, Explain, Rewrite and Ask. Off until it is switched on (Settings →
// General, or the tray menu).
//
// While it is on, the Worker watches the mouse button and answers when a drag
// or a double click has selected text in another program
// (openprogram/interfaces/server/routes/selection.py). The text stays on this
// computer until the user presses a button. The toolbar never takes the
// keyboard when the mouse opened it, so the program keeps its selection; its
// shortcut (app.selectionToolbar, none by default) opens it with the keyboard
// in it and also works while the toolbar is off.
//
// The page /menu-overlay/selection draws it and asks for the translation or
// the explanation. "Rewrite" is the dictation box (dictation.js), "Ask" is
// Quick Entry (quick-entry.js), and "Replace" writes through the same route as
// dictation. A press of the mouse elsewhere closes the row of buttons; an
// answer stays until it is closed or other text is selected. What is dragged or
// double-clicked in the toolbar itself selects nothing in the program behind it.
"use strict";

const fs = require("node:fs");
const nodePath = require("node:path");
const { text } = require("../app-language");
const { systemDarkArgument } = require("./system-appearance");

const FILE_NAME = "selection-toolbar.json";
// Transparent room around the toolbar for its shadow; the page leaves it too.
const GUTTER = 24;
const BELOW = 14;
const LARGEST = { width: 460, height: 420 };
const BAR_MS = 10_000;
const LOAD_TIMEOUT_MS = 5000;
// The first reading loads what the Worker reads a selection with, which takes seconds.
const CURRENT_TIMEOUT_MS = 15_000;
// The Worker answers after 15 seconds at the latest.
const RETRY_MS = 5000;
const UNAVAILABLE_MS = 60_000;
const MAX_EXCLUDED = 200;
const MAX_NAME = 200;

// Programs that hold passwords. The user can take them off the list.
const DEFAULT_EXCLUDED = Object.freeze([
  "1Password", "Bitwarden", "Dashlane", "Enpass", "KeePass", "KeePassXC", "Keeper", "Keychain Access", "LastPass",
  "NordPass", "Passwords", "Proton Pass", "RoboForm", "Strongbox",
]);

function cleanNames(names) {
  const seen = new Set();
  return names.map((name) => String(name).trim().slice(0, MAX_NAME)).filter((name) => {
    const key = name.toLowerCase();
    return name && !seen.has(key) && seen.add(key);
  }).slice(0, MAX_EXCLUDED);
}

/** `{enabled, excluded, translateTo}`; translateTo is a language's English name, "" for the interface's. */
function createSettings({ filePath, fileSystem = fs }) {
  let value = { enabled: false, excluded: [...DEFAULT_EXCLUDED], translateTo: "" };
  const merged = (from) => ({
    enabled: typeof from?.enabled === "boolean" ? from.enabled : value.enabled,
    excluded: Array.isArray(from?.excluded) ? cleanNames(from.excluded) : value.excluded,
    translateTo: typeof from?.translateTo === "string" && /^[A-Za-z][A-Za-z ()-]{0,40}$|^$/.test(from.translateTo)
      ? from.translateTo : value.translateTo,
  });
  try {
    value = merged(JSON.parse(fileSystem.readFileSync(filePath, "utf8")));
  } catch { /* never changed */ }
  return {
    get: () => ({ ...value, excluded: [...value.excluded] }),
    /** Throws when the change cannot be kept, so that no page shows it as made. */
    set(patch) {
      const next = merged(patch);
      fileSystem.mkdirSync(nodePath.dirname(filePath), { recursive: true });
      const temporary = `${filePath}.tmp-${process.pid}`;
      fileSystem.writeFileSync(temporary, `${JSON.stringify({ version: 1, ...next })}\n`, "utf8");
      fileSystem.renameSync(temporary, filePath);
      value = next;
    },
  };
}

function createSelectionToolbar({
  app,
  BrowserWindow,
  ipcMain,
  globalShortcut,
  screen,
  clipboard,
  path = nodePath,
  uiOrigin,
  settings,
  ownsPage,
  fetchJson,
  postJson,
  rewrite,
  ask,
  openSettings = () => {},
  notify = () => {},
  onChange = () => {},
  onHidden = () => {}, // it is hidden and leads nowhere else: the App can be without a window now
  platform = process.platform,
  processId = process.pid,
  setTimeout: later = setTimeout,
  clearTimeout: cancel = clearTimeout,
}) {
  let win = null;
  let loadedUrl = "";
  let loading = null;
  let pageReady = null;
  let run = null; // the open toolbar: { id, state: "bar" | "answer", busy, window, app, selection, keyboard, at }
  let runs = 0;
  let hideTimer = null;
  let escapeTaken = false;
  let appListens = false; // a page of the App runs, so the Worker answers
  let watching = null; // the watch under way: { controller }
  let registered = null;
  let refusedKey = "";
  let willQuitHooked = false;
  let reading = false; // the shortcut's reading of the selection is under way

  const live = () => Boolean(win && !win.isDestroyed());
  const fromToolbar = (event) => live() && event?.sender === win.webContents;
  const say = (en, zh, page = "") => notify(text(en, zh), page);

  function forPage() {
    if (!run) return null;
    const { id, app: program, selection, keyboard } = run;
    return { id, app: program, selection, keyboard, translateTo: settings.get().translateTo };
  }

  function ensureWindow() {
    if (live()) return win;
    loadedUrl = "";
    const made = new BrowserWindow({
      width: LARGEST.width + GUTTER * 2,
      height: LARGEST.height + GUTTER * 2,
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
        additionalArguments: ["--openprogram-window-id=selection", "--openprogram-surface=selection", systemDarkArgument()],
      },
    });
    made.setMenuBarVisibility?.(false);
    made.setAlwaysOnTop(true, "screen-saver");
    made.on("closed", () => {
      if (win !== made) return;
      takeEscape(false);
      win = null;
      run = null;
    });
    // Opened with the keyboard in it, it closes when the user goes elsewhere.
    made.on("blur", () => { if (run?.keyboard && run.state === "bar") close(); });
    made.on("will-move", () => { if (run) run.moved = true; });
    win = made;
    return made;
  }

  /** Whether the page is there and listens. An error page loads as well, but never asks for its run. */
  function load(target) {
    return loading ??= loadPage(target).finally(() => { loading = null; });
  }

  async function loadPage(target) {
    const url = `${uiOrigin()}/menu-overlay/selection`;
    if (loadedUrl === url) return true;
    let timer;
    const late = new Promise((resolve) => { timer = later(() => resolve(false), LOAD_TIMEOUT_MS); });
    const asked = new Promise((resolve) => { pageReady = () => resolve(true); });
    const loaded = Promise.resolve(target.loadURL(url)).then(() => asked, () => false);
    const ok = await Promise.race([loaded, late]);
    cancel(timer);
    loadedUrl = ok ? url : "";
    return ok;
  }

  /** Esc closes an answer. The toolbar has no keyboard then, so the key is taken system-wide while it is open. */
  function takeEscape(take) {
    if (take === escapeTaken) return;
    try {
      if (take) escapeTaken = Boolean(globalShortcut.register("Escape", close));
      else {
        escapeTaken = false;
        globalShortcut.unregister("Escape");
      }
    } catch (_error) { /* the × does the same */ }
  }

  function close(leadsOn = false) {
    cancel(hideTimer);
    takeEscape(false);
    run = null;
    if (!live()) return;
    // The page ends a request under way when its run ends.
    win.webContents.send("selection-toolbar:run", null);
    win.hide();
    if (!leadsOn) onHidden();
  }

  function closeLater() {
    cancel(hideTimer);
    if (run?.state === "bar" && !run.keyboard) hideTimer = later(close, BAR_MS);
  }

  /** Below the point the selection ended at, or above it where the screen ends; never off the screen. */
  function place(size) {
    const zoom = Number(win.webContents.getZoomFactor?.()) || 1;
    const gutter = GUTTER * zoom;
    const width = Math.round(Math.min(size.width, LARGEST.width) * zoom + gutter * 2);
    const height = Math.round(Math.min(size.height, LARGEST.height) * zoom + gutter * 2);
    if (run.moved) {
      // Where the user dragged it to, whatever its size becomes.
      const { x: left, y: top } = win.getBounds();
      win.setBounds({ x: left, y: top, width, height });
      return;
    }
    const area = screen.getDisplayNearestPoint(run.at).workArea;
    const x = Math.max(area.x - gutter, Math.min(run.at.x - 16 - gutter, area.x + area.width - width + gutter));
    const below = run.at.y + BELOW - gutter;
    const above = run.at.y - BELOW - height + gutter;
    const fits = below + height - gutter <= area.y + area.height;
    const y = fits ? below : Math.max(area.y - gutter, above);
    win.setBounds({ x: Math.round(x), y: Math.round(y), width, height });
  }

  /** The system reports the mouse in its own pixels, macOS already in the units windows are placed in. */
  function toScreen(point) {
    if (!Array.isArray(point) || !point.every(Number.isFinite)) return screen.getCursorScreenPoint();
    const at = { x: point[0], y: point[1] };
    return platform !== "darwin" && screen.screenToDipPoint ? screen.screenToDipPoint(at) : at;
  }

  async function open(found, { keyboard = false } = {}) {
    cancel(hideTimer);
    takeEscape(false);
    const mine = {
      id: ++runs, state: "bar", busy: false, keyboard, shown: false,
      window: Number(found.window) || 0, app: String(found.app || ""), selection: String(found.selection || ""),
      at: keyboard ? screen.getCursorScreenPoint() : toScreen(found.end),
    };
    run = mine;
    const target = ensureWindow();
    if (!(await load(target)) || run !== mine) {
      if (run !== mine) return;
      run = null;
      if (keyboard) silentWorker();
      return;
    }
    // Shown when the page has drawn it and says how large it is.
    target.webContents.send("selection-toolbar:run", forPage());
  }

  function reveal() {
    run.shown = true;
    win.setFocusable?.(run.keyboard);
    win.setSkipTaskbar?.(true);
    if (platform === "darwin") {
      win.setVisibleOnAllWorkspaces?.(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
    }
    if (run.keyboard) {
      win.show();
      win.focus();
    } else win.showInactive();
    closeLater();
  }

  function overToolbar({ x, y } = screen.getCursorScreenPoint()) {
    if (!live() || !win.isVisible()) return false;
    const b = win.getBounds();
    return x >= b.x + GUTTER && x < b.x + b.width - GUTTER && y >= b.y + GUTTER && y < b.y + b.height - GUTTER;
  }

  const pause = (ms, signal) => new Promise((resolve) => {
    const timer = later(resolve, ms);
    signal.addEventListener("abort", () => { cancel(timer); resolve(); }, { once: true });
  });

  /** Ask the Worker again and again for the next selection, while the toolbar is on. */
  async function watch(mine) {
    const { signal } = mine.controller;
    while (watching === mine) {
      const event = await Promise.resolve(postJson("/api/selection/next", {
        press: run?.state === "bar" && !run.keyboard, exclude_pid: processId, excluded: settings.get().excluded,
      }, { signal })).catch(() => null);
      if (watching !== mine) return;
      if (!event || event.available === false) {
        // The Worker is not there, or this desktop lets no program read a selection.
        await pause(event ? UNAVAILABLE_MS : RETRY_MS, signal);
      } else if (event.event === "press") {
        if (run?.state === "bar" && !overToolbar()) close();
      } else if (event.event === "left") {
        // Another program came to the front.
        if (run?.state === "bar" && !run.keyboard) close();
      } else if (event.event === "selected" && !run?.busy && !overToolbar(toScreen(event.start)) && !overToolbar(toScreen(event.end))) {
        await open(event);
      }
    }
  }

  /** Start or end the watch as the setting says. */
  function follow() {
    const on = settings.get().enabled && appListens;
    if (on === Boolean(watching)) return;
    if (!on) {
      watching.controller.abort();
      watching = null;
      return;
    }
    watching = { controller: new AbortController() };
    void watch(watching);
    // The first selection finds the page loaded.
    if (!run) void load(ensureWindow());
  }

  function change(patch) {
    const before = settings.get();
    settings.set(patch);
    const now = settings.get();
    // A request under way still has the old list.
    if (watching && JSON.stringify(before.excluded) !== JSON.stringify(now.excluded)) {
      watching.controller.abort();
      watching = null;
    }
    follow();
    onChange(now);
    return now;
  }

  /** A change asked for outside the settings page, which has nowhere to show an error. */
  function set(patch) {
    try {
      change(patch);
    } catch (error) {
      say(`The setting of the selection toolbar could not be saved: ${error.message}`, `无法保存选中文字工具栏的设置：${error.message}`);
      onChange(settings.get());
    }
  }

  const silentWorker = () => say("OpenProgram's Worker does not answer. Open OpenProgram and try again.",
    "OpenProgram 的后台没有响应。请打开 OpenProgram 后再试。");

  /** Why the shortcut found no selection, as /api/selection/current names it. */
  function nothingSelected(reason) {
    if (reason === "wayland") {
      say("Under Wayland a program cannot read the text selected in another one. Copy it and use Quick Entry.",
        "在 Wayland 下，程序无法读取其他程序中选中的文字。请先复制，再使用快捷悬浮输入。");
    } else if (reason === "no-access") {
      say("Allow OpenProgram in System Settings → Privacy & Security → Accessibility, so that it can read the selected text.",
        "请在 系统设置 → 隐私与安全性 → 辅助功能 里允许 OpenProgram，它才能读取选中的文字。", "permissions");
    } else if (reason === "too-long") {
      say("The selected text is longer than 20,000 characters. Select less.", "选中的文字超过 20,000 个字符，请少选一些。");
    } else {
      say("No selected text was found in the program in front.", "未在前台程序中找到选中的文字。");
    }
  }

  /** The shortcut: the toolbar for what is selected now, with the keyboard in it. */
  async function press() {
    if (run?.keyboard) {
      close();
      return;
    }
    // Pressed again while the first reading is under way.
    if (reading) return;
    reading = true;
    try {
      const answer = await Promise.resolve(fetchJson(`/api/selection/current?exclude_pid=${processId}`, CURRENT_TIMEOUT_MS)).catch(() => null);
      if (answer?.target) await open(answer.target, { keyboard: true });
      else if (!answer) silentWorker();
      else nothingSelected(answer.reason);
    } finally {
      reading = false;
    }
  }

  function registerShortcut(accelerator) {
    if (registered) {
      try { globalShortcut.unregister(registered); } catch (_error) { /* gone with the system's own release */ }
    }
    registered = null;
    if (!accelerator) return false;
    try {
      if (globalShortcut.register(accelerator, () => { void press(); })) registered = accelerator;
    } catch (_error) { /* a key Electron cannot register */ }
    if (!registered && refusedKey !== accelerator) {
      refusedKey = accelerator;
      say(`Another program uses ${accelerator}. Choose another shortcut for the selection toolbar in Settings → Keyboard shortcuts.`,
        `${accelerator} 已被其他程序占用，请在 设置 → 快捷键 里为选中文字工具栏换一个。`, "keyboard");
    }
    if (registered && !willQuitHooked) {
      willQuitHooked = true;
      app.on("will-quit", () => registerShortcut(null));
    }
    return Boolean(registered);
  }

  // A page of the App has started (main/preload.js).
  ipcMain.on("quick-entry:listening", () => {
    appListens = true;
    follow();
  });

  // The settings page: without a change it answers the settings.
  ipcMain.handle("selection-toolbar:settings", (event, patch) => {
    if (!ownsPage(event)) return null;
    return patch && typeof patch === "object" ? change(patch) : settings.get();
  });

  ipcMain.handle("selection-toolbar:current", (event) => {
    if (!fromToolbar(event)) return null;
    pageReady?.();
    return null; // the run is sent once the page listens
  });

  ipcMain.on("selection-toolbar:resize", (event, id, size) => {
    if (!fromToolbar(event) || run?.id !== id) return;
    const width = Number(size?.width), height = Number(size?.height);
    if (!(width > 0) || !(height > 0)) return;
    place({ width, height });
    if (!run.shown) reveal();
  });

  // The pointer is over the row of buttons, or left it.
  ipcMain.on("selection-toolbar:hover", (event, over) => {
    if (!fromToolbar(event)) return;
    if (over) cancel(hideTimer); else closeLater();
  });

  ipcMain.on("selection-toolbar:act", (event, id, action) => {
    if (!fromToolbar(event) || run?.id !== id) return;
    const { window: from, app: program, selection } = run;
    if (action === "answer" || action === "answered") {
      // The page asks for a translation or an explanation, or has it.
      cancel(hideTimer);
      run.state = "answer";
      run.busy = action === "answer";
      takeEscape(!run.keyboard);
      return;
    }
    close(["rewrite", "ask", "settings"].includes(action));
    if (action === "rewrite") void rewrite({ window: from, app: program, selection });
    else if (action === "ask") void ask({ appName: program, selection, ...(from && platform === "win32" ? { windowId: from } : {}) });
    else if (action === "exclude" && program) set({ excluded: [...settings.get().excluded, program] });
    else if (action === "disable") set({ enabled: false });
    else if (action === "settings") void openSettings("general");
  });

  ipcMain.on("selection-toolbar:copy", (event, text) => {
    if (fromToolbar(event) && typeof text === "string") clipboard.writeText(text);
  });

  // Write the text over the selection. Answers null when it was written, else why it is on the clipboard instead.
  ipcMain.handle("selection-toolbar:replace", async (event, id, text) => {
    const mine = run;
    if (!fromToolbar(event) || !mine || mine.id !== id || typeof text !== "string" || !text.trim()) return null;
    // Hiding the toolbar gives the keyboard back to the program.
    if (mine.keyboard) win.hide();
    const result = await Promise.resolve(postJson("/api/dictation/insert",
      { text, window: mine.window, selection: mine.selection, paste: true })).catch(() => null);
    if (result?.inserted) {
      if (run === mine) close();
      return null;
    }
    clipboard.writeText(text);
    if (run === mine && live()) win.showInactive();
    return String(result?.reason || "copied");
  });

  return { close, press, registerShortcut, set, settings: settings.get };
}

module.exports = { DEFAULT_EXCLUDED, FILE_NAME, createSelectionToolbar, createSettings };
