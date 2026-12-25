/**
 * Single main-window lifecycle for the desktop shell.
 *
 * createWindow() still builds a BrowserWindow (main or torn-off). This
 * module only answers "should we create a main window, or reuse one?"
 * so launch, Dock activate, and second-instance cannot open two mains.
 *
 * Spec: docs/reference/design/ui/desktop/window-lifecycle.html
 */

function windowIsLive(win) {
  return !!win && typeof win.isDestroyed === "function" && !win.isDestroyed();
}

/**
 * @param {{
 *   windows: Map<string, { win?: object }>,
 *   createWindow: (options?: object) => Promise<object> | object,
 * }} deps
 * @returns {() => Promise<object>}
 */
function createMainWindowGate({ windows, createWindow }) {
  if (!windows || typeof windows.get !== "function") {
    throw new TypeError("windows Map is required");
  }
  if (typeof createWindow !== "function") {
    throw new TypeError("createWindow is required");
  }
  let task = null;
  return function ensureMainWindow() {
    const existing = windows.get("main");
    if (existing && windowIsLive(existing.win)) {
      return Promise.resolve(existing);
    }
    if (!task) {
      task = Promise.resolve(createWindow({ windowId: "main" })).finally(() => {
        task = null;
      });
    }
    return task;
  };
}

function focusExistingWindow(win) {
  if (!windowIsLive(win)) return;
  if (typeof win.isMinimized === "function" && win.isMinimized()) win.restore();
  if (typeof win.show === "function") win.show();
  if (typeof win.focus === "function") win.focus();
}

/**
 * Destroy the hidden windows that remain once no App window is open.
 *
 * Quick Entry and the screenshot overlays hide after use and keep their page
 * loaded. Electron counts them as open windows, so with one of them left
 * `window-all-closed` never fires and the process keeps running with nothing
 * on screen. A visible one (a pinned screenshot) keeps the App open.
 */
function closeHiddenWindows(BrowserWindow, appWindows) {
  if (appWindows().some(windowIsLive)) return;
  for (const win of BrowserWindow.getAllWindows()) {
    if (windowIsLive(win) && !win.isVisible()) win.destroy();
  }
}

/**
 * Wire the Electron app so every "open a window" path shares one gate.
 * `onReady` runs once, after the process is the primary instance and
 * before the first ensureMainWindow().
 * `afterFirstWindow` runs once the launch's main window exists (it reopens
 * the torn-off windows that were open at quit).
 * `appWindows` lists the main and torn-off windows; `getAllWindows()` also
 * holds the hidden helper windows, which are never the App's own window.
 * `fullWindows` lists them without the small ones: starting the App again, or
 * a click on its Dock icon, opens the main window beside a small one.
 *
 * @returns {{ primary: boolean }}
 */
function registerSingleMainWindow({
  app,
  BrowserWindow,
  ensureMainWindow,
  recoverErroredWindows,
  onReady,
  afterFirstWindow,
  onSecondInstance,
  appWindows = () => BrowserWindow.getAllWindows(),
  fullWindows = appWindows,
  singleInstance = true,
  platform = process.platform,
}) {
  if (!app || typeof app.on !== "function") {
    throw new TypeError("app is required");
  }
  // An update's trial is a separate instance; the lock is the running App's.
  const canLock = singleInstance && typeof app.requestSingleInstanceLock === "function";
  const primary = !canLock || app.requestSingleInstanceLock();
  if (!primary) {
    app.quit();
    return { primary: false };
  }

  app.on("second-instance", (_event, argv = []) => {
    const existing = fullWindows().filter(windowIsLive);
    if (existing.length === 0) {
      // A chat to open is recorded first, so the new window starts on it.
      if (typeof onSecondInstance === "function") onSecondInstance(argv);
      void ensureMainWindow();
      return;
    }
    if (typeof recoverErroredWindows === "function") recoverErroredWindows();
    const focused = BrowserWindow.getFocusedWindow();
    focusExistingWindow(existing.includes(focused) ? focused : existing[0]);
    if (typeof onSecondInstance === "function") onSecondInstance(argv);
  });

  if (platform !== "darwin") {
    app.on("browser-window-created", (_event, win) => {
      win.on("closed", () => closeHiddenWindows(BrowserWindow, appWindows));
    });
  }

  app.whenReady().then(async () => {
    if (
      platform === "darwin" &&
      typeof app.setAccessibilitySupportEnabled === "function"
    ) {
      app.setAccessibilitySupportEnabled(true);
    }
    if (typeof onReady === "function") await onReady();
    void Promise.resolve(ensureMainWindow()).then(() => {
      if (typeof afterFirstWindow === "function") return afterFirstWindow();
      return undefined;
    }).catch(() => {});
    app.on("activate", () => {
      if (!fullWindows().some(windowIsLive)) {
        void ensureMainWindow();
      } else if (typeof recoverErroredWindows === "function") {
        recoverErroredWindows();
      }
    });
  });

  return { primary: true };
}

module.exports = {
  windowIsLive,
  createMainWindowGate,
  focusExistingWindow,
  closeHiddenWindows,
  registerSingleMainWindow,
};
