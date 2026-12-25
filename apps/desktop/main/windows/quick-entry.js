// Floating Spotlight-style Quick Entry window (F1) opened from any app
// via a system-wide shortcut or File -> Quick Entry. Captures the active
// frontmost application context with the selected text (macOS: AppleScript;
// Windows: the Worker), hosts /menu-overlay/quick-entry,
// and delivers submitted prompts back to the chosen project or conversation.
// On Windows a picture of that window goes along when the user asks for it.

const { execFile: nodeExecFile } = require("node:child_process");
const { sourceWindowId } = require("./screenshot");
const { systemDarkArgument } = require("./system-appearance");

const WIDTH = 600;
const COLLAPSED_HEIGHT = 172;
const EXPANDED_HEIGHT = 376;
const CONTEXT_TIMEOUT_MS = 600;
// The Worker waits up to 700 ms for the selected text.
const WINDOWS_CONTEXT_TIMEOUT_MS = 1000;
const PICTURE_SIZE = { width: 1920, height: 1200 };
const BLUR_GRACE_MS = 250;

const FRONT_APP_APPLESCRIPT = [
  'tell application "System Events"',
  "  set frontProc to first application process whose frontmost is true",
  "  set appName to name of frontProc",
  '  set winTitle to ""',
  "  try",
  "    set winTitle to name of front window of frontProc",
  "  end try",
  '  return appName & tab & winTitle',
  "end tell",
].join("\n");

// Asked apart from the program's name: a program that is slow to report its
// selection, or reports none, does not cost the name.
const SELECTION_APPLESCRIPT = [
  'tell application "System Events"',
  "  set frontProc to first application process whose frontmost is true",
  '  return value of attribute "AXSelectedText" of (value of attribute "AXFocusedUIElement" of frontProc)',
  "end tell",
].join("\n");
const MAX_SELECTION = 20_000;

function isOwnAppName(name) {
  return /^(OpenProgram(\s+Dev)?|Electron)$/i.test((name || "").trim());
}

function createQuickEntry({
  app,
  BrowserWindow,
  ipcMain,
  globalShortcut,
  screen,
  path,
  uiOrigin,
  targetWindow,
  ensureMainWindow,
  ownsPage,
  fetchJson,
  desktopCapturer,
  execFile = nodeExecFile,
  platform = process.platform,
}) {
  let contextWarmed = false;
  let entryWin = null;
  let loadedUrl = "";
  let windowReady = false;
  let currentHeight = COLLAPSED_HEIGHT;
  let currentContext = null;
  let registeredAccelerator = null;
  let willQuitHooked = false;
  let justOpenedAt = 0;
  // Pages that listen for messages, by their WebContents, and the messages
  // waiting for a page that does not listen yet.
  const listening = new WeakSet();
  const waiting = new Map(); // WebContents -> [() => void]

  function isOverlaySender(event) {
    return Boolean(entryWin && !entryWin.isDestroyed?.() && event?.sender === entryWin.webContents);
  }

  async function captureWindowsContext() {
    if (typeof fetchJson !== "function") return null;
    let timer;
    const late = new Promise((resolve) => { timer = setTimeout(() => resolve(null), WINDOWS_CONTEXT_TIMEOUT_MS); });
    const asked = Promise.resolve(fetchJson(`/api/screenshot/front-window?exclude_pid=${process.pid}`)).catch(() => null);
    const front = (await Promise.race([asked, late]))?.window;
    clearTimeout(timer);
    const appName = String(front?.app || "").trim();
    if (!appName || isOwnAppName(appName)) return null;
    return {
      appName,
      windowTitle: String(front.title || "").trim() || undefined,
      windowId: Number(front.id) || undefined,
      selection: String(front.selection || "") || undefined,
    };
  }

  /** The window as a PNG, or null when it closed or cannot be captured. */
  async function windowPicture(context) {
    if (!context?.windowId || !desktopCapturer) return null;
    try {
      const sources = await desktopCapturer.getSources({ types: ["window"], thumbnailSize: PICTURE_SIZE });
      const source = sources.find((candidate) => sourceWindowId(candidate.id) === context.windowId);
      if (!source || source.thumbnail.isEmpty()) return null;
      const name = `${context.appName.replace(/[\\/:*?"<>|]+/g, " ").trim() || "Window"}.png`;
      return { png: source.thumbnail.toPNG(), name };
    } catch (_error) {
      return null;
    }
  }

  function captureFrontAppContext() {
    if (platform === "win32") return captureWindowsContext();
    if (platform !== "darwin" || typeof execFile !== "function") {
      return Promise.resolve(null);
    }
    return Promise.all([captureMacWindow(), captureMacSelection()])
      .then(([context, selection]) => (context && selection ? { ...context, selection } : context));
  }

  /** The text selected in the front program, or "" where it reports none. */
  function captureMacSelection() {
    return new Promise((resolve) => {
      try {
        execFile("osascript", ["-e", SELECTION_APPLESCRIPT], { timeout: CONTEXT_TIMEOUT_MS }, (err, stdout) => {
          const selected = err ? "" : String(stdout || "").trim();
          resolve(selected === "missing value" ? "" : selected.slice(0, MAX_SELECTION));
        });
      } catch (_err) {
        resolve("");
      }
    });
  }

  function captureMacWindow() {
    return new Promise((resolve) => {
      try {
        execFile("osascript", ["-e", FRONT_APP_APPLESCRIPT], { timeout: CONTEXT_TIMEOUT_MS }, (err, stdout) => {
          if (err || !stdout) {
            resolve(null);
            return;
          }
          const raw = String(stdout).trim();
          if (!raw) {
            resolve(null);
            return;
          }
          const tabIdx = raw.indexOf("\t");
          const appName = (tabIdx >= 0 ? raw.slice(0, tabIdx) : raw).trim();
          const windowTitle = (tabIdx >= 0 ? raw.slice(tabIdx + 1) : "").trim();
          if (!appName || isOwnAppName(appName)) {
            resolve(null);
            return;
          }
          resolve({ appName, windowTitle: windowTitle || undefined });
        });
      } catch (_err) {
        resolve(null);
      }
    });
  }

  function positionWindow(win, height = currentHeight) {
    if (!screen || !win || win.isDestroyed?.()) return;
    const point = typeof screen.getCursorScreenPoint === "function"
      ? screen.getCursorScreenPoint()
      : { x: 0, y: 0 };
    const display = typeof screen.getDisplayNearestPoint === "function"
      ? screen.getDisplayNearestPoint(point)
      : null;
    const area = display?.workArea || display?.bounds || { x: 0, y: 0, width: 1280, height: 800 };
    const x = Math.round(area.x + (area.width - WIDTH) / 2);
    const y = Math.round(area.y + Math.max(48, Math.round(area.height * 0.22)));
    if (typeof win.setBounds === "function") {
      win.setBounds({ x, y, width: WIDTH, height });
    } else if (typeof win.setPosition === "function") {
      win.setPosition(x, y);
    }
  }

  function ensureWindow() {
    if (entryWin && !entryWin.isDestroyed?.()) return entryWin;
    windowReady = false;
    entryWin = new BrowserWindow({
      width: WIDTH,
      height: COLLAPSED_HEIGHT,
      show: false,
      opacity: 0,
      frame: false,
      transparent: true,
      backgroundColor: "#00000000",
      alwaysOnTop: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      resizable: false,
      movable: true,
      hasShadow: true,
      roundedCorners: true,
      ...(platform === "darwin" ? { type: "panel" } : {}),
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        backgroundThrottling: false,
        preload: path.join(__dirname, "..", "preload.js"),
        additionalArguments: [
          "--openprogram-window-id=quick-entry",
          "--openprogram-surface=quick-entry",
          systemDarkArgument(),
        ],
      },
    });
    entryWin.setMenuBarVisibility?.(false);
    entryWin.on?.("blur", () => {
      if (Date.now() - justOpenedAt < BLUR_GRACE_MS) return;
      hide();
    });
    entryWin.on?.("closed", () => {
      entryWin = null;
      loadedUrl = "";
      windowReady = false;
      currentHeight = COLLAPSED_HEIGHT;
    });
    return entryWin;
  }

  function hide() {
    currentHeight = COLLAPSED_HEIGHT;
    if (entryWin && !entryWin.isDestroyed?.()) {
      // Clear opacity, always-on-top level, and all-workspaces collection
      // behavior before hiding so macOS WindowServer never flashes a stale
      // transparent panel during Cmd+Tab or Space transitions.
      entryWin.setOpacity?.(0);
      entryWin.setAlwaysOnTop?.(false);
      if (platform === "darwin") {
        entryWin.setVisibleOnAllWorkspaces?.(false);
      }
      entryWin.hide?.();
    }
  }

  // `reset: false` brings the window back with the text it still holds.
  function reveal(win, { reset = true } = {}) {
    if (!win || win.isDestroyed?.()) return;
    currentHeight = COLLAPSED_HEIGHT;
    win.setOpacity?.(0);
    if (platform === "darwin") {
      win.setVisibleOnAllWorkspaces?.(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
    }
    win.setAlwaysOnTop?.(true, "screen-saver");
    positionWindow(win, currentHeight);
    justOpenedAt = Date.now();
    win.show?.();
    win.focus?.();
    if (reset) win.webContents?.send?.("quick-entry:show", currentContext);
    win.setOpacity?.(1);
  }

  /** `context` is what the selection toolbar has already read of the program in front. */
  async function open(context = null) {
    currentContext = context || await captureFrontAppContext();
    const win = ensureWindow();
    const targetUrl = `${uiOrigin()}/menu-overlay/quick-entry`;
    const needsLoad = loadedUrl !== targetUrl;
    if (needsLoad) {
      loadedUrl = targetUrl;
      windowReady = false;
      const ready = new Promise((resolve) => {
        if (typeof win.once === "function") {
          win.once("ready-to-show", () => {
            windowReady = true;
            resolve();
          });
        } else {
          windowReady = true;
          resolve();
        }
      });
      win.loadURL?.(targetUrl)?.catch?.(() => {});
      await Promise.race([ready, new Promise((resolve) => setTimeout(resolve, 1500))]);
    }
    if (windowReady || typeof win.once !== "function") {
      reveal(win);
    } else {
      reveal(win);
    }
    return win;
  }

  async function toggle() {
    if (entryWin && !entryWin.isDestroyed?.() && entryWin.isVisible?.()) {
      hide();
      return false;
    }
    await open();
    return true;
  }

  function registerShortcut(accelerator) {
    if (registeredAccelerator && globalShortcut?.unregister) {
      try { globalShortcut.unregister(registeredAccelerator); } catch (_err) { /* ignore */ }
    }
    registeredAccelerator = null;
    if (!accelerator || !globalShortcut || typeof globalShortcut.register !== "function") {
      return false;
    }
    let ok = false;
    try {
      ok = Boolean(globalShortcut.register(accelerator, () => { void toggle(); }));
    } catch (_err) {
      ok = false;
    }
    if (ok) {
      registeredAccelerator = accelerator;
      if (!willQuitHooked && app?.on) {
        willQuitHooked = true;
        app.on("will-quit", () => {
          if (registeredAccelerator && globalShortcut?.unregister) {
            try { globalShortcut.unregister(registeredAccelerator); } catch (_err) { /* ignore */ }
          }
          registeredAccelerator = null;
        });
      }
    }
    return ok;
  }

  ipcMain?.handle?.("quick-entry:toggle", async (event) => {
    if (ownsPage && !ownsPage(event)) return false;
    return toggle();
  });

  ipcMain?.handle?.("quick-entry:context", (event) => {
    if (!isOverlaySender(event)) return null;
    return currentContext;
  });

  // An App page subscribed to `quick-entry:deliver` (main/preload.js).
  ipcMain?.on?.("quick-entry:listening", (event) => {
    if (ownsPage && !ownsPage(event)) return;
    // The Worker loads what reads the front window on the first request; the page shows it is running.
    if (platform === "win32" && !contextWarmed) {
      contextWarmed = true;
      void captureWindowsContext();
    }
    const page = event.sender;
    if (!listening.has(page)) {
      listening.add(page);
      // The next document in this window has to subscribe again.
      page.once?.("did-navigate", () => { listening.delete(page); });
    }
    const sends = waiting.get(page) || [];
    waiting.delete(page);
    for (const send of sends) send();
  });

  /** Send a message to a window's page once it listens; false when the window closes first. */
  function deliver(win, channel, payload) {
    if (!win || win.isDestroyed?.()) return Promise.resolve(false);
    const page = win.webContents;
    const send = () => {
      if (win.isMinimized?.()) win.restore();
      win.show?.();
      win.focus?.();
      page.send(channel, payload);
    };
    if (listening.has(page)) {
      send();
      return Promise.resolve(true);
    }
    return new Promise((resolve) => {
      waiting.set(page, [...(waiting.get(page) || []), () => { send(); resolve(true); }]);
      win.once("closed", () => { waiting.delete(page); resolve(false); });
    });
  }

  ipcMain?.on?.("quick-entry:close", (event) => {
    if (!isOverlaySender(event)) return;
    hide();
  });

  ipcMain?.on?.("quick-entry:resize", (event, requestedHeight) => {
    if (!isOverlaySender(event) || !entryWin || entryWin.isDestroyed?.()) return;
    const raw = Number(requestedHeight);
    if (!Number.isFinite(raw)) return;
    const nextHeight = Math.max(COLLAPSED_HEIGHT, Math.min(EXPANDED_HEIGHT, Math.round(raw)));
    if (nextHeight === currentHeight) return;
    currentHeight = nextHeight;
    const existing = typeof entryWin.getBounds === "function" ? entryWin.getBounds() : null;
    if (existing && typeof entryWin.setBounds === "function") {
      entryWin.setBounds({ x: existing.x, y: existing.y, width: WIDTH, height: nextHeight });
    } else {
      positionWindow(entryWin, nextHeight);
    }
  });

  ipcMain?.handle?.("quick-entry:submit", async (event, payload) => {
    if (!isOverlaySender(event)) return false;
    const text = typeof payload?.text === "string" ? payload.text.trim() : "";
    if (!text) {
      hide();
      return false;
    }
    const appContext = payload?.includeContext === false
      ? null
      : (payload?.appContext || currentContext || null);
    const mode = payload?.mode === "session" ? "session" : "new-chat";
    const projectId = mode === "new-chat" && typeof payload?.projectId === "string" && payload.projectId
      ? payload.projectId
      : null;
    const sessionId = mode === "session" && typeof payload?.sessionId === "string" && payload.sessionId
      ? payload.sessionId
      : null;
    const wantsPicture = Boolean(appContext && payload?.includePicture);
    // The box can open again, over another window, while the picture is taken.
    const pictured = currentContext;
    hide();
    const picture = wantsPicture ? await windowPicture(pictured) : null;
    let target = typeof targetWindow === "function" ? targetWindow() : null;
    if ((!target || target.isDestroyed?.()) && typeof ensureMainWindow === "function") {
      // The gate resolves to the window's context, `{ win, ... }`.
      target = (await Promise.resolve(ensureMainWindow()).catch(() => null))?.win;
    }
    const delivered = await deliver(target, "quick-entry:deliver", {
      text,
      mode,
      projectId,
      sessionId,
      appContext,
      autoSend: payload?.autoSend !== false,
      ...(wantsPicture ? { picture } : {}),
    });
    // A prompt no window took stays in the box.
    if (!delivered) reveal(entryWin, { reset: false });
    return delivered;
  });

  return {
    open,
    hide,
    toggle,
    registerShortcut,
    captureFrontAppContext,
    deliver,
  };
}

module.exports = { createQuickEntry };
