// OpenProgram desktop shell. Plain JS, no bundler.
const {
  app,
  BrowserWindow,
  clipboard,
  WebContentsView,
  Menu,
  dialog,
  ipcMain: nativeIpcMain,
  powerSaveBlocker,
  Notification,
  session,
  shell,
  systemPreferences,
  nativeTheme,
} = require("electron");
// Process start to first frame, by step (main/startup-timing.js).
const startupTiming = require("./main/startup-timing").createStartupTiming({
  userDataPath: () => app.getPath("userData"),
});
startupTiming.mark("main-loading");
const { execFile, spawn } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const https = require("https");
const path = require("path");
const { Buffer } = require("buffer");
const {
  resolveAuthenticatedStartUrl,
  resolveDirectAuthenticatedStartUrl,
  ownerAuthTokenFromStartUrl,
} = require("./main/worker/worker-start-url");
const webPort = require("./main/worker/web-port");
const { SILENT_NOTICE_MS, hasServedWorkerPid, liveWorkerPid, probeLocalHealth, restoreRunning, startupProbePlan, workerMayStillAnswer } = require("./main/worker/startup-probe");
const { createSelfUpdateReopen, registerReopenIpc } = require("./main/self-update/self-update-reopen");
const { registerUiVerificationIpc } = require("./main/self-update/self-update-ui");
const { createUiVerificationGuard } = require("./main/self-update/self-update-ui-guard");
const uiVerificationGuard = createUiVerificationGuard(nativeIpcMain);
const { ipcMain } = uiVerificationGuard;
// The keys in force (Settings → Keyboard shortcuts), sent by the App windows.
const { createKeybindings, registerSystemShortcuts } = require("./main/keybindings");
const keybindings = createKeybindings();
const { resolvePackagedWorker } = require("./main/self-update/packaged-runtime");
const { loadInstance, resolveInstanceWorker } = require("./main/instance");
const { useBrowserUserAgent, forgetClearanceOnChange } = require("./main/web-views/webtab-user-agent");
const { readClientHints, registerClientHints } = require("./main/web-views/webtab-client-hints");
const webTabPermissions = require("./main/web-views/webtab-permissions");
const {
  DesktopUpdateService,
  compareVersions,
  desktopUpdateFetch,
  parseUpgradeOutcome,
} = require("./main/self-update/update-service");
const { startUpdateDownloadBridge } = require("./main/self-update/download-bridge");
const {
  clearRunningBuildCache,
  pointedVersion,
  readRunningBuild,
  versionRelease,
} = require("./main/self-update/running-build");
const { shellSwap } = require("./main/self-update/app-replace");
const { packageInstaller } = require("./main/self-update/package-install");
const { DesktopAttentionService } = require("./main/windows/attention-service");
const {
  killWindowsProcessTree,
  resolveTerminalCommand,
  waitForTerminalPid,
} = require("./main/terminal/terminal-command");
const {
  loadTransferDecisions,
  saveTransferDecisionsAtomic,
  putTransferDecision,
  ackTransferDecision,
} = require("./main/web-views/tab-transfer-store");
const {
  recordVisit,
  listHistory,
  importHistoryEntries,
  deleteHistoryEntry,
  clearHistory,
  flushHistorySync,
} = require("./main/web-views/browsing-history-store");
// Loaded when first used, not before the first window (the Electron
// performance checklist): importing from another browser, Windows signatures.
const browserProfileImport = () => require("./main/web-views/browser-profile-import");
const windowsSignature = () => require("./main/self-update/windows-signature");
const {
  contextMenuRequestedX,
  clampContextMenuPanel,
  cascadeMenuGeometry,
} = require("./main/windows/menu-geometry");
const {
  createRecoveryState,
  createRecoveryCoordinator,
  recordWorkerCommandExit,
  recordWorkerRestart,
  startRecoveryCycle,
  beginRecoveryProbe,
  finishRecoveryProbe,
  workerVersionAction,
} = require("./main/worker/worker-recovery-state");
const { installLockPath, installInProgress } = require("./main/self-update/install-lock");
const { validateTransferPayload } = require("./main/web-views/tab-transfer-validation");
const {
  STATE_FILE_NAME,
  loadPersistedState,
  attachWindowStatePersistence,
  browserWindowOptionsForPlan,
  applyRestoredChrome,
} = require("./main/windows/window-state");
const {
  closeHiddenWindows,
  createMainWindowGate,
  focusExistingWindow,
  registerSingleMainWindow,
} = require("./main/windows/window-lifecycle");
const trialSandbox = require("./main/self-update/trial-sandbox");
const sessionWindows = require("./main/windows/session-windows");
const { FILE_NAME: CLOSED_WINDOWS_NAME, createClosedWindows } = require("./main/windows/closed-windows");
const { isSmallWindow, newSmallWindowId, placeSmallWindow, smallWindowOptions } = require("./main/windows/small-window");
const { text } = require("./main/app-language");
const themeChrome = require("./main/windows/theme-chrome");
const systemAppearance = require("./main/windows/system-appearance");
const {
  browserWindowChromeOptions,
  applyNativeTitleBarChrome,
  registerNativeTitleBarIpc,
} = require("./main/windows/window-chrome");
const {
  zoomWindow,
  registerWindowZoomIpc,
} = require("./main/windows/window-zoom");

const INSTANCE = loadInstance(process.resourcesPath, app.isPackaged);
// How the shell loader started this process (apps/desktop/shell/loader.js).
// Null in embedded mode, where this file starts itself.
let shellContext = null;
if (INSTANCE.development) {
  // Its own name and userData: window state, the single-instance lock and
  // Chromium storage stay apart from the stable App's.
  app.setName(INSTANCE.name);
  app.setPath("userData", path.join(app.getPath("appData"), INSTANCE.name));
}
// 单实例：worker 单端口。端口由 worker 在本账户第一次启动时选定并记在
// <state>/web-port（通常 18100），App 只读这些文件，见
// main/worker/web-port.js 和 docs/reference/design/cli/single-port.html。
const WEB_PORT_FILES = {
  instance: INSTANCE,
  stateDir: webPort.stateDirectory(),
};
const WEB_PORT_CHOICE = webPort.resolveWebPort(WEB_PORT_FILES);
const WEB_PORT = String(WEB_PORT_CHOICE.port);
const START_URL =
  process.env.OPENPROGRAM_DESKTOP_URL || `http://127.0.0.1:${WEB_PORT}/chat`;
const UI_ORIGIN = new URL(START_URL).origin;
const selfUpdateReopen = createSelfUpdateReopen({ argv: process.argv, origin: UI_ORIGIN });
const {
  OPEN_SESSION_FLAG,
  OPEN_SESSION_ID,
  protocolSchemeForInstance,
  parseSessionFromUrl,
  parseOpenSessionArg,
  createChatLinks,
  registerProtocolClient,
} = require("./main/windows/deep-link");

let pendingOpenSessionId = parseOpenSessionArg(process.argv);
if (typeof app.on === "function") {
  app.on("open-url", (event, url) => {
    event?.preventDefault?.();
    const sid = parseSessionFromUrl(url);
    if (sid) openSessionInMainWindow(sid);
    else chatLinks.open(url);
  });
}

// Links that prepare a new conversation (openprogram://new?message=…); each waits until a page takes it.
const chatLinks = createChatLinks({
  argv: process.argv,
  deliver: async (link) => {
    const win = pageWindow() || (await ensureMainWindow())?.win;
    await quickEntry?.deliver(win, "chat-link:deliver", link);
  },
});

// Folders and files opened from the Explorer menu or Finder; each waits until a page takes it.
const openPaths = require("./main/windows/open-path").createOpenPaths({
  argv: process.argv,
  deliver: async (target) => {
    const win = pageWindow() || (await ensureMainWindow())?.win;
    await quickEntry?.deliver(win, "open-path:deliver", target);
  },
});

/** The App window that shows what comes from outside: the full one used last. Null when there is none. */
function pageWindow() {
  const open = fullWindows();
  const focused = focusedContext()?.win;
  return open.includes(focused) ? focused : open[0] || null;
}

/** Show a settings page, as "voice", in an App window. */
async function openSettingsPage(page) {
  const win = pageWindow() || (await ensureMainWindow())?.win;
  await quickEntry?.deliver(win, "settings:open", page);
}
if (process.platform === "darwin" && typeof app.on === "function") {
  app.on("open-file", (event, target) => {
    event?.preventDefault?.();
    openPaths.open(target);
  });
}

function applyPendingOpenSession(ctx, startUrl) {
  // A small window can be made for a conversation no window shows (window:open-small).
  const sessionId = ctx.id === "main" ? pendingOpenSessionId : ctx.openSession;
  if (!sessionId || isErrorPageUrl(startUrl)) return startUrl;
  try {
    const parsed = new URL(startUrl);
    if (parsed.origin === UI_ORIGIN && (parsed.pathname === "/" || parsed.pathname === "/chat")) {
      parsed.pathname = "/chat";
      parsed.searchParams.set("open_session", sessionId);
      if (ctx.id === "main") pendingOpenSessionId = null;
      else ctx.openSession = null;
      return parsed.toString();
    }
  } catch {
    /* keep original startUrl */
  }
  return startUrl;
}

// The main window and the torn-off ones, without the helper windows
// (Quick Entry, screenshot overlays) that `BrowserWindow.getAllWindows()` holds too.
function appWindows() {
  return [...windows.values()].map((ctx) => ctx.win).filter((win) => !win.isDestroyed());
}

/** The App windows without the small ones, each of which holds one conversation. */
function fullWindows() {
  return [...windows.values()].filter((ctx) => !isSmallWindow(ctx.id) && !ctx.win.isDestroyed()).map((ctx) => ctx.win);
}

function openSessionInMainWindow(sessionId) {
  if (!sessionId || !OPEN_SESSION_ID.test(sessionId)) return;
  const win = windows.get("main")?.win || fullWindows()[0];
  // A window still without an address takes the session with its start URL.
  const url = win && !win.isDestroyed() ? win.webContents.getURL() : "";
  if (url && !isErrorPageUrl(url)) {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
    win.webContents.send("attention:open-session", sessionId);
    pendingOpenSessionId = null;
    return;
  }
  pendingOpenSessionId = sessionId;
  if (!win && app.isReady()) void ensureMainWindow();
}
const HEALTH_URL = new URL("/healthz", START_URL).toString();
const WORKER_COMMAND = "openprogram worker start";
// A worker boot takes a couple of seconds; a probe of a port nobody listens
// on fails at once, so probing four times a second shows the UI as soon as
// the worker answers.
const RECOVERY_INTERVAL_MS = 250;
const TRANSFER_TIMEOUT_MS = 15_000;
const DESTINATION_UNDO_TIMEOUT_MS = 2_000;
const COMMIT_RECONCILE_INITIAL_MS = 100;
const COMMIT_RECONCILE_MAX_MS = 5_000;
// Bounded retries for a clean (unambiguous) committed-decision write failure
// before abandoning the commit and taking the pre-commit rollback path.
const COMMIT_DECISION_RETRY_LIMIT = 4;
// As VS Code does: a check ~30 s after start, then every hour, a failed one
// included; channel.json is a tiny static file.
const UPDATE_INITIAL_DELAY_MS = 30_000;
const UPDATE_CHECK_INTERVAL_MS = 3600_000;

let desktopUpdates = null;
let desktopAttention = null;
let taskbar = null;

let menuReadyVersion = null;
let menuRequiresRestart = true;
let menuScheduledInstall = false;

function broadcastUpdateState(state) {
  // The menu offers the update action while a prepared version waits for its owner.
  const nextVersion = state.quiet ? null : state.readyVersion || null;
  const nextRequiresRestart = state.requiresRestart !== false;
  const nextScheduledInstall = Boolean(state.scheduledInstall);
  if (
    nextVersion !== menuReadyVersion
    || nextRequiresRestart !== menuRequiresRestart
    || nextScheduledInstall !== menuScheduledInstall
  ) {
    menuReadyVersion = nextVersion;
    menuRequiresRestart = nextRequiresRestart;
    menuScheduledInstall = nextScheduledInstall;
    if (app.isReady()) buildMenu();
  }
  for (const win of BrowserWindow.getAllWindows()) {
    try {
      if (!win.isDestroyed() && !win.webContents.isDestroyed()) {
        win.webContents.send("updates:state", state);
      }
    } catch (_error) {
      // Window teardown must not abort an update check or download.
    }
  }
}

function startAutomaticUpdateChecks() {
  if (!app.isPackaged) return;
  const run = () => {
    if (desktopUpdates?.getState().automaticChecks) void desktopUpdates.check();
  };
  setTimeout(() => {
    run();
    setInterval(run, UPDATE_CHECK_INTERVAL_MS);
  }, UPDATE_INITIAL_DELAY_MS);
}

/** The release this App runs: the pointed sealed version's own, otherwise the App's. */
function runningReleaseVersion() {
  if (!shellContext?.versionId) return app.getVersion();
  const activeId = pointedVersion(shellContext.runtimeRoot) || shellContext.versionId;
  return versionRelease(shellContext.runtimeRoot, activeId)
    || shellContext.runningRelease?.()
    || app.getVersion();
}

function updateFileFilters() {
  if (process.platform === "win32") return [{ name: text("Windows Installer", "Windows 安装程序"), extensions: ["exe"] }];
  if (process.platform === "darwin") return [{ name: text("macOS Disk Image", "macOS 磁盘映像"), extensions: ["dmg"] }];
  return process.env.APPIMAGE
    ? [{ name: "AppImage", extensions: ["AppImage"] }]
    : [{ name: text("Debian Package", "Debian 软件包"), extensions: ["deb"] }];
}

/**
 * A sealed version updates through its own Python, which holds the fetcher:
 * ``--prepare`` downloads, builds and tries the update and stops before the
 * switch; without it a prepared update is switched to.
 */
function runVersionStoreUpdate(
  extraArgs = [],
  updateChannel = "stable",
  { versionId: _versionId = null, applyHeld = false, onProgress = null, signal = null } = {},
) {
  const args = applyHeld && extraArgs.length === 0 ? ["--apply-held"] : extraArgs;
  const launch = shellContext.resolveWorker();
  return spawnUpgrade(launch, args, updateChannel, onProgress, signal);
}

const PROGRESS_LINE_PREFIX = "OPENPROGRAM_PROGRESS ";
// An updater silent for this long has stopped; its longest silent step is a trial's migration.
const UPDATER_SILENCE_MS = 45 * 60_000;

async function spawnUpgrade(launch, extraArgs, updateChannel, onProgress = null, signal = null) {
  if (signal?.aborted) throw new Error("aborted");
  const bridge = await startUpdateDownloadBridge({ fetchImpl: desktopUpdateFetch }).catch(() => null);
  const env = { ...process.env, ...webPort.workerPortEnv(WEB_PORT_CHOICE), ...launch.env };
  env.OPENPROGRAM_DESKTOP_MANAGED_UPDATES = "1";
  if (bridge) {
    env.OPENPROGRAM_UPDATE_BRIDGE_URL = bridge.url;
    env.OPENPROGRAM_UPDATE_BRIDGE_TOKEN = bridge.token;
  }
  // The worker lists this App among the version store's users, so the last
  // uninstaller knows whether the store is still needed; the updater also
  // stages a newer App shell beside this App, which it names with its version.
  if (app.isPackaged) {
    env.OPENPROGRAM_APP_PATH = path.dirname(process.execPath);
    env.OPENPROGRAM_SHELL_VERSION = app.getVersion();
  }
  delete env.PYTHONHOME;
  if (!launch.env.PYTHONPATH) delete env.PYTHONPATH;
  // Preview takes every publish (latest.json); Stable only releases.
  if (updateChannel === "preview") env.OPENPROGRAM_UPDATE_POINTER = "latest";
  else delete env.OPENPROGRAM_UPDATE_POINTER;
  let closed = false;
  const closeBridge = () => {
    if (closed) return;
    closed = true;
    void bridge?.close();
  };
  return new Promise((resolve, reject) => {
    let settled = false;
    let output = "";
    // Only the tail of stderr is kept: its last line says why an update stopped.
    let errorOutput = "";
    let stderrBuffer = "";
    const handleStderrLine = (rawLine) => {
      const line = rawLine.replace(/\r$/, "");
      if (line.startsWith(PROGRESS_LINE_PREFIX)) {
        if (onProgress) {
          try {
            onProgress(JSON.parse(line.slice(PROGRESS_LINE_PREFIX.length)));
          } catch (_error) { /* ignore malformed progress lines */ }
        }
        return;
      }
      if (line) errorOutput = `${errorOutput}${line}\n`.slice(-8192);
    };
    const child = spawn(launch.authCommand, [...launch.authArgs, "upgrade", ...extraArgs, "--json"], {
      stdio: ["ignore", "pipe", "pipe"],
      env,
      windowsHide: process.platform === "win32",
    });
    const onAbort = () => {
      if (settled) return;
      settled = true;
      closeBridge();
      try { child.kill(); } catch { /* already exited */ }
      reject(new Error("aborted"));
    };
    let silence = null;
    const heard = () => {
      clearTimeout(silence);
      silence = setTimeout(() => {
        if (settled) return;
        settled = true;
        cleanupSignal();
        closeBridge();
        try { child.kill(); } catch { /* already exited */ }
        reject(new Error(text("The update stopped answering.", "更新程序停止了响应。")));
      }, UPDATER_SILENCE_MS);
      silence.unref?.();
    };
    const cleanupSignal = () => {
      clearTimeout(silence);
      signal?.removeEventListener?.("abort", onAbort);
    };
    heard();
    if (signal?.aborted) {
      onAbort();
      return;
    }
    signal?.addEventListener?.("abort", onAbort, { once: true });
    child.stdout.on("data", (data) => { output += data; heard(); });
    child.stderr.on("data", (data) => {
      heard();
      stderrBuffer += data;
      const lines = stderrBuffer.split("\n");
      stderrBuffer = lines.pop() ?? "";
      for (const line of lines) handleStderrLine(line);
    });
    child.on("error", (error) => {
      if (settled) return;
      settled = true;
      cleanupSignal();
      closeBridge();
      reject(error);
    });
    child.on("close", (code) => {
      if (settled) return;
      settled = true;
      cleanupSignal();
      closeBridge();
      if (stderrBuffer) handleStderrLine(stderrBuffer);
      const outcome = parseUpgradeOutcome(output, code, errorOutput);
      // Whether the updater got as far as reporting: a JSON line of its own.
      Object.defineProperty(outcome, "answered", { value: /^\s*\{/.test(String(output).trim().split(/\r?\n/).at(-1) || "") });
      resolve(outcome);
    });
  });
}

/** Flush pending history/windows and release embedded windows before exiting for an update relaunch. */
async function prepareForRelaunch() {
  appQuitting = true;
  flushHistorySync();
  recordSessionWindows();
  try {
    await embeddedWindows?.releaseAll?.();
  } catch (_error) {
    /* best effort release before app.exit(0) */
  }
}

/** Hydrate an already-prepared held update or staged full App on startup. */
function readPreparedVersionUpdate(release) {
  if (!release) return null;
  if (shellContext?.fullUpdate?.ready) {
    try {
      const ready = shellContext.fullUpdate.ready();
      if (ready && typeof ready.version === "string" && ready.version === release.latestVersion) {
        return { version: ready.version, kind: "app" };
      }
    } catch (_error) { /* ignore unreadable full-update state */ }
  }
  const stateDir = webPort.stateDirectory();
  if (!stateDir) return null;
  let active;
  try {
    active = JSON.parse(fs.readFileSync(path.join(stateDir, "self-updates", "active.json"), "utf8"));
  } catch (_error) {
    return null;
  }
  const updateId = typeof active?.update_id === "string" ? active.update_id : "";
  if (!/^[A-Za-z0-9_-]{1,128}$/.test(updateId)) return null;
  let state;
  try {
    state = JSON.parse(fs.readFileSync(path.join(stateDir, "self-updates", updateId, "state.json"), "utf8"));
  } catch (_error) {
    return null;
  }
  const detail = state?.detail;
  if (state?.phase !== "ready" || detail?.held !== true) return null;
  const versionMatch = !release.version || !detail.latest_version || detail.latest_version === release.version;
  const announceMatch = typeof detail.announce !== "boolean"
    || detail.announce === !String(release.latestVersion || "").includes(" Preview ");
  if (!versionMatch || !announceMatch) return null;
  let candidateVersion = typeof detail.candidate_version === "string" ? detail.candidate_version : "";
  if (!candidateVersion) {
    try {
      const req = JSON.parse(fs.readFileSync(path.join(stateDir, "self-updates", updateId, "request.json"), "utf8"));
      if (typeof req?.candidate_version === "string") candidateVersion = req.candidate_version;
    } catch (_error) { /* ignore */ }
  }
  return {
    version: release.latestVersion || String(detail.latest_version || detail.target || ""),
    kind: "version",
    versionId: candidateVersion || null,
    impact: detail.impact || null,
  };
}

/** How a packaged App (macOS, Windows, an AppImage) swaps in the App shell the updater staged, or null. */
function desktopShellSwap(appImage) {
  if (!app.isPackaged || !shellContext?.runtimeRoot) return null;
  return shellSwap({
    runtimeRoot: shellContext.runtimeRoot,
    execPath: process.execPath,
    appImage,
    appVersion: app.getVersion(),
    isNewer: (version) => compareVersions(version, app.getVersion()) > 0,
    // Restart to update pictured the window already (pictureWindow).
    quit: () => {
      void Promise.resolve(shellContext?.stopWorker?.())
        .catch(() => {})
        .then(() => prepareForRelaunch())
        .finally(() => {
          setTimeout(() => {
            app.releaseSingleInstanceLock?.();
            app.exit(0);
          }, 300);
        });
    },
  });
}

function initializeDesktopUpdates() {
  const appImage = process.platform === "linux" ? process.env.APPIMAGE : "";
  const versionStore = Boolean(shellContext?.versionId);
  let windowsLine = null;
  const readLine = () => {
    windowsLine ||= windowsSignature().readWindowsUpdateLine();
    return windowsLine;
  };
  desktopUpdates = new DesktopUpdateService({
    currentVersion: runningReleaseVersion(),
    arch: process.arch,
    platform: process.platform,
    statePath: path.join(app.getPath("userData"), "update-state.json"),
    fetchImpl: desktopUpdateFetch,
    linuxFormat: appImage ? "appimage" : "deb",
    windowsLine: readLine,
    versionStore,
    readCurrentVersion: versionStore ? runningReleaseVersion : null,
    applyVersionUpdate: versionStore ? (channel, options) => runVersionStoreUpdate([], channel, options) : null,
    prepareVersionUpdate: versionStore ? (channel, options) => runVersionStoreUpdate(["--prepare"], channel, options) : null,
    readPreparedUpdate: versionStore ? readPreparedVersionUpdate : null,
    // After the switch the new version's own App code runs from the next start.
    pictureWindow: captureUpdateSnapshot,
    relaunchApp: () => {
      void prepareForRelaunch().finally(() => {
        setTimeout(() => {
          app.releaseSingleInstanceLock?.();
          app.relaunch(shellContext?.relaunchOptions?.());
          app.exit(0);
        }, 300);
      });
    },
    readRunningBuild: versionStore
      ? () => readRunningBuild(shellContext.runtimeRoot, shellContext.versionId, shellContext.shellCompat || null)
      : null,
    onHotSwitch: versionStore ? handleHotSwitch : null,
    installPackage: packageInstaller({ appImage }),
    isBusy: () => Boolean(desktopAttention?.isBusy()),
    checkWorkerIdle,
    secondsSinceInput: () => require("electron").powerMonitor.getSystemIdleTime(),
    shellSwap: versionStore ? desktopShellSwap(appImage) : null,
    // The App shell's own full update, which needs nothing from this version (shell/full-update.js).
    fullUpdate: shellContext?.fullUpdate || null,
    chooseSavePath: async (name) => {
      const result = await dialog.showSaveDialog({
        title: text("Download OpenProgram Update", "下载 OpenProgram 更新"),
        defaultPath: path.join(app.getPath("downloads"), name),
        filters: updateFileFilters(),
      });
      return result.canceled ? null : result.filePath;
    },
    verifyArtifact: async (filePath) => windowsSignature().verifyWindowsAuthenticodeAsync(filePath, {
      line: process.platform === "win32" ? await readLine() : null,
    }),
    openPath: async (filePath) => {
      if (filePath.endsWith(".AppImage")) fs.chmodSync(filePath, 0o755);
      return shell.openPath(filePath);
    },
    emit: broadcastUpdateState,
  });
  startAutomaticUpdateChecks();
  // After a swap to a new App shell, the prepared version is switched to now.
  void desktopUpdates.resumeAfterShellSwap();
}

function registerOwnerAuthIpc() {
  ipcMain.handle("owner-auth:refresh", async (event) => {
    const hasOwnerCheck = typeof contextForSender === "function" || typeof liveControlBar !== "undefined";
    if (event?.sender && hasOwnerCheck) {
      const known = (typeof contextForSender === "function" && contextForSender(event))
        || (typeof liveControlBar !== "undefined" && liveControlBar?.ownsSender?.(event));
      if (!known) return null;
    }
    if (
      event?.sender
      && (event.senderFrame !== undefined || event.sender.mainFrame !== undefined)
      && (!event.senderFrame || !event.sender.mainFrame || event.senderFrame !== event.sender.mainFrame)
    ) {
      return null;
    }
    const senderUrl = event?.senderFrame?.url || event?.sender?.getURL?.() || "";
    try {
      if (new URL(senderUrl).origin !== UI_ORIGIN) return null;
    } catch (_error) {
      return null;
    }
    if (!workerRestartSettled() || !(await workerVersionSettled())) {
      invalidateWorkerStartUrlCache();
      return null;
    }
    const startUrl = await resolveWorkerStartUrl({ fresh: true });
    return startUrl ? ownerAuthTokenFromStartUrl(startUrl) : null;
  });
}

function fetchDiagnosticsWithAuth(token) {
  return new Promise((resolve) => {
    const request = http.get(
      new URL("/api/diagnostics", START_URL).toString(),
      {
        headers: {
          Authorization: `Bearer ${token}`,
          Origin: UI_ORIGIN,
        },
        timeout: 3_000,
      },
      (response) => {
        if (typeof response?.on !== "function") {
          response?.resume?.();
          resolve({ status: response?.statusCode || 0, data: null });
          return;
        }
        let body = "";
        if (typeof response.setEncoding === "function") response.setEncoding("utf8");
        response.on("data", (chunk) => { body += chunk; });
        response.on("end", () => {
          try {
            resolve({
              status: response.statusCode || 0,
              data: response.statusCode === 200 ? JSON.parse(body) : null,
            });
          } catch {
            resolve({ status: response.statusCode || 0, data: null });
          }
        });
      },
    );
    request.on("timeout", () => request.destroy(new Error("timeout")));
    request.on("error", () => resolve({ status: 0, data: null }));
  });
}

async function checkWorkerIdle() {
  let startUrl = await resolveWorkerStartUrl();
  let token = startUrl ? ownerAuthTokenFromStartUrl(startUrl) : null;
  if (!token) return false;
  let result = await fetchDiagnosticsWithAuth(token);
  if (result.status === 401) {
    startUrl = await resolveWorkerStartUrl({ fresh: true });
    token = startUrl ? ownerAuthTokenFromStartUrl(startUrl) : null;
    if (!token) return false;
    result = await fetchDiagnosticsWithAuth(token);
  }
  if (result.status !== 200 || !result.data || typeof result.data !== "object") return false;
  const activeWork = result.data.active_work;
  if (activeWork && typeof activeWork.running === "boolean") {
    return !activeWork.running;
  }
  return true;
}

/**
 * The worker runs or serves another version now, and the App goes on. Open
 * pages learn from the worker that there is a new build and change over when
 * nobody would lose anything by it (apps/web/lib/net/ws/frontend-reload.ts).
 */
function handleHotSwitch() {
  invalidateWorkerStartUrlCache();
  clearRunningBuildCache();
}

function ensureDesktopUpdates() {
  if (!INSTANCE.development && !desktopUpdates) initializeDesktopUpdates();
  return desktopUpdates;
}

function registerUpdateIpc() {
  ipcMain.handle("updates:get-state", (event) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.getState() || null;
  });
  ipcMain.handle("updates:check", async (event) => {
    if (!contextForSender(event)) return null;
    return await ensureDesktopUpdates()?.check() || null;
  });
  ipcMain.handle("updates:set-channel", (event, channel) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.setUpdateChannel(channel) || null;
  });
  ipcMain.handle("updates:set-automatic-checks", (event, enabled) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.setAutomaticChecks(enabled) || null;
  });
  ipcMain.handle("updates:download", (event) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.download() || null;
  });
  ipcMain.handle("updates:install", (event) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.install() || null;
  });
  ipcMain.handle("updates:install-when-idle", (event) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.installWhenIdle() || null;
  });
  ipcMain.handle("updates:cancel-scheduled-install", (event) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.cancelScheduledInstall() || null;
  });
  ipcMain.handle("updates:set-auto-install", (event, mode) => {
    if (!contextForSender(event)) return null;
    return ensureDesktopUpdates()?.setAutoInstall(mode) || null;
  });
  ipcMain.handle("updates:open-release", (event) => {
    if (!contextForSender(event)) return null;
    const releaseUrl = ensureDesktopUpdates()?.getState().release?.releaseUrl;
    return releaseUrl ? shell.openExternal(releaseUrl) : null;
  });
}

function isMainAppDocumentSender(event, win) {
  const sender = event?.sender;
  if (!sender || !win || win.isDestroyed() || sender !== win.webContents) return false;
  if (event.senderFrame !== undefined && (!event.senderFrame || event.senderFrame !== sender.mainFrame)) {
    return false;
  }
  const senderUrl = event.senderFrame?.url || sender.getURL?.() || "";
  if (senderUrl) {
    try {
      if (new URL(senderUrl).origin !== UI_ORIGIN) return false;
    } catch (_error) {
      return false;
    }
  }
  return true;
}

function appDocumentWindow(eventOrSender) {
  const event = eventOrSender && typeof eventOrSender === "object" && "sender" in eventOrSender
    ? eventOrSender
    : { sender: eventOrSender };
  const sender = event.sender;
  if (!sender) return null;
  const win = BrowserWindow.getAllWindows().find(
    (candidate) => !candidate.isDestroyed() && candidate.webContents === sender,
  ) || null;
  return win && isMainAppDocumentSender(event, win) ? win : null;
}

function playSystemSound(name) {
  const safeName = path.basename(String(name || "Pop"));
  if (process.platform === "darwin") {
    execFile("/usr/bin/afplay", [path.join("/System/Library/Sounds", `${safeName}.aiff`)], () => {});
    return;
  }
  if (process.platform === "win32") {
    execFile("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", "[System.Media.SystemSounds]::Asterisk.Play()"], { windowsHide: true }, () => {});
    return;
  }
  if (process.platform === "linux") {
    execFile("paplay", ["/usr/share/sounds/freedesktop/stereo/complete.oga"], () => {});
  }
}

// Notifications and keep-awake are reported by every app window; the
// service collapses them into one notification and one power hold.
function registerAttentionIpc() {
  const attention = new DesktopAttentionService({
    statePath: path.join(app.getPath("userData"), "attention-prefs.json"),
    createNotification: (options) => new Notification(options),
    listSystemSounds: () => process.platform !== "darwin" ? ["default"] : fs.readdirSync("/System/Library/Sounds")
      .filter((file) => file.endsWith(".aiff")).map((file) => file.slice(0, -".aiff".length)),
    playSound: playSystemSound,
    notificationsSupported: () => Notification.isSupported(),
    powerSaveBlocker,
    isAppFocused: () => Boolean(BrowserWindow.getFocusedWindow()),
    onBusyChange: (busy) => {
      desktopUpdates?.notifyBusyChanged(busy);
      taskbar?.setBusy(busy);
    },
    onWaitingChange: (count) => { taskbar?.setWaiting(count); },
    onAttention: (senderId) => {
      const open = appWindows();
      taskbar?.flash(open.find((win) => win.webContents.id === senderId) || open[0]);
    },
    openSession: (senderId, sessionId) => {
      const sender = BrowserWindow.getAllWindows().find((candidate) =>
        !candidate.isDestroyed() && candidate.webContents.id === senderId,
      );
      // Any window can be the first to report. The page of a full window brings the small one forward that has it.
      const small = sender && isSmallWindow(contextsByBrowserWindowId.get(sender.id)?.id);
      const win = (small ? pageWindow() : sender) || sender || appWindows()[0];
      if (!win) return;
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
      if (sessionId) win.webContents.send("attention:open-session", sessionId);
    },
    emit: (prefs) => {
      for (const win of BrowserWindow.getAllWindows()) {
        if (!win.isDestroyed() && !win.webContents.isDestroyed()) win.webContents.send("attention:prefs", prefs);
      }
    },
  });
  desktopAttention = attention;
  const tracked = new Set();
  const track = (sender) => {
    if (tracked.has(sender.id)) return;
    tracked.add(sender.id);
    const id = sender.id;
    sender.once("destroyed", () => {
      tracked.delete(id);
      attention.forgetSender(id);
    });
  };
  ipcMain.handle("attention:get-prefs", (event) => {
    if (!appDocumentWindow(event)) return null;
    return attention.getPrefs();
  });
  ipcMain.handle("attention:sounds", (event) => {
    if (!appDocumentWindow(event)) return [];
    return attention.getSounds();
  });
  ipcMain.handle("attention:preview-sound", (event, sound) => {
    if (!appDocumentWindow(event)) return false;
    return attention.previewSound(sound);
  });
  ipcMain.handle("attention:set-prefs", (event, patch) => {
    if (!appDocumentWindow(event)) return attention.getPrefs();
    return attention.setPrefs(patch);
  });
  ipcMain.on("attention:notify", (event, request) => {
    if (!appDocumentWindow(event)) return;
    attention.notify(event.sender.id, request);
  });
  ipcMain.on("attention:waiting", (event, count) => {
    if (!appDocumentWindow(event)) return;
    track(event.sender);
    attention.reportWaiting(event.sender.id, count);
  });
  ipcMain.on("attention:busy", (event, busy) => {
    if (!appDocumentWindow(event)) return;
    track(event.sender);
    attention.reportBusy(event.sender.id, Boolean(busy));
  });
}

// agent 接管内置浏览器的数据面通道：后端 browser 工具（engine=auto/app）经
// CDP attach 这里的可见 web tab。Electron 默认只绑 127.0.0.1，不对外暴露；
// 9222 留给后端 sidecar Chrome，互不冲突。必须在 app ready 之前设置。
// An update's trial leaves the port to the running App (main/self-update/trial-sandbox.js).
if (!trialSandbox.inTrial()) app.commandLine.appendSwitch("remote-debugging-port", String(INSTANCE.debugPort));

// Nothing here is encrypted with a key of the user's keychain (safeStorage on
// Windows only, main/terminal/terminal-text-cipher.js; cookie encryption off): Chromium is never to look for one there, or in the
// password store of a Linux desktop, nor the system to ask the user for it.
if (process.platform === "darwin") app.commandLine.appendSwitch("use-mock-keychain");
if (process.platform === "linux") app.commandLine.appendSwitch("password-store", "basic");

let currentChrome = themeChrome.chromeForTheme("beige-dark");

// "Restart to update" pictures the main window first; the next start shows
// that picture while its worker comes up, so the UI seems to stay put. A
// picture older than a few minutes is no longer what the window showed.
const UPDATE_SNAPSHOT_MAX_AGE_MS = 5 * 60_000;
function updateSnapshotPath() {
  return path.join(app.getPath("userData"), "update-snapshot.jpg");
}

let updateSnapshot;
// Read once, for the first wait page after an update, when it must be there
// as that page appears; it is one small picture.
function readUpdateSnapshot() {
  if (updateSnapshot !== undefined) return updateSnapshot;
  updateSnapshot = null;
  try {
    const file = updateSnapshotPath();
    if (Date.now() - fs.statSync(file).mtimeMs < UPDATE_SNAPSHOT_MAX_AGE_MS) {
      updateSnapshot = `data:image/jpeg;base64,${fs.readFileSync(file).toString("base64")}`;
    }
    // One-shot per launch: never leave a snapshot on disk for a later crash or recovery restart.
    fs.rm(file, { force: true }, () => {});
  } catch {
    /* no picture: the plain background */
  }
  return updateSnapshot;
}

function forgetUpdateSnapshot() {
  updateSnapshot = null;
  fs.rm(updateSnapshotPath(), { force: true }, () => {});
}

async function captureUpdateSnapshot() {
  try {
    const win = windows.get("main")?.win;
    if (!win || win.isDestroyed() || !win.isVisible() || isErrorPageUrl(win.webContents.getURL?.())) return;
    const image = await win.webContents.capturePage();
    const { width } = win.getContentBounds();
    const picture = image.getSize().width > width ? image.resize({ width, quality: "good" }) : image;
    await fs.promises.writeFile(updateSnapshotPath(), picture.toJPEG(85));
  } catch (error) {
    console.error(`[desktop] could not picture the window before the update: ${error.message}`);
  }
}

function errorPageUrl(phase = "waiting") {
  return themeChrome.buildErrorPageUrl(currentChrome, WORKER_COMMAND, phase, {
    port: WEB_PORT,
    holder: portHeldBy,
    setting: WEB_PORT_CHOICE.source,
    snapshot: phase === "waiting" ? readUpdateSnapshot() : null,
  });
}

function isErrorPageUrl(url) {
  return themeChrome.isErrorPageUrl(url);
}

/**
 * Whether an installer (`install-app.sh`, the local refresh) is replacing
 * this App right now. It quits the App and stops the worker first, so an
 * App opened meanwhile finds no backend: it then waits for the installer
 * instead of starting a worker from the half-installed runtime.
 */
function appInstallInProgress() {
  if (shellContext?.switchingInProgress?.()) return true;
  // The stable installers' lock says nothing about the development runtime.
  if (!app.isPackaged || INSTANCE.development) return false;
  return installInProgress(installLockPath(process.execPath));
}

/** Show the waiting page for `phase` unless the window already shows it. */
function showWaitPage(ctx, phase) {
  if (ctx.win.isDestroyed()) return;
  if (themeChrome.waitPagePhase(ctx.win.webContents.getURL?.()) === phase) return;
  void ctx.win.loadURL(errorPageUrl(phase)).catch(() => {});
}

function themePrefsPath() {
  return path.join(app.getPath("userData"), themeChrome.PREFS_FILE_NAME);
}

/** The OS appearance; the App's pages read it through the preload (theme.systemDark). */
function systemPrefersDark() {
  return systemAppearance.systemPrefersDark(nativeTheme);
}

function resolveStartupChrome(source = "startup") {
  const systemDark = systemPrefersDark();
  const resolved = themeChrome.loadResolvedChrome({
    userDataPath: app.getPath("userData"),
    systemDark,
  });
  themeChrome.recordThemeEvent(app.getPath("userData"), { source, ...resolved, previousTheme: null, systemDark });
  currentChrome = resolved.chrome;
  return resolved;
}

let lastAppliedPrefsKey = "";
const lastWindowBg = new WeakMap();

function applyWindowChrome(payload = {}) {
  const theme = themeChrome.isThemeId(payload.theme) ? payload.theme : null;
  const accentColor = themeChrome.normalizeHex(payload.accentColor);
  const fromTheme = theme ? themeChrome.chromeForTheme(theme, accentColor) : currentChrome;
  const background = themeChrome.colorToHex(payload.backgroundColor) || fromTheme.bg;
  currentChrome = { ...fromTheme, bg: background };
  if (accentColor) currentChrome.link = accentColor;
  // App windows only: the agent cursor and other overlays are transparent
  // windows, and a background colour would paint them as an opaque tile.
  for (const { win } of windows.values()) {
    try {
      if (win.isDestroyed()) continue;
      if (lastWindowBg.get(win) !== currentChrome.bg) {
        win.setBackgroundColor(currentChrome.bg);
        lastWindowBg.set(win, currentChrome.bg);
      }
      applyNativeTitleBarChrome(win, process.platform, currentChrome, { onlyIfChanged: true });
      if (isErrorPageUrl(win.webContents.getURL?.())) {
        void win.loadURL(errorPageUrl()).catch(() => {});
      }
    } catch (_error) {
      /* Window teardown must not abort a theme update. */
    }
  }
  const style = themeChrome.THEME_STYLES.includes(payload.style)
    || payload.style === "custom"
    ? themeChrome.coerceThemeStyle(payload.style)
    : null;
  const mode = themeChrome.THEME_MODES.includes(payload.mode) ? payload.mode : null;
  if (theme && style && mode) {
    const prefsKey = `${style}|${mode}|${theme}|${accentColor || ""}`;
    if (prefsKey !== lastAppliedPrefsKey) {
      try {
        themeChrome.writePrefsFile(themePrefsPath(), { style, mode, theme, accent: accentColor });
        lastAppliedPrefsKey = prefsKey;
      } catch (_error) {
        /* Cache write is best-effort; Chromium localStorage remains the store. */
      }
    }
  }
}

const recoveryCoordinator = createRecoveryCoordinator();

// ---------------------------------------------------------------- worker boot

function probe(url, timeoutMs) {
  return new Promise((resolve) => {
    const mod = url.startsWith("https:") ? https : http;
    const req = mod.get(url, { timeout: timeoutMs }, (res) => {
      res.resume();
      resolve(res.statusCode >= 200 && res.statusCode < 300);
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", () => resolve(false));
  });
}

const MACOS_WORKER_HOST_JS =
  'const { spawn } = require("node:child_process");'
  + 'const env = { ...process.env };'
  + 'delete env.ELECTRON_RUN_AS_NODE;'
  + 'const child = spawn(process.argv[1], process.argv.slice(2), { stdio: "inherit", env });'
  + 'for (const sig of ["SIGTERM", "SIGINT", "SIGHUP"]) {'
  + '  process.on(sig, () => { try { child.kill(sig); } catch {} });'
  + '}'
  + 'child.on("error", (err) => { console.error(err && err.message ? err.message : String(err)); process.exit(127); });'
  + 'child.on("exit", (code, signal) => {'
  + '  if (signal) { try { process.kill(process.pid, signal); } catch {} process.exit(128); }'
  + '  process.exit(code ?? 1);'
  + '});';

function macosAppBundlePath() {
  if (process.platform !== "darwin" || !app.isPackaged) return null;
  const bundle = path.resolve(process.execPath, "..", "..", "..");
  return bundle.endsWith(".app") ? bundle : null;
}

let managedRestarts = 0;

// A sealed version's worker starts through the launcher, so its version guard
// counts the attempt. An attempt that dies is retried by the recovery cycle
// until the guard moves the pointer back or the recovery page takes over.
async function spawnManagedWorker(action) {
  if (action === "restart") managedRestarts += 1;
  const restartsBefore = managedRestarts;
  let launch;
  try {
    launch = shellContext.resolveWorker();
    if (action === "restart") {
      await shellContext.stopWorker();
      invalidateWorkerStartUrlCache();
    }
  } catch (error) {
    if (action === "restart") {
      finishWorkerRestart();
      // Nothing was replaced: if the old worker ends later, its exit counts.
      managedRestarts -= 1;
    } else invalidateWorkerStartUrlCache();
    recoveryCoordinator.workerSpawned = false;
    console.error(`[desktop] worker start failed: ${error.message}`);
    void shellContext.openRecovery("failed");
    return;
  }
  const env = { ...process.env, ...webPort.workerPortEnv(WEB_PORT_CHOICE), ...launch.env };
  env.OPENPROGRAM_DESKTOP_MANAGED_UPDATES = "1";
  // The worker lists this App among the version store's users, so the last
  // uninstaller knows whether the store is still needed.
  if (app.isPackaged) env.OPENPROGRAM_APP_PATH = path.dirname(process.execPath);
  const appBundle = macosAppBundlePath();
  let command = launch.command;
  let args = launch.args;
  if (appBundle) {
    env.OPENPROGRAM_RESPONSIBLE_APP = appBundle;
    env.ELECTRON_RUN_AS_NODE = "1";
    command = process.execPath;
    args = ["-e", MACOS_WORKER_HOST_JS, "--", launch.command, ...launch.args];
  }
  delete env.PYTHONHOME;
  if (!launch.env.PYTHONPATH) delete env.PYTHONPATH;
  const log = fs.openSync(launch.logFile, "a");
  const child = spawn(command, args, {
    detached: true,
    stdio: ["ignore", log, log],
    env,
    windowsHide: process.platform === "win32",
  });
  fs.closeSync(log);
  if (action === "restart") finishWorkerRestart();
  child.on("error", (error) => {
    invalidateWorkerStartUrlCache();
    recoveryCoordinator.workerSpawned = false;
    console.error(`[desktop] worker start failed: ${error.message}`);
  });
  child.on("exit", (code) => {
    invalidateWorkerStartUrlCache();
    // A restart ended this one: its exit says nothing about its replacement.
    if (restartsBefore !== managedRestarts) return;
    recoveryCoordinator.workerSpawned = false;
    if (code === 0) return;
    recoveryCoordinator.startRejected = true;
    recoveryCoordinator.restartIssued = false;
    recoveryCoordinator.unreachableProbes = 0;
  });
  child.unref();
}

function spawnWorker(action = "start") {
  if (action === "restart") beginWorkerRestart();
  else invalidateWorkerStartUrlCache();
  if (shellContext) {
    void spawnManagedWorker(action);
    return;
  }
  const env = { ...process.env, ...webPort.workerPortEnv(WEB_PORT_CHOICE) };
  env.OPENPROGRAM_DESKTOP_MANAGED_UPDATES = "1";
  const appBundle = macosAppBundlePath();
  if (appBundle) {
    env.OPENPROGRAM_RESPONSIBLE_APP = appBundle;
    env.OPENPROGRAM_APP_PATH = path.dirname(process.execPath);
  }
  delete env.PYTHONHOME;
  delete env.PYTHONPATH;
  let launch;
  if (INSTANCE.development) {
    launch = resolveInstanceWorker(INSTANCE);
    Object.assign(env, launch.env);
  } else if (app.isPackaged) {
    env.OPENPROGRAM_IMMUTABLE_RUNTIME = "1";
    launch = resolvePackagedWorker(process.resourcesPath, app.getVersion());
    Object.assign(env, launch.env);
  } else {
    launch = { command: "openprogram", args: ["worker", "start"] };
  }
  if (action === "restart" || action === "stop") {
    launch = { ...launch, args: [...launch.args.slice(0, -1), action] };
  }
  const child = spawn(launch.command, launch.args, {
    detached: true,
    stdio: "ignore",
    env,
    // A packaged background worker must never allocate a visible console or
    // open the user's default Windows Terminal in front of the app.
    windowsHide: process.platform === "win32",
  });
  child.on("error", (error) => {
    if (action === "restart") finishWorkerRestart();
    else invalidateWorkerStartUrlCache();
    recoveryCoordinator.workerSpawned = false;
    console.error(`[desktop] worker start failed: ${error.message}`);
  });
  child.on("exit", (code) => {
    if (action === "restart") finishWorkerRestart();
    else if (action === "stop") invalidateWorkerStartUrlCache();
    recordWorkerCommandExit(recoveryCoordinator, action, code);
  });
  child.unref();
}

// Who holds this App's port when it is not this account's worker, as
// `web auth-url` named it; null while the port is free or ours. Such a
// listener is never given this account's token.
let portHeldBy = null;

// Asking means starting Python (`web auth-url`), so it never blocks the main
// process, and callers that ask at the same time share one run.
let workerStartUrlTask = null;
let cachedWorkerStartUrl = null;
let workerStartUrlGeneration = 0;
const WORKER_START_URL_CACHE_MS = 10_000;
const WORKER_RESTART_SETTLE_MS = 20_000;
let workerRestartPending = null;

function invalidateWorkerStartUrlCache() {
  workerStartUrlGeneration += 1;
  cachedWorkerStartUrl = null;
  workerStartUrlTask = null;
}

function beginWorkerRestart() {
  invalidateWorkerStartUrlCache();
  workerRestartPending = { until: Date.now() + WORKER_RESTART_SETTLE_MS };
}

function finishWorkerRestart() {
  invalidateWorkerStartUrlCache();
  workerRestartPending = null;
}

function workerRestartSettled() {
  if (!workerRestartPending) return true;
  if (Date.now() < workerRestartPending.until) return false;
  workerRestartPending = null;
  return true;
}

function resolveWorkerStartUrl({ fresh = false } = {}) {
  if (fresh) invalidateWorkerStartUrlCache();
  if (cachedWorkerStartUrl && Date.now() - cachedWorkerStartUrl.at < WORKER_START_URL_CACHE_MS) {
    return Promise.resolve(cachedWorkerStartUrl.url);
  }
  const generation = workerStartUrlGeneration;
  if (!workerStartUrlTask || workerStartUrlTask.generation !== generation) {
    let task;
    task = {
      generation,
      promise: (async () => {
        let heldBy = null;
        const url = await authenticatedStartUrl((holder) => {
          heldBy = holder || ""; // the page says it in words
        });
        if (generation !== workerStartUrlGeneration) return null;
        portHeldBy = heldBy;
        if (url) cachedWorkerStartUrl = { url, at: Date.now() };
        return url;
      })().finally(() => {
        if (workerStartUrlTask === task) workerStartUrlTask = null;
      }),
    };
    workerStartUrlTask = task;
  }
  return workerStartUrlTask.promise;
}

// The worker moved this account's port because another program or account
// held it: the App's addresses are fixed for its run, so it starts again on
// the new port. Once per run.
let relaunchingForPort = false;
function followMovedWebPort() {
  if (relaunchingForPort) return true;
  const moved = webPort.movedWebPort(WEB_PORT_CHOICE, WEB_PORT_FILES);
  if (moved === null) return false;
  invalidateWorkerStartUrlCache();
  relaunchingForPort = true;
  console.log(`[desktop] the worker moved from port ${WEB_PORT} to ${moved}: reopening on it`);
  // An AppImage relaunches from its file, not its mount, which goes away.
  app.releaseSingleInstanceLock?.();
  app.relaunch(shellContext?.relaunchOptions?.());
  app.quit();
  return true;
}

// While a port the user set is held by someone else, nothing changes until
// they quit it; ask far less often than the startup probe.
const PORT_HELD_INTERVAL_MS = 5_000;

function stateDirForEnv(env = process.env) {
  const explicit = (env.OPENPROGRAM_STATE_DIR || "").trim();
  return explicit || webPort.stateDirectory(env);
}

async function authenticatedStartUrl(notePortHeld) {
  if (shellContext) {
    let launch;
    try {
      launch = shellContext.resolveWorker();
    } catch {
      return null;
    }
    const env = { ...process.env, ...launch.env };
    const direct = await resolveDirectAuthenticatedStartUrl(START_URL, stateDirForEnv(env));
    if (direct) return direct;
    return resolveAuthenticatedStartUrl(START_URL, env, [
      { command: launch.authCommand, args: launch.authArgs },
    ], notePortHeld);
  }
  if (!app.isPackaged) {
    const direct = await resolveDirectAuthenticatedStartUrl(START_URL, stateDirForEnv(process.env));
    if (direct) return direct;
    return resolveAuthenticatedStartUrl(START_URL, process.env, undefined, notePortHeld);
  }
  const launch = INSTANCE.development
    ? resolveInstanceWorker(INSTANCE)
    : resolvePackagedWorker(process.resourcesPath, app.getVersion());
  const env = { ...process.env, ...launch.env };
  const direct = await resolveDirectAuthenticatedStartUrl(START_URL, stateDirForEnv(env));
  if (direct) return direct;
  return resolveAuthenticatedStartUrl(START_URL, env, [
    {
      command: launch.authCommand || launch.command,
      args: ["-I", "-B", "-m", "openprogram"],
    },
  ], notePortHeld);
}

function readLocalJson(url, headers = {}, timeoutMs = 1500) {
  return new Promise((resolve) => {
    const request = http.get(url, { headers, timeout: timeoutMs }, (response) => {
      if (typeof response?.on !== "function") {
        response?.resume?.();
        resolve(null);
        return;
      }
      let body = "";
      if (typeof response.setEncoding === "function") response.setEncoding("utf8");
      response.on("data", (chunk) => { body += chunk; });
      response.on("end", () => {
        try {
          resolve(response.statusCode === 200 ? JSON.parse(body) : null);
        } catch {
          resolve(null);
        }
      });
    });
    request.on("timeout", () => request.destroy(new Error("timeout")));
    request.on("error", () => resolve(null));
  });
}

/** The version the worker on this App's port runs; older workers answer only with a token. */
async function runningWorkerVersion(authenticatedUrl, prefetchedHealth = null) {
  const health = prefetchedHealth ?? await readLocalJson(HEALTH_URL);
  if (typeof health?.version === "string") return health.version;
  const token = ownerAuthTokenFromStartUrl(authenticatedUrl);
  if (!token) return null;
  const system = await readLocalJson(new URL("/api/system/version", START_URL).toString(), {
    Authorization: `Bearer ${token}`,
  });
  return typeof system?.currentVersion === "string" ? system.currentVersion : null;
}

/** The version a worker on this port should run, or null when any may. */
function expectedWorkerVersion() {
  if (INSTANCE.development || !app.isPackaged || process.env.OPENPROGRAM_DESKTOP_URL) return null;
  if (shellContext) return shellContext.versionId && !shellContext.switchingInProgress?.() ? runningReleaseVersion() : null;
  return app.getVersion();
}

// While a worker from another version is being replaced, its health answer is
// not the one the windows are waiting for.
const WORKER_VERSION_RESTART_MS = 60_000;
let workerVersionRestart = null;

function workerSwitching() {
  return typeof shellContext !== "undefined" && shellContext?.switchingInProgress?.();
}

async function restartWorkerFromOtherVersion(authenticatedUrl, prefetchedHealth = null, recovering = null) {
  const expected = expectedWorkerVersion();
  if (!expected || recoveryCoordinator.workerVersionChecked) return false;
  const running = await runningWorkerVersion(authenticatedUrl, prefetchedHealth);
  // An older worker may have needed a second request to report its version.
  if (recovering && (recovering.win.isDestroyed() || !recovering.recovery.active)) return false;
  if (running !== expected && workerSwitching()) return false;
  if (workerVersionAction(recoveryCoordinator, running, expected) !== "restart") return false;
  console.log(`[desktop] the running worker is ${running}, this App is ${expected}: restarting it`);
  invalidateWorkerStartUrlCache();
  workerVersionRestart = { expected, authenticatedUrl, until: Date.now() + WORKER_VERSION_RESTART_MS };
  recoveryCoordinator.workerSpawned = true;
  spawnWorker("restart");
  return true;
}

async function workerVersionSettled() {
  if (!workerVersionRestart) return true;
  const { expected, authenticatedUrl, until } = workerVersionRestart;
  const freshUrl = await resolveWorkerStartUrl({ fresh: true }).catch(() => null);
  if (Date.now() < until && await runningWorkerVersion(freshUrl || authenticatedUrl) !== expected) return false;
  workerVersionRestart = null;
  return true;
}

let permissionRestartChecked = false;
async function restartWorkerForPermission(authenticatedUrl) {
  if (permissionRestartChecked || process.platform !== "darwin") return false;
  if ((typeof shellContext !== "undefined" && shellContext?.switchingInProgress?.()) || workerVersionRestart || !workerRestartSettled()) {
    return false;
  }
  const token = ownerAuthTokenFromStartUrl(authenticatedUrl);
  if (!token) return false;
  const status = await readLocalJson(
    new URL("/api/system/access/process-status", START_URL).toString(),
    { Authorization: `Bearer ${token}` },
  );
  if (!status || typeof status !== "object") return false;
  permissionRestartChecked = true;
  const staleScreenCapture =
    systemPreferences?.getMediaAccessStatus?.("screen") === "granted"
    && status.screen_recording_in_process === false;
  if (status.needs_permission_restart !== true && !staleScreenCapture) return false;
  console.log("[desktop] restarting background worker to apply newly granted system permissions");
  invalidateWorkerStartUrlCache();
  recoveryCoordinator.workerSpawned = true;
  spawnWorker("restart");
  return true;
}

async function resolveStartUrl() {
  if (followMovedWebPort()) return errorPageUrl();
  if (workerSwitching()) return errorPageUrl("updating");
  let workerWasReachable = false;
  const workerAlive = hasServedWorkerPid(stateDirForEnv());
  const plan = startupProbePlan({
    platform: process.platform,
    workerPidAlive: workerAlive,
  });
  for (let i = 0; i < plan.attempts; i++) {
    const probed = await probeLocalHealth(HEALTH_URL, plan.timeoutMs);
    if (!probed.listening) {
      portHeldBy = null;
      invalidateWorkerStartUrlCache();
      continue;
    }
    if (!probed.healthy) invalidateWorkerStartUrlCache();
    const authenticated = await resolveWorkerStartUrl();
    if (authenticated) {
      workerWasReachable = true;
      recoveryCoordinator.workerSpawned = false;
      if (await restartWorkerFromOtherVersion(authenticated, probed.health)) return errorPageUrl();
      if (await restartWorkerForPermission(authenticated)) return errorPageUrl();
      return workerSwitching() ? errorPageUrl("updating") : authenticated;
    }
    if (portHeldBy !== null) {
      // Not this account's worker. A port the user set stays theirs to free;
      // a chosen one moves when this account's own worker starts.
      if (webPort.portIsFixed(WEB_PORT_CHOICE)) return errorPageUrl("port");
      break;
    }
    if (probed.healthy) {
      workerWasReachable = true;
      recoveryCoordinator.workerSpawned = false;
    }
  }
  if (!workerWasReachable && appInstallInProgress()) return errorPageUrl("updating");
  if (!workerWasReachable && !recoveryCoordinator.workerSpawned && !workerAlive) {
    recoveryCoordinator.workerSpawned = true;
    spawnWorker();
  }
  return errorPageUrl();
}

// The shell's recovery page takes over when the version the launcher fell back
// to does not come up either. Offered once per outage, so closing it sticks.
// A worker whose process is alive is still starting or busy: it is not a
// version that failed until it stays silent for the hang limit.
let unreachableSince = null;
let recoveryOffered = false;
function watchManagedRecovery(reachable, installing, workerPid = null) {
  if (!shellContext?.recoveryDue) return;
  if (reachable || installing) {
    unreachableSince = null;
    recoveryOffered = false;
    return;
  }
  unreachableSince ??= Date.now();
  const unreachableMs = Date.now() - unreachableSince;
  if (workerMayStillAnswer({ workerAlive: workerPid !== null, unreachableMs: recoveryCoordinator.silentMs })) return;
  if (!recoveryOffered && shellContext.recoveryDue(unreachableMs)) {
    recoveryOffered = true;
    void shellContext.openRecovery("failed");
  }
}

function stopWindowRecovery(ctx) {
  const state = ctx.recovery;
  if (state.timer !== null) clearInterval(state.timer);
  state.active = false;
  state.probeInFlight = false;
  state.timer = null;
}

async function runWindowRecoveryProbe(ctx) {
  const state = ctx.recovery;
  if (ctx.win.isDestroyed() || !beginRecoveryProbe(state, Date.now())) return;
  try {
    if (followMovedWebPort()) return;
    const probeTimeoutMs = process.platform === "win32" ? 1500 : 1000;
    const probed = await probeLocalHealth(HEALTH_URL, probeTimeoutMs);
    // Even a replacement that never answers must release the restart button.
    if (workerVersionRestart && Date.now() >= workerVersionRestart.until) workerVersionRestart = null;
    // The predecessor may still answer while the controller prepares the
    // next worker. The waiting page itself satisfies the shell handshake.
    const switching = workerSwitching();
    const healthy = !switching && workerRestartSettled() && probed.healthy && await workerVersionSettled();
    const listening = probed.listening;
    // A port nobody listens on any more is no longer held by anyone.
    if (!listening) portHeldBy = null;
    if (!healthy) invalidateWorkerStartUrlCache();
    // While a restart is settling, never resolve or re-cache the dying worker's URL.
    const canResolveAuth = !switching && listening && workerRestartSettled() && !workerVersionRestart;
    const authenticated = canResolveAuth
      ? await resolveWorkerStartUrl({ fresh: healthy })
      : null;
    // resolveStartUrl can finish before the existing worker answers. Use
    // the same once-per-launch check before accepting its first response.
    if (ctx.win.isDestroyed() || !state.active) return;
    if (healthy && authenticated && await restartWorkerFromOtherVersion(authenticated, probed.health, ctx)) return;
    const heldByOther = !switching && !authenticated && portHeldBy !== null;
    if (heldByOther && webPort.portIsFixed(WEB_PORT_CHOICE)) {
      // Starting a worker cannot help: it would refuse the held port too. Say
      // who holds it, and keep checking so the UI loads once it is freed.
      state.nextProbeAt = Date.now() + PORT_HELD_INTERVAL_MS;
      watchManagedRecovery(true, false);
      showWaitPage(ctx, "port");
      return;
    }
    // Another account's worker or another program answering on a port this
    // account chose is not reachable for it: its own worker starts and moves.
    const reachable = healthy && !heldByOther;
    const installing = switching || (!reachable && appInstallInProgress());
    const workerPid = reachable ? null : liveWorkerPid(stateDirForEnv());
    const restoring = !installing && restoreRunning(stateDirForEnv(), workerPid, Date.now());
    const action = finishRecoveryProbe(
      state,
      recoveryCoordinator,
      reachable,
      !!authenticated,
      Date.now(),
      RECOVERY_INTERVAL_MS,
      installing || restoring,
      workerPid,
    );
    // Replacing a hung worker gives the new one a fresh outage: no recovery
    // page appears while the old process stops.
    watchManagedRecovery(reachable || (action === "restart" && workerPid !== null), installing || restoring, workerPid);
    if (installing && action === "installing") {
      showWaitPage(ctx, "updating");
    } else if (!reachable && !ctx.win.isDestroyed() && isErrorPageUrl(ctx.win.webContents.getURL?.())) {
      // The installer is done (or was never there): back to the plain wait,
      // or to the page that offers a restart once a live worker stays silent.
      const silent = recoveryCoordinator.silentMs >= SILENT_NOTICE_MS && workerRestartSettled() && !workerVersionRestart;
      showWaitPage(ctx, restoring ? "restoring" : silent ? "silent" : "waiting");
    }
    if (action === "spawn" || action === "restart") {
      spawnWorker(action === "restart" ? "restart" : "start");
    } else if (action === "load" && !ctx.win.isDestroyed()) {
      const resolved = await selfUpdateReopen.resolveStartUrl(ctx, authenticated);
      if (ctx.win.isDestroyed()) return;
      if (!workerRestartSettled() || workerVersionRestart || workerSwitching()) {
        startRecoveryCycle(state);
        return;
      }
      if (state.timer !== null) clearInterval(state.timer);
      state.timer = null;
      const startUrl = applyPendingOpenSession(ctx, resolved);
      ctx.watchInitialPage?.(startUrl);
      void ctx.win.loadURL(startUrl).catch(() => {});
    }
  } finally {
    state.probeInFlight = false;
  }
}

/** The wait page's restart button. Only that page, in an App window, may ask. */
function restartSilentWorker(event) {
  const { sender, senderFrame } = event;
  const ctx = [...windows.values()].find((item) => !item.win.isDestroyed() && item.win.webContents === sender);
  if (!ctx || !senderFrame || senderFrame !== sender.mainFrame) return false;
  if (themeChrome.waitPagePhase(senderFrame.url) !== "silent") return false;
  if (!workerRestartSettled() || workerVersionRestart || appInstallInProgress()) return false;
  recordWorkerRestart(recoveryCoordinator);
  watchManagedRecovery(true, false);
  spawnWorker("restart");
  for (const item of windows.values()) {
    if (themeChrome.waitPagePhase(item.win.webContents.getURL?.()) === "silent") showWaitPage(item, "waiting");
  }
  return true;
}

function startWindowRecovery(ctx, showErrorPage = true) {
  if (ctx.win.isDestroyed()) return;
  if (showErrorPage) forgetUpdateSnapshot();
  if (!ctx.recovery.active) {
    startRecoveryCycle(ctx.recovery);
    ctx.recovery.timer = setInterval(
      () => { void runWindowRecoveryProbe(ctx); },
      RECOVERY_INTERVAL_MS,
    );
  }
  if (showErrorPage) showWaitPage(ctx, appInstallInProgress() ? "updating" : "waiting");
  void runWindowRecoveryProbe(ctx);
}

function recoverErroredWindows() {
  for (const ctx of windows.values()) {
    if (
      ctx.recovery.active ||
      isErrorPageUrl(ctx.win.webContents.getURL?.())
    ) {
      startWindowRecovery(ctx);
    }
  }
}

// ------------------------------------------------------------- window state

const stateFile = () => path.join(app.getPath("userData"), STATE_FILE_NAME);

function currentDisplays() {
  try {
    return require("electron").screen.getAllDisplays();
  } catch (_e) {
    return [];
  }
}

function currentPrimaryDisplay() {
  try {
    return require("electron").screen.getPrimaryDisplay();
  } catch (_e) {
    return null;
  }
}

function loadWindowState() {
  return loadPersistedState(stateFile(), currentDisplays(), {
    primary: currentPrimaryDisplay(),
  });
}

// ----------------------------------------------------------------- web tabs

function makeWindowContext(id, win) {
  return {
    id,
    win,
    views: new Map(),
    visibleViewIds: new Set(),
    pendingTransferToken: null,
    recovery: createRecoveryState(),
  };
}

const windows = new Map();
const contextsByBrowserWindowId = new Map();
let lastFocusedWindowId = null;
// Cross-window drop cue: the id of the window the drag cursor currently hovers
// (a mergeable OpenProgram window that is NOT the drag source). That window
// shows an "add tab here" affordance while it holds this slot. Enter/leave are
// pushed from the existing window-at-cursor poll so no second loop is needed.
let currentHoverTargetId = null;

/** Point the cross-window hover cue at `id` (or null to clear). Sends
 *  hover-leave to the previously highlighted window and hover-enter to the new
 *  one, so at most one destination window is ever highlighted. */
function setTransferHoverTarget(id) {
  if (id === currentHoverTargetId) return;
  const prev = currentHoverTargetId ? windows.get(currentHoverTargetId) : null;
  if (prev && !prev.win.isDestroyed()) {
    prev.win.webContents.send("tab-transfer:hover-leave");
  }
  currentHoverTargetId = id;
  const next = id ? windows.get(id) : null;
  if (next && !next.win.isDestroyed()) {
    next.win.webContents.send("tab-transfer:hover-enter");
  }
}

const transferDecisionFile = () =>
  path.join(app.getPath("userData"), "tab-transfers.json");

const browsingHistoryFile = () =>
  path.join(app.getPath("userData"), "browsing-history.json");
const downloadsFile = () => path.join(app.getPath("userData"), "downloads.json");
const downloads = new Map();
const activeDownloads = new Map();
let activeBrowserImport = null;
const DOWNLOAD_STATES = new Set(["progressing", "completed", "cancelled", "interrupted"]);

const {
  downloadsRoot,
  pathInside,
  pathInsideOrEqual,
  allowedDownloadPath,
  validDownloadEntry,
  publicDownloadEntry,
  ensureLoaded: ensureDownloadsLoaded,
  loadDownloads,
  saveDownloads,
  downloadEntry,
  broadcastDownload,
  downloadReservationKey,
  uniqueDownloadPath,
  registerDownloads,
} = require("./main/web-views/downloads").createDownloads({
  DOWNLOAD_STATES,
  activeDownloads,
  app,
  crypto,
  downloads,
  downloadsFile,
  fs,
  path,
  process,
  session,
  windows,
});

// History is best-effort: a failed write must never break navigation.
function safeRecordVisit(visit) {
  try {
    recordVisit(browsingHistoryFile(), visit);
  } catch (_error) {
    /* history is not worth crashing a navigation over */
  }
}

const {
  reparentRecords,
  restoreRecords,
  makeTransferCoordinator,
} = require("./main/web-views/transfers").createTransfers({
  COMMIT_DECISION_RETRY_LIMIT,
  COMMIT_RECONCILE_INITIAL_MS,
  COMMIT_RECONCILE_MAX_MS,
  DESTINATION_UNDO_TIMEOUT_MS,
  TRANSFER_TIMEOUT_MS,
  ackTransferDecision,
  centerHiddenWindowOnCursor: (...args) => centerHiddenWindowOnCursor(...args),
  setUpSmallWindow: (...args) => setUpSmallWindow(...args),
  clearActionCue: (...args) => clearActionCue(...args),
  clearTimeout,
  closeActionCueWindow: (...args) => closeActionCueWindow(...args),
  closeControlOverlay: (...args) => closeControlOverlay(...args),
  createWindow: (...args) => createWindow(...args),
  crypto,
  loadTransferDecisions,
  putTransferDecision,
  requestPipZoomRestore: (...args) => requestPipZoomRestore(...args),
  saveTransferDecisionsAtomic,
  setTimeout,
  showWindowSmoothly: (...args) => showWindowSmoothly(...args),
  transferDecisionFile,
  validateTransferPayload,
  windows,
});

const tabTransfers = makeTransferCoordinator();
// Other applications' windows inside tabs; made once the app is ready.
let embeddedWindows = null;
let screenshots = null;
let quickEntry = null;
let dictation = null;
let selectionToolbar = null;
let liveControlBar = null;
let appQuitting = false;

function contextForSender(event) {
  const sender = event?.sender;
  const win = sender ? BrowserWindow.fromWebContents(sender) : null;
  const ctx = win ? contextsByBrowserWindowId.get(win.id) : null;
  if (!ctx || !isMainAppDocumentSender(event, ctx.win)) return null;
  return ctx;
}

function focusedContext() {
  const focused = BrowserWindow.getFocusedWindow();
  const direct = focused ? contextsByBrowserWindowId.get(focused.id) : null;
  if (direct && !direct.win.isDestroyed()) {
    lastFocusedWindowId = direct.id;
    return direct;
  }
  if (focused) return null;
  const recent = lastFocusedWindowId
    ? windows.get(lastFocusedWindowId)
    : null;
  if (recent && !recent.win.isDestroyed()) return recent;
  if (recent) lastFocusedWindowId = null;
  return null;
}

function ownerOf(record) {
  const ctx = record ? windows.get(record.ownerId) : null;
  return ctx
    && !ctx.win.isDestroyed()
    && ctx.views.get(record.id) === record
    ? ctx
    : null;
}

function recordFor(ctx, id) {
  if (tabTransfers.isLocked(id)) return null;
  const record = ctx?.views.get(id);
  return record && record.ownerId === ctx.id ? record : null;
}

const debuggerHolds = new Map();
const ACTION_CUE_MS = 2800;

function acquireDebugger(webContents) {
  const client = webContents?.debugger;
  if (!client || webContents.isDestroyed?.()) return null;
  let hold = debuggerHolds.get(client);
  if (!hold) {
    let attachedHere = false;
    try {
      if (!client.isAttached()) {
        client.attach("1.3");
        attachedHere = true;
      }
    } catch {
      return null;
    }
    hold = { count: 0, attachedHere };
    debuggerHolds.set(client, hold);
  }
  hold.count += 1;
  return client;
}

function releaseDebugger(webContents) {
  const client = webContents?.debugger;
  if (!client) return;
  const hold = debuggerHolds.get(client);
  if (!hold) return;
  hold.count -= 1;
  if (hold.count > 0) return;
  debuggerHolds.delete(client);
  if (!hold.attachedHere) return;
  try {
    if (client.isAttached()) client.detach();
  } catch {
    /* session may already be gone */
  }
}

async function withDebugger(webContents, fn) {
  const client = acquireDebugger(webContents);
  if (!client) return null;
  try {
    return await fn(client);
  } catch {
    return null;
  } finally {
    releaseDebugger(webContents);
  }
}

const {
  viewZoomFactor,
  cssViewportSize,
  finiteNumber,
  pointInViewport,
  viewportMatchesMarker,
  actionCueResourceId,
  isStaleActionMarker,
  rememberActionCueIdentity,
  boundsDiffer,
  actionCueStillCurrent,
  overlayUiOrigin,
  stopCueMotion,
  hideActionCueWindow,
  closeActionCueWindow,
  cueWindowContentOrigin,
  sendPendingCue,
  ensureActionCueWindow,
  bindHostOverlayRelayout,
  layoutActionCue,
  placeActionCueWindow,
  setControlGlow,
  cleanupCue,
  clearActionCue,
  showActionView,
} = require("./main/windows/action-cues").createActionCues({
  ACTION_CUE_MS,
  BrowserWindow,
  START_URL,
  WEB_PORT,
  clearTimeout,
  layoutControlOverlay: (...args) => layoutControlOverlay(...args),
  nativeTheme,
  ownerOf: (...args) => ownerOf(...args),
  path,
  recordFor: (...args) => recordFor(...args),
  setTimeout,
});

// The glow, badge and agent cursor over a desktop app an Agent controls.
const agentControl = require("./main/worker/agent-control").createAgentControl({
  BrowserWindow,
  nativeTheme,
  overlayUiOrigin,
  path,
  setTimeout,
  clearTimeout,
});
// Live Control's border and hints on Windows, a window for each display.
let displayOverlays = null;

const {
  sendState,
  forwardFindResult,
  handleWebTabShortcut,
  isWebUrl,
  isTabUrl,
  sendWebTabPopup,
  showWebTabContextMenu,
  loadView,
  ensureView,
  navigateView,
  pipLayoutZoom,
  rememberUserZoom,
  setPipZoom,
  requestPipZoomRestore,
  restorePendingPipZoom,
  findView,
  stopFindView,
  pickElementInView,
  pickRegionInView,
  cancelPickInView,
  captureView,
  zoomView,
  printPdfDefaultName,
  printView,
} = require("./main/web-views/web-views").createWebViews({
  Buffer,
  Menu,
  WebContentsView,
  app,
  boundsDiffer: (...args) => boundsDiffer(...args),
  clearActionCue: (...args) => clearActionCue(...args),
  hideActionCueWindow: (...args) => hideActionCueWindow(...args),
  layoutActionCue: (...args) => layoutActionCue(...args),
  clipboard,
  crypto,
  dialog,
  fs,
  hideControlOverlay: (...args) => hideControlOverlay(...args),
  layoutControlOverlay: (...args) => layoutControlOverlay(...args),
  ownerOf: (...args) => ownerOf(...args),
  path,
  process,
  recordFor: (...args) => recordFor(...args),
  safeRecordVisit: (...args) => safeRecordVisit(...args),
  withDebugger: (...args) => withDebugger(...args),
  tabTransfers,
  onViewCreated: (ctx, record) => {
    scheduleLivePageBudget(ctx);
    webTabRecorder?.viewCreated(record);
  },
  keybindings,
});

// A demonstration in the App's browser (main/web-views/webtab-recorder.js).
let webTabRecorder = null;

// Annotate mode runs in the pickers' isolated world (PICKER_WORLD in
// web-views.js), so starting either one ends the other.
const { annotateView } = require("./main/web-views/webtab-annotate").createWebTabAnnotate({
  ownerOf: (...args) => ownerOf(...args),
  recordFor: (...args) => recordFor(...args),
  world: 1207,
});

const {
  normalizedBounds,
  rendererZoomFactor,
  normalizedRendererBounds,
  normalizedRendererMenuOptions,
  syncVisibleViews,
  currentVisibleItems,
  showView,
  hideView,
  devToolsTargetId,
  activateView,
  resolveView,
  inspectView,
  previewView,
  withView,
  runNativeNavigation,
  destroyView,
  clearOwnedViews,
} = require("./main/windows/view-layout").createViewLayout({
  syncWebCorners: (...args) => syncWebCorners(...args),
  clearActionCue: (...args) => clearActionCue(...args),
  closeActionCueWindow: (...args) => closeActionCueWindow(...args),
  closeControlOverlay: (...args) => closeControlOverlay(...args),
  ensureView: (...args) => ensureView(...args),
  isTabUrl: (...args) => isTabUrl(...args),
  navigateView: (...args) => navigateView(...args),
  recordFor: (...args) => recordFor(...args),
  tabTransfers,
  withDebugger: (...args) => withDebugger(...args),
});

const { syncWebCorners, closeWebCorners } = require("./main/windows/web-corners").createWebCorners({ WebContentsView });

// Pages nobody has used for this long close their renderer process and
// come back at the same URL when next shown or used (idle-discard.js).
const PAGE_IDLE_SLEEP_MS = 10 * 60 * 1000;
const idleDiscard = require("./main/web-views/idle-discard").createIdleDiscard({
  now: () => Date.now(),
  idleMs: PAGE_IDLE_SLEEP_MS,
  destroyView: (...args) => destroyView(...args),
  tabTransfers,
});
const idleSweepTimer = setInterval(() => {
  for (const ctx of windows.values()) {
    try {
      idleDiscard.sweep(ctx);
    } catch (_error) {
      /* a Page that will not close stays as it is */
    }
  }
}, 60 * 1000);
idleSweepTimer?.unref?.();

// A new Page past the window's budget puts the least recently used idle
// Page to sleep right away (idle-discard.js), once the creating call
// (a visible-tab sync, an activation) has finished marking what it shows.
const livePageBudgetPending = new Set();
function scheduleLivePageBudget(ctx) {
  if (!ctx || livePageBudgetPending.has(ctx)) return;
  livePageBudgetPending.add(ctx);
  queueMicrotask(() => {
    livePageBudgetPending.delete(ctx);
    try {
      idleDiscard.enforceCap(ctx);
    } catch (_error) {
      /* a Page that will not close stays as it is */
    }
  });
}

function cleanupWindowContext(ctx) {
  if (
    activeBrowserImport?.ownerId === ctx.id
    && !activeBrowserImport.controller.signal.aborted
  ) {
    activeBrowserImport.controller.abort();
  }
  stopWindowRecovery(ctx);
  closeMainMenu(ctx, true);
  tabTransfers.contextDestroyed(ctx);
  clearOwnedViews(ctx);
  closeWebCorners(ctx);
  ctx.views.clear();
  ctx.visibleViewIds = new Set();
  if (windows.get(ctx.id) === ctx) windows.delete(ctx.id);
  if (contextsByBrowserWindowId.get(ctx.win.id) === ctx) {
    contextsByBrowserWindowId.delete(ctx.win.id);
  }
  if (lastFocusedWindowId === ctx.id) lastFocusedWindowId = null;
  if (![...windows.values()].some((item) => item !== ctx && item.recovery.active)) {
    recoveryCoordinator.workerSpawned = false;
  }
}

// -------------------------------------------------------------- main menu
//
// The ⋮ main menu is its own top-layer WebContentsView loading the app's
// /menu-overlay/main-menu route, added AFTER the web-tab views so it
// covers them (a DOM Radix menu can't, since native views paint above the
// DOM). Singleton per window; closes on outside click (its own blur),
// Esc, window blur/resize, and after a choice.
const MAIN_MENU_WIDTH = 224;
const MAIN_MENU_HEIGHT = 88;
// Extra room around the panel so its drop shadow isn't clipped by the
// view's own edge (the panel itself is smaller than the view).
const MAIN_MENU_GUTTER = 24;
// Generic context-menu overlay (opts.items given): the initial bounds are a
// GUESS (rows are 24px tall, MENU_PANEL adds 6px padding + 1px border per
// side) that only has to survive the first paint — the overlay document
// measures its own panel and sends main-menu:resize with the real pixel size,
// which re-clamps the view against the same window margins. Estimating width
// from label text here would need font metrics the main process doesn't have.
const CONTEXT_MENU_WIDTH = 200;
const CONTEXT_MENU_ROW_HEIGHT = 24;
const CONTEXT_MENU_CHROME = 16;
const MENU_THEME_IDS = themeChrome.THEME_IDS;
const MENU_THEME_ID_SET = new Set(MENU_THEME_IDS);

/** The overlay document measured its own panel — resize the host view to the
 *  real size and re-clamp it against the window edges. Only context menus
 *  (which have a stored anchor) participate; the fixed-size main menu ignores
 *  this. */
const {
  resizeMenuOverlay,
  hasNestedMenuItems,
  menuOverlayUrl,
  closeMainMenu,
  cancelMainMenuClose,
  scheduleMainMenuClose,
  openMainMenu,
  contextForMenuSender,
} = require("./main/windows/menus").createMenus({
  CONTEXT_MENU_CHROME,
  CONTEXT_MENU_ROW_HEIGHT,
  CONTEXT_MENU_WIDTH,
  MAIN_MENU_GUTTER,
  MAIN_MENU_HEIGHT,
  MAIN_MENU_WIDTH,
  MENU_THEME_ID_SET,
  START_URL,
  WEB_PORT,
  WebContentsView,
  cascadeMenuGeometry,
  clampContextMenuPanel,
  clearTimeout,
  contextForSender: (...args) => contextForSender(...args),
  path,
  setTimeout,
  windows,
});

const {
  controlOverlayOwner,
  actionCueOwner,
  hideControlOverlay,
  closeControlOverlay,
  clampControlLayout,
  sendControlOverlayUpdate,
  layoutControlOverlay,
  setControlOverlay,
  handleControlOverlayEvent,
  nativeMenuOwner,
  nativeContextMenus,
} = require("./main/windows/control-overlays").createControlOverlays({
  Menu,
  UI_ORIGIN,
  WebContentsView,
  bindHostOverlayRelayout: (...args) => bindHostOverlayRelayout(...args),
  contextForSender: (...args) => contextForSender(...args),
  finiteNumber: (...args) => finiteNumber(...args),
  overlayUiOrigin: (...args) => overlayUiOrigin(...args),
  ownerOf: (...args) => ownerOf(...args),
  path,
  recordFor: (...args) => recordFor(...args),
  rendererZoomFactor: (...args) => rendererZoomFactor(...args),
  require,
  windows,
});

function registerWebTabIpc() {
  require("./main/web-views/clipboard").registerClipboardIpc(ipcMain, clipboard, nativeMenuOwner);
  ipcMain.handle("native-menu:popup", (event, opts) => {
    const ctx = nativeMenuOwner(event);
    if (!ctx) throw new Error("Unauthorized menu sender");
    return nativeContextMenus.popup(ctx.win, event.sender, opts, rendererZoomFactor(event));
  });
  ipcMain.on("native-menu:close", (event, requestId) => {
    if (nativeMenuOwner(event) && typeof requestId === "string") nativeContextMenus.close(event.sender, requestId);
  });
  ipcMain.on("main-menu:open", (event, opts) => {
    const ctx = contextForSender(event);
    if (ctx) {
      openMainMenu(
        ctx,
        normalizedRendererMenuOptions(event, opts),
        rendererZoomFactor(event),
      );
    }
  });
  ipcMain.on("main-menu:close", (event) => {
    const ctx = contextForMenuSender(event);
    if (ctx) closeMainMenu(ctx);
  });
  ipcMain.on("main-menu:schedule-close", (event, delay) => {
    const ctx = contextForMenuSender(event);
    if (ctx) scheduleMainMenuClose(ctx, delay);
  });
  ipcMain.on("main-menu:cancel-close", (event) => {
    const ctx = contextForMenuSender(event);
    if (ctx) cancelMainMenuClose(ctx);
  });
  ipcMain.on("main-menu:resize", (event, size) => {
    const ctx = contextForMenuSender(event);
    if (ctx) resizeMenuOverlay(ctx, normalizedRendererBounds(event, size));
  });
  ipcMain.handle("main-menu:initial-state", (event) => {
    const ctx = contextForMenuSender(event);
    return ctx?.mainMenuInitialState || null;
  });
  ipcMain.on("main-menu:update-items", (event, items) => {
    const ctx = nativeMenuOwner(event);
    const view = ctx?.mainMenuView;
    if (view && !view.webContents.isDestroyed() && Array.isArray(items)) {
      view.webContents.send("main-menu:update", { items });
    }
  });
  ipcMain.on("main-menu:choose", (event, id, options) => {
    const ctx = contextForMenuSender(event);
    if (!ctx) return;
    ctx.win.webContents.send("main-menu:action", id);
    if (options?.keepOpen !== true) closeMainMenu(ctx);
  });
  ipcMain.on("webtab:ensure", (event, id, url) => {
    const ctx = contextForSender(event);
    // A Page gets its first view only at a URL the view loads (a restored
    // about:blank popup tab gets none until it navigates): a view that never
    // loads has no document and answers no DevTools command, which stalls
    // every client of the App's DevTools endpoint, the Agent's browser tool
    // among them, until it times out.
    if (ctx && (ctx.views.has(id) || ctx.sleepingViews?.has(id) || isTabUrl(url))) ensureView(ctx, id, url);
  });
  ipcMain.on("webtab:navigate", (event, id, url) => {
    const ctx = contextForSender(event);
    if (!ctx) return;
    const pending = navigateView(ctx, id, url);
    if (pending) {
      const owned = recordFor(ctx, id);
      void pending.catch(() => {});
    }
  });
  ipcMain.handle("webtab:activate", (event, id, url, requireVisible) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string"
      ? activateView(
          ctx,
          id,
          typeof url === "string" ? url : "",
          requireVisible === true,
        )
      : null;
  });
  ipcMain.handle("webtab:resolve", (event, id) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string" ? resolveView(ctx, id) : null;
  });
  ipcMain.handle("webtab:inspect", (event, id) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string" ? inspectView(ctx, id) : null;
  });
  ipcMain.handle("webtab:preview", (event, id, allowBackground) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string"
      ? previewView(ctx, id, allowBackground === true)
      : null;
  });
  ipcMain.on("webtab:sync-visible", (event, items) => {
    const ctx = contextForSender(event);
    if (ctx) {
      const normalizedItems = Array.isArray(items)
        ? items.map((item) => ({
            ...item,
            bounds: normalizedRendererBounds(event, item?.bounds),
            corners: item?.corners ? { ...item.corners, zoom: rendererZoomFactor(event) } : null,
          }))
        : items;
      syncVisibleViews(ctx, normalizedItems);
    }
  });
  ipcMain.on("webtab:set-bounds", (event, id, bounds) => {
    const ctx = contextForSender(event);
    if (ctx && bounds) {
      withView(ctx, id, (record) => {
        record.view.setBounds(normalizedRendererBounds(event, bounds));
        syncWebCorners(ctx, currentVisibleItems(ctx).map((item) => ({ ...item, record: recordFor(ctx, item.id) })));
      });
    }
  });
  ipcMain.on("webtab:show", (event, id) => {
    const ctx = contextForSender(event);
    if (ctx) showView(ctx, id);
  });
  ipcMain.on("webtab:hide", (event, id) => {
    const ctx = contextForSender(event);
    if (ctx) hideView(ctx, id);
  });
  ipcMain.on("webtab:destroy", (event, id) => {
    const ctx = contextForSender(event);
    if (ctx) destroyView(ctx, id);
  });
  ipcMain.handle("webtab:destroy-confirmed", (event, id) => {
    const ctx = contextForSender(event);
    return ctx ? destroyView(ctx, id, { strict: true }) : false;
  });
  ipcMain.on("webtab:reload", (event, id, options) => {
    const ctx = contextForSender(event);
    if (ctx) runNativeNavigation(ctx, id, (wc) => (options?.hard ? wc.reloadIgnoringCache() : wc.reload()));
  });
  ipcMain.on("webtab:stop", (event, id) => {
    const ctx = contextForSender(event);
    if (ctx) runNativeNavigation(ctx, id, (wc) => wc.stop());
  });
  ipcMain.on("webtab:go-back", (event, id) => {
    const ctx = contextForSender(event);
    if (ctx) runNativeNavigation(ctx, id, (wc) => wc.navigationHistory.goBack());
  });
  ipcMain.on("webtab:go-forward", (event, id) => {
    const ctx = contextForSender(event);
    if (ctx) runNativeNavigation(ctx, id, (wc) => wc.navigationHistory.goForward());
  });
  ipcMain.on("webtab:find", (event, id, query, options) => {
    const ctx = contextForSender(event);
    if (ctx) findView(ctx, id, query, options);
  });
  ipcMain.on("webtab:stop-find", (event, id, action) => {
    const ctx = contextForSender(event);
    if (ctx) stopFindView(ctx, id, action);
  });
  ipcMain.handle("webtab:pick-element", (event, id) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string" ? pickElementInView(ctx, id) : null;
  });
  ipcMain.handle("webtab:pick-region", (event, id) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string" ? pickRegionInView(ctx, id) : null;
  });
  ipcMain.on("webtab:cancel-pick", (event, id) => {
    const ctx = contextForSender(event);
    if (ctx && typeof id === "string") cancelPickInView(ctx, id);
  });
  ipcMain.handle("webtab:annotate", (event, id, action, options) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string" && typeof action === "string"
      ? annotateView(ctx, id, action, options) : false;
  });
  ipcMain.handle("webtab:zoom", (event, id, action) => {
    const ctx = contextForSender(event);
    return ctx ? zoomView(ctx, id, action) : null;
  });
  ipcMain.on("webtab:set-pip-zoom", (event, id, width, height) => {
    const ctx = contextForSender(event);
    const zoom = rendererZoomFactor(event);
    if (ctx) setPipZoom(ctx, id, width == null ? null : Math.round(width * zoom),
      height == null ? undefined : Math.round(height * zoom));
  });
  ipcMain.handle("webtab:print", (event, id) => {
    const ctx = contextForSender(event);
    return ctx ? printView(ctx, id) : false;
  });
  ipcMain.handle("webtab:capture", (event, id, mode) => {
    const ctx = contextForSender(event);
    return ctx ? captureView(ctx, id, mode === "presentation" ? mode : undefined) : null;
  });
  ipcMain.handle("webtab:show-action", (event, id, marker) => {
    const ctx = contextForSender(event);
    return ctx && typeof id === "string" ? showActionView(ctx, id, marker) : false;
  });
  ipcMain.on("webtab:control-glow", (event, id, held) => {
    const ctx = contextForSender(event);
    if (!ctx || typeof id !== "string") return;
    setControlGlow(ctx, id, held === true);
  });
  ipcMain.on("webtab:control-overlay", (event, id, payload) => {
    const ctx = contextForSender(event);
    if (!ctx || typeof id !== "string") return;
    setControlOverlay(ctx, id, payload);
  });
  ipcMain.on("webtab:control-overlay-ready", (event) => {
    const owner = controlOverlayOwner(event);
    if (!owner) return;
    owner.record.controlReady = true;
    sendControlOverlayUpdate(owner.record);
  });
  ipcMain.on("webtab:control-overlay-event", (event, payload) => {
    handleControlOverlayEvent(event, payload);
  });
  ipcMain.on("native:action-cue", (event, cue) => {
    if (!contextForSender(event) && !liveControlBar?.ownsSender?.(event)) return;
    if (displayOverlays?.showAction(cue)) return;
    agentControl.showAction(cue);
  });
  ipcMain.on("keybindings:set", (event, payload) => {
    if (!contextForSender(event)) return;
    keybindings.set(payload);
  });
  ipcMain.on("native:control", (event, data) => {
    if (!contextForSender(event) && !liveControlBar?.ownsSender?.(event)) return;
    if (displayOverlays?.showControl(data)) return;
    agentControl.showControl(data);
  });
  ipcMain.on("agent-control:ready", (event) => {
    if (displayOverlays?.markReady(event) || agentControl.markReady(event)) return;
    // The same overlay page over a web page the Agent operates.
    const owner = actionCueOwner(event);
    if (!owner) return;
    owner.record.actionCueReady = true;
    sendPendingCue(owner.record);
  });
  ipcMain.handle("history:list", (event, options) => {
    if (!contextForSender(event)) return [];
    try {
      return listHistory(browsingHistoryFile(), options || {});
    } catch (_error) {
      return [];
    }
  });
  ipcMain.handle("history:delete", (event, url, visitedAt) => {
    if (!contextForSender(event)) return false;
    try {
      return deleteHistoryEntry(browsingHistoryFile(), url, visitedAt);
    } catch (_error) {
      return false;
    }
  });
  ipcMain.handle("history:clear", (event) => {
    if (!contextForSender(event)) return false;
    try {
      return clearHistory(browsingHistoryFile());
    } catch (_error) {
      return false;
    }
  });
  ipcMain.handle("downloads:list", (event, options) => {
    if (!contextForSender(event)) return [];
    ensureDownloadsLoaded();
    const query = String(options?.query || "").trim().toLowerCase();
    return [...downloads.values()]
      .filter((entry) => !query || entry.filename.toLowerCase().includes(query)
        || entry.url.toLowerCase().includes(query))
      .sort((a, b) => b.startedAt - a.startedAt)
      .map(publicDownloadEntry);
  });
  ipcMain.handle("downloads:open", async (event, id) => {
    if (!contextForSender(event)) return false;
    const entry = downloadEntry(String(id || ""));
    if (!entry || entry.state !== "completed" || !allowedDownloadPath(entry.path, true)) return false;
    return (await shell.openPath(entry.path)) === "";
  });
  ipcMain.handle("downloads:show", (event, id) => {
    if (!contextForSender(event)) return false;
    const entry = downloadEntry(String(id || ""));
    if (!entry || !allowedDownloadPath(entry.path, true)) return false;
    shell.showItemInFolder(entry.path);
    return true;
  });
  ipcMain.handle("downloads:cancel", (event, id) => {
    if (!contextForSender(event)) return false;
    const item = activeDownloads.get(String(id || ""));
    if (!item) return false;
    item.cancel();
    return true;
  });
  ipcMain.handle("downloads:clear", (event) => {
    if (!contextForSender(event)) return false;
    ensureDownloadsLoaded();
    const prior = new Map(downloads);
    for (const [id, entry] of downloads) {
      if (!activeDownloads.has(id)) downloads.delete(id);
    }
    try {
      saveDownloads();
    } catch (_error) {
      downloads.clear();
      for (const [id, entry] of prior) downloads.set(id, entry);
      return false;
    }
    broadcastDownload(null);
    return true;
  });

  ipcMain.handle("browser-import:list-sources", (event) => {
    if (!contextForSender(event)) return [];
    try {
      return browserProfileImport().listBrowserSources();
    } catch (_error) {
      return [];
    }
  });
  ipcMain.handle("browser-import:run", (event, request) => {
    const ctx = contextForSender(event);
    if (!ctx) return { ok: false, error: "unauthorized" };
    const requestId = request?.requestId;
    if (
      typeof requestId !== "string"
      || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(requestId)
    ) {
      return { ok: false, error: "invalid_request" };
    }
    if (activeBrowserImport) {
      return { ok: false, error: "import_busy" };
    }
    const task = {
      requestId,
      ownerId: ctx.id,
      ownerSender: event.sender,
      controller: new AbortController(),
      promise: null,
    };
    activeBrowserImport = task;
    task.promise = (async () => {
      try {
        const result = await browserProfileImport().runBrowserImport(request || {}, {
          targetSession: session.fromPartition("persist:webtabs"),
          signal: task.controller.signal,
        });
        const historyMerge = result.history.length
          ? importHistoryEntries(browsingHistoryFile(), result.history)
          : {
              imported: 0,
              total: listHistory(browsingHistoryFile(), { limit: 5000 }).length,
            };
        return {
          ok: true,
          source: result.source,
          history: historyMerge,
          bookmarks: result.bookmarks,
          cookies: result.cookies,
          failed: result.failed,
        };
      } catch (error) {
        return { ok: false, error: error?.code || "import_failed" };
      } finally {
        if (activeBrowserImport === task) activeBrowserImport = null;
      }
    })();
    return task.promise;
  });
  ipcMain.handle("browser-import:cancel", (event, requestId) => {
    const ctx = contextForSender(event);
    if (
      !ctx
      || !activeBrowserImport
      || activeBrowserImport.ownerId !== ctx.id
      || activeBrowserImport.ownerSender !== event.sender
      || activeBrowserImport.requestId !== requestId
      || activeBrowserImport.controller.signal.aborted
    ) {
      return false;
    }
    activeBrowserImport.controller.abort();
    return true;
  });
  ipcMain.handle("browser-data:clear", async (event, options) => {
    try {
      if (!contextForSender(event)) return { ok: false };
      const request = options && typeof options === "object" ? options : {};
      if (request.history) clearHistory(browsingHistoryFile());
      if (request.cookies) {
        await session.fromPartition("persist:webtabs").clearStorageData({ storages: ["cookies"] });
        webTabPermissionDecisions?.clear();
      }
      return { ok: true };
    } catch (_error) {
      return { ok: false };
    }
  });

  // One native terminal resource, shared by manual views and Agent bindings.
  // The existing guarded IPC dispatcher continues to enforce UI verification.
  const terminalResourceIpc = require("./main/terminal/terminal-resource-ipc");
  const { createTerminalShells } = require("./main/terminal/terminal-shells");
  const { createTerminalHistory, DIRECTORY_NAME: TERMINAL_HISTORY } = require("./main/terminal/terminal-history");
  terminalResourceIpc.registerTerminalResourceIpc({
    ipcMain, app, contextForSender, origin: UI_ORIGIN,
    getOwnerToken: async () => ownerAuthTokenFromStartUrl(await resolveWorkerStartUrl()),
    spawn: (...args) => require("node-pty").spawn(...args),
    platform: process.platform, env: process.env, fileSystem: fs,
    kill: (pid, signal) => process.kill(pid, signal),
    listProcesses: () => terminalResourceIpc.listProcessTable(execFile),
    windowsKill: killWindowsProcessTree, waitForPid: waitForTerminalPid,
    shells: createTerminalShells({ directory: app.getPath("userData") }),
    history: createTerminalHistory({
      directory: path.join(app.getPath("userData"), TERMINAL_HISTORY),
      cipher: require("./main/terminal/terminal-text-cipher").createTextCipher({
        storage: process.platform === "win32" ? require("electron").safeStorage : null,
      }),
    }),
    timers: { setTimeout, clearTimeout, setInterval, clearInterval },
  });

  ipcMain.on("desktop:open-external", (event, url) => {
    if (!contextForSender(event)) return;
    try {
      const u = new URL(url);
      if (u.protocol === "http:" || u.protocol === "https:") shell.openExternal(url);
    } catch (_err) {
      /* invalid url, ignore */
    }
  });
  ipcMain.handle("worker:restart", restartSilentWorker);
  ipcMain.handle("system-access:relaunch", async (event) => {
    if (!contextForSender(event)) return false;
    try {
      await embeddedWindows?.releaseAll?.();
    } catch (_error) {
      /* best effort release before stopping worker / app.exit(0) */
    }
    invalidateWorkerStartUrlCache();
    if (shellContext?.stopWorker) {
      await shellContext.stopWorker().catch(() => {});
    } else if (process.platform === "darwin") {
      spawnWorker("restart");
    }
    app.releaseSingleInstanceLock?.();
    app.relaunch(shellContext?.relaunchOptions?.());
    app.exit(0);
    return true;
  });
  // Renderer closed its last tab → close its window. macOS keeps the app
  // alive with no windows (see window-all-closed), so this never quits.
  ipcMain.on("window:close-self", (event) => {
    if (!contextForSender(event)) return;
    BrowserWindow.fromWebContents(event.sender)?.close();
  });
  // Single-tab drag moves the whole window. The renderer sends absolute cursor
  // deltas from drag start; main repositions its frame. Runs in the main
  // process so it isn't starved by the macOS modal drag loop the way a
  // renderer's own frame math would be — and it never fights app-region.
  ipcMain.on("window:move-by", (event, dx, dy) => {
    if (!contextForSender(event)) return;
    const win = BrowserWindow.fromWebContents(event.sender);
    if (!win || win.isDestroyed()) return;
    const [x, y] = win.getPosition();
    win.setPosition(Math.round(x + dx), Math.round(y + dy));
  });
  // A snapshot of one region of this window's own page, given in CSS pixels.
  // Only a window's main page may ask, and only for itself. It is a small
  // JPEG for the window overview.
  ipcMain.handle("window:capture-region", async (event, rect) => {
    const ctx = contextForSender(event);
    if (!ctx || event.sender !== ctx.win.webContents) return null;
    const values = [rect?.x, rect?.y, rect?.width, rect?.height];
    if (!values.every((value) => Number.isFinite(value)) || rect.width < 1 || rect.height < 1) return null;
    const zoom = event.sender.getZoomFactor() || 1;
    try {
      const image = await event.sender.capturePage({
        x: Math.round(rect.x * zoom),
        y: Math.round(rect.y * zoom),
        width: Math.round(rect.width * zoom),
        height: Math.round(rect.height * zoom),
      });
      if (!image || image.isEmpty()) return null;
      const width = Math.min(image.getSize().width, 720);
      return `data:image/jpeg;base64,${image.resize({ width, quality: "good" }).toJPEG(82).toString("base64")}`;
    } catch (_error) {
      return null;
    }
  });
}

function registerTabTransferIpc() {
  // Asynchronous: the page minted the token and already started its drag.
  // A refused prepare cancels that drag (bridge-transfer.ts handleTransferRejected).
  ipcMain.on("tab-transfer:prepare", (event, token, payload) => {
    const ctx = contextForSender(event);
    if (ctx && tabTransfers.prepare(ctx, payload, token)) return;
    try {
      if (typeof token === "string" && !event.sender.isDestroyed?.()) {
        event.sender.send("tab-transfer:rejected", { token, reason: "invalid" });
      }
    } catch (_error) { /* the page is gone */ }
  });
  ipcMain.handle("tab-transfer:inspect", (event, token) => {
    const ctx = contextForSender(event);
    return ctx ? tabTransfers.inspect(ctx, token) : null;
  });
  ipcMain.handle("tab-transfer:accept", (event, token, placement) => {
    const ctx = contextForSender(event);
    return ctx ? tabTransfers.accept(ctx, token, placement) : null;
  });
  ipcMain.handle("tab-transfer:reject", (event, token, reason, duplicateId) => {
    const ctx = contextForSender(event);
    return ctx ? tabTransfers.reject(ctx, token, reason, duplicateId) : null;
  });
  ipcMain.handle("tab-transfer:status", (event, token) => {
    const ctx = contextForSender(event);
    return ctx ? tabTransfers.status(ctx, token) : null;
  });
  ipcMain.handle("tab-transfer:journal-opened", (event, token, role) => {
    const ctx = contextForSender(event);
    return !!ctx && tabTransfers.journalOpened(ctx, token, role);
  });
  ipcMain.handle(
    "tab-transfer:journal-finalized",
    (event, token, role, ownerWindowId) => {
      const ctx = contextForSender(event);
      return !!ctx && tabTransfers.journalFinalized(
        ctx,
        token,
        role,
        ownerWindowId || ctx.id,
      );
    },
  );
  ipcMain.handle("tab-transfer:destination-ready", (event, token, ok) => {
    const ctx = contextForSender(event);
    return !!ctx && tabTransfers.destinationReady(ctx, token, ok);
  });
  ipcMain.handle("tab-transfer:source-removed", (event, token, result) => {
    const ctx = contextForSender(event);
    return !!ctx && tabTransfers.sourceRemoved(ctx, token, result);
  });
  ipcMain.handle("tab-transfer:destination-undone", (event, token, ok) => {
    const ctx = contextForSender(event);
    return !!ctx && tabTransfers.destinationUndone(ctx, token, ok);
  });
  ipcMain.handle("tab-transfer:cancel", (event, token) => {
    setTransferHoverTarget(null); // drag ended — clear any hover highlight
    const ctx = contextForSender(event);
    return !!ctx && tabTransfers.cancel(ctx, token);
  });
  ipcMain.handle("tab-transfer:detach", (event, token, small) => {
    setTransferHoverTarget(null); // detached into a new window — clear highlight
    const ctx = contextForSender(event);
    return ctx ? tabTransfers.detach(ctx, token, { small: small === true }) : null;
  });
  // Hand a prepared tab to the main window, which is opened when it is closed.
  ipcMain.handle("tab-transfer:deliver-main", async (event, token) => {
    const ctx = contextForSender(event);
    if (!ctx || ctx.id === "main" || !quickEntry) return false;
    const target = await Promise.resolve(ensureMainWindow()).catch(() => null);
    return quickEntry.deliver(target?.win, "tab-transfer:stage-incoming", { token });
  });
  ipcMain.handle("tab-transfer:claim-pending", (event, windowId) => {
    const ctx = contextForSender(event);
    return ctx ? tabTransfers.claimPending(ctx, windowId) : null;
  });
  ipcMain.handle("tab-transfer:pending-terminal", (event, windowId) => {
    const ctx = contextForSender(event);
    return ctx ? tabTransfers.pendingTerminal(ctx, windowId) : [];
  });
  // Pointer-driven cross-window drop: read-only hit test for another
  // OpenProgram window under the current cursor position.
  ipcMain.handle("tab-transfer:window-at-cursor", (event) => {
    const ctx = contextForSender(event);
    if (!ctx) return null;
    const { screen } = require("electron");
    const point = screen.getCursorScreenPoint();
    // Resolve the hover target, then push enter/leave cues from this same poll
    // (the renderer already calls this each frame during a detaching drag).
    const hits = [];
    for (const candidate of windows.values()) {
      if (candidate === ctx) continue;
      if (candidate.win.isDestroyed() || !candidate.win.isVisible()) continue;
      // An early tear-off window is visible and sits right under the
      // cursor by construction — it must never be reported as a drop
      // target, or the release would "deliver" the tab back into it.
      if (candidate.pendingTransferToken) continue;
      const bounds = candidate.win.getBounds();
      // Merge targets only the TOP TAB STRIP, not the whole window. Dropping a
      // tab anywhere in the content area must NOT merge (that felt far too
      // eager). The strip band is the traffic-light row height — a tab dropped
      // below it is not a merge.
      const STRIP_BAND_PX = 52;
      if (
        point.x >= bounds.x && point.x < bounds.x + bounds.width
        && point.y >= bounds.y && point.y < bounds.y + STRIP_BAND_PX
      ) {
        hits.push(candidate);
      }
    }
    // Overlapping windows: the topmost window under the cursor wins, never map
    // order (which could pick an occluded window behind the one the user sees).
    // Electron exposes no true global z-order, so approximate: an actually
    // focused window is on top; otherwise the most-recently-focused one
    // (lastFocusedWindowId) is; ties fall back to map order deterministically.
    const rank = (c) =>
      c.win.isFocused() ? 2 : c.id === lastFocusedWindowId ? 1 : 0;
    const hit = hits.reduce(
      (best, c) => (best === null || rank(c) > rank(best) ? c : best),
      null,
    );
    setTransferHoverTarget(hit ? hit.id : null);
    return hit ? hit.id : null;
  });
  // Hand a prepared token to another live window so its renderer stages
  // the incoming transfer (the pointer path has no DOM drop event there).
  ipcMain.handle("tab-transfer:deliver", (event, token, windowId) => {
    const ctx = contextForSender(event);
    const target = windows.get(windowId);
    setTransferHoverTarget(null); // drop committed — never leave a window lit
    if (!ctx || !target || target.win.isDestroyed()) return false;
    target.win.webContents.send("tab-transfer:stage-incoming", { token });
    return true;
  });
}

// --------------------------------------------------------------------- menu

// With sealed versions there is always a way back, even when the backend is
// broken: the shell's recovery page needs nothing from it.
function goBackMenuItem() {
  return { label: text("Go back to a previous version", "回到之前的版本"), click: () => void shellContext.openRecovery("menu") };
}

/** Update menu entries while a downloaded version waits. */
function restartToUpdateItems() {
  if (!menuReadyVersion) return [];
  const restartLabel = text(`Restart to Update to ${menuReadyVersion}`, `重启以更新到 ${menuReadyVersion}`);
  if (menuScheduledInstall) {
    return [
      {
        label: text(`Cancel Scheduled Update to ${menuReadyVersion}`, `取消更新到 ${menuReadyVersion} 的计划`),
        click: () => { void desktopUpdates?.cancelScheduledInstall(); },
      },
      {
        label: menuRequiresRestart ? restartLabel : text(`Update to ${menuReadyVersion} Now`, `立即更新到 ${menuReadyVersion}`),
        click: () => { void desktopUpdates?.install().catch(() => {}); },
      },
    ];
  }
  return [{
    label: menuRequiresRestart ? restartLabel : text(`Update to ${menuReadyVersion}`, `更新到 ${menuReadyVersion}`),
    click: () => { void desktopUpdates?.install().catch(() => {}); },
  }];
}

function applicationMenu(settingsItem) {
  return {
    label: INSTANCE.name,
    submenu: [
      { role: "about", label: text(`About ${INSTANCE.name}`, `关于 ${INSTANCE.name}`) },
      ...(shellContext?.openRecovery ? [goBackMenuItem()] : []),
      ...restartToUpdateItems(),
      { type: "separator" },
      settingsItem,
      { type: "separator" },
      { role: "services" },
      { type: "separator" },
      { role: "hide", label: text(`Hide ${INSTANCE.name}`, `隐藏 ${INSTANCE.name}`) },
      { role: "hideOthers" },
      { role: "unhide" },
      { type: "separator" },
      { role: "quit", label: text(`Quit ${INSTANCE.name}`, `退出 ${INSTANCE.name}`) },
    ],
  };
}

function applyWindowZoom(ctx, action) {
  return zoomWindow(ctx, action, {
    platform: process.platform,
    getChrome: () => currentChrome,
    applyChrome: applyNativeTitleBarChrome,
  });
}

function buildMenu() {
  const isMac = process.platform === "darwin";
  const send = (channel) => () => {
    const ctx = focusedContext();
    if (ctx) ctx.win.webContents.send(channel);
  };
  // New chat and tab switching reach the app as an `op-tab-shortcut` DOM
  // event (handled by the center tab strip). As menu accelerators they work
  // while a native web page has keyboard focus too.
  const shortcut = (detail) => () => {
    const ctx = focusedContext();
    if (!ctx || ctx.win.isDestroyed()) return;
    const script = `window.dispatchEvent(new CustomEvent("op-tab-shortcut", { detail: ${JSON.stringify(detail)} }))`;
    ctx.win.webContents.executeJavaScript(script).catch(() => {});
  };
  // The person's keys (main/keybindings.js); an action switched off has none.
  const keys = (id) => keybindings.accelerator(id);
  const selectTabItems = Array.from({ length: 9 }, (_, i) => ({
    label: i === 8 ? text("Last Tab", "最后一个标签页") : text(`Tab ${i + 1}`, `标签页 ${i + 1}`),
    accelerator: keys(i === 8 ? "tabs.selectLast" : `tabs.select${i + 1}`),
    click: shortcut({ action: "select-tab", index: i + 1 }),
  }));
  const settingsItem = { label: isMac ? text("Settings…", "设置…") : text("Settings", "设置"), accelerator: keys("app.openSettings"), click: shortcut({ action: "open-settings" }) };
  const template = [
    ...(isMac ? [applicationMenu(settingsItem)] : []),
    {
      label: text("File", "文件"),
      submenu: [
        { label: text("New Chat", "新对话"), accelerator: keys("app.newChat"), click: shortcut({ action: "new-chat" }) },
        { label: text("Quick Entry", "快捷悬浮输入"), accelerator: keys("app.quickEntry"), click: () => { void quickEntry?.toggle(); } },
        { label: text("New Tab", "新标签页"), accelerator: keys("tabs.new"), click: send("menu:new-tab") },
        // Close Tab goes to the renderer; window close is Cmd+Shift+W.
        { label: text("Close Tab", "关闭标签页"), accelerator: keys("tabs.close"), click: send("menu:close-tab") },
        {
          label: text("Reopen Closed Tab or Window", "重新打开关闭的标签页或窗口"),
          accelerator: keys("tabs.reopen"),
          // The page compares its last closed tab with the last closed window. Without a window (macOS) there is no page to ask.
          click: () => {
            if (appWindows().length) shortcut({ action: "reopen-tab" })();
            else void reopenClosedWindow().then((reopened) => reopened || ensureMainWindow());
          },
        },
        { label: text("Move Conversation to a Small Window or Back", "将对话移至小窗口或移回"), accelerator: keys("tabs.smallWindow"), click: shortcut({ action: "small-window" }) },
        { type: "separator" },
        { role: "close", accelerator: "Shift+CmdOrCtrl+W" },
        // Windows and Linux have no application menu: Settings sits here.
        ...(!isMac ? [{ type: "separator" }, settingsItem, ...restartToUpdateItems()] : []),
        ...(!isMac && shellContext?.openRecovery ? [{ type: "separator" }, goBackMenuItem()] : []),
      ],
    },
    { role: "editMenu" },
    {
      // The View menu's reload roles would reload the App window and drop
      // every web view; the renderer reloads the active page instead.
      label: text("View", "显示"),
      submenu: [
        // The sidebar's list shows only the unread chats, and all again.
        { label: text("Unread Chats", "未读对话"), accelerator: keys("app.toggleActivity"), click: shortcut({ action: "toggle-activity" }) },
        { type: "separator" },
        ...(appInterface ? [...appInterface.menuItems({ accelerator: keys }), { type: "separator" }] : []),
        { label: text("Reload", "重新加载"), accelerator: keys("app.reload"), click: send("menu:reload") },
        { label: text("Force Reload", "忽略缓存重新加载"), accelerator: keys("app.forceReload"), click: send("menu:force-reload") },
        { role: "toggleDevTools" },
        { type: "separator" },
        { label: text("Actual Size", "实际大小"), accelerator: "CmdOrCtrl+0", click: () => applyWindowZoom(focusedContext(), "reset") },
        { label: text("Zoom In", "放大"), accelerator: "CmdOrCtrl+Plus", click: () => applyWindowZoom(focusedContext(), "in") },
        { label: text("Zoom In", "放大"), accelerator: "CmdOrCtrl+=", visible: false, acceleratorWorksWhenHidden: true, click: () => applyWindowZoom(focusedContext(), "in") },
        { label: text("Zoom Out", "缩小"), accelerator: "CmdOrCtrl+-", click: () => applyWindowZoom(focusedContext(), "out") },
        { type: "separator" },
        { role: "togglefullscreen" },
      ],
    },
    {
      label: text("Tab", "标签页"),
      submenu: [
        { label: text("Next Tab", "下一个标签页"), accelerator: keys("tabs.next"), click: shortcut({ action: "next-tab" }) },
        { label: text("Previous Tab", "上一个标签页"), accelerator: keys("tabs.previous"), click: shortcut({ action: "previous-tab" }) },
        { type: "separator" },
        ...selectTabItems,
      ],
    },
    { role: "windowMenu" },
  ];
  const { menuInLanguage } = require("./main/menu-language");
  Menu.setApplicationMenu(Menu.buildFromTemplate(menuInLanguage(template, isMac)));
}

// --------------------------------------------------------------------- boot

/** Place a window under the cursor (Chrome drops a torn-off window where
 *  you released it).
 *
 *  `clamp` decides whether the result is confined to the display work area.
 *  It must be true for the INITIAL hidden placement (a window that boots
 *  half off-screen is a bug), and false for every follow frame during the
 *  drag: clamping per frame makes a window dragged toward a screen edge
 *  slide ALONG that edge instead of tracking the cursor. Chrome lets a
 *  dragged window hang off the edge, so we do too — the cursor itself is on
 *  a real display, which keeps the window on a sane one. */
function centerHiddenWindowOnCursor(win, { clamp = true } = {}) {
  if (!win || win.isDestroyed()) return;
  const { screen } = require("electron");
  const point = screen.getCursorScreenPoint();
  const area = screen.getDisplayNearestPoint(point).workArea;
  const { width, height } = win.getBounds();
  // Cursor sits over the grabbed tab, so anchor the window's title strip
  // just under the pointer — the held tab stays under the cursor and the
  // (now modestly-sized) window body opens below, on-screen.
  const rawX = point.x - width / 2;
  const rawY = point.y - 20;
  const x = Math.round(
    clamp
      ? Math.min(Math.max(rawX, area.x), area.x + area.width - width)
      : rawX,
  );
  const y = Math.round(
    clamp
      ? Math.min(Math.max(rawY, area.y), area.y + area.height - height)
      : rawY,
  );
  win.setBounds({ x, y, width, height });
}

/** Show a detached window without the instant pop: start transparent, then
 *  ease opacity to 1 over ~140ms. setOpacity is a no-op on some Linux WMs,
 *  in which case this degrades to today's plain show(). */
function showWindowSmoothly(win) {
  if (!win || win.isDestroyed()) return;
  let reduceMotion = false;
  try {
    reduceMotion = require("electron").nativeTheme.prefersReducedMotion === true;
  } catch {
    /* older Electron without the flag — keep the fade */
  }
  // setOpacity is unreliable on Linux WMs; fall back to a plain show there.
  if (process.platform === "linux" || reduceMotion) {
    win.show();
    return;
  }
  win.setOpacity(0);
  win.show();
  const duration = 140;
  const start = Date.now();
  const step = () => {
    if (win.isDestroyed()) return;
    const t = Math.min((Date.now() - start) / duration, 1);
    win.setOpacity(t);
    if (t < 1) setTimeout(step, 16);
  };
  step();
}

// Launch / dock-click / second-instance share one in-flight main-window
// create. See docs/reference/design/ui/desktop/window-lifecycle.html.
const ensureMainWindow = createMainWindowGate({
  windows,
  createWindow,
});
registerReopenIpc({ ipcMain, windows, recovery: selfUpdateReopen, origin: UI_ORIGIN });
registerUiVerificationIpc({ ipcMain, windows, app, origin: UI_ORIGIN,
  request: selfUpdateReopen.requestVerification, guard: uiVerificationGuard,
  sealedVersion: () => shellContext });

async function createWindow(options = {}) {
  const state = loadWindowState();
  const windowId = options.windowId || "main";
  // A torn-off window is positioned at the drop point (centerHiddenWindowOnCursor
  // in detachUnlatched), so it must NOT inherit the parent's saved (often
  // full-screen) bounds — a 1440×851 window anchored at the cursor spills
  // off-screen and reads as "nothing appeared". Give detached windows a
  // modest, movable size. They stay ephemeral: closing one must not overwrite
  // the main window's persisted chrome / normal bounds.
  const detached = options.detached === true;
  const revealOnReady = !detached && options.show !== false;
  const restored = { ...browserWindowOptionsForPlan(state, { detached }), ...options.size };
  const win = new BrowserWindow({
    ...restored,
    // Main stays hidden until chrome is applied and the first frame is
    // painted. Instant show + maximize() is the macOS grow-from-frame
    // animation. Tear-offs still pass show:false and fade in themselves.
    show: detached ? options.show !== false : false,
    backgroundColor: currentChrome.bg,
    ...browserWindowChromeOptions(process.platform, currentChrome),
    webPreferences: {
      preload: path.join(__dirname, "main", "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      additionalArguments: [`--openprogram-window-id=${windowId}`, systemAppearance.systemDarkArgument(nativeTheme)],
    },
  });
  if (windowId === "main") startupTiming.mark("window-created");
  applyNativeTitleBarChrome(win, process.platform, currentChrome);
  win.webContents.on("did-finish-load", () => {
    applyNativeTitleBarChrome(win, process.platform, currentChrome);
  });
  win.on("leave-full-screen", () => {
    applyNativeTitleBarChrome(win, process.platform, currentChrome);
  });
  if (!detached) {
    attachWindowStatePersistence(win, {
      filePath: stateFile(),
      getDisplays: currentDisplays,
    });
    // On Windows, calling win.maximize() while show:false reveals a blank
    // unpainted frame immediately; defer maximize/fullscreen until reveal.
    if (process.platform !== "win32" || !revealOnReady) {
      applyRestoredChrome(win, state);
    } else if (state.isMaximized && state.displayWorkArea && typeof win.setBounds === "function") {
      win.setBounds(state.displayWorkArea);
    }
  }
  const ctx = makeWindowContext(windowId, win);
  ctx.openSession = options.openSession || null;
  ctx.madeAt = Date.now();
  win.webContents.on("zoom-changed", (_event, direction) => {
    applyWindowZoom(ctx, direction === "in" ? "in" : "out");
  });
  let firstLoadDone = false;
  let initialLoadStallTimer = null;
  let readyToShowFallbackTimer = null;
  const clearInitialLoadStallTimer = () => {
    if (initialLoadStallTimer !== null && typeof clearTimeout === "function") {
      clearTimeout(initialLoadStallTimer);
      initialLoadStallTimer = null;
    }
  };
  const clearReadyToShowFallback = () => {
    if (readyToShowFallbackTimer !== null && typeof clearTimeout === "function") {
      clearTimeout(readyToShowFallbackTimer);
      readyToShowFallbackTimer = null;
    }
  };
  const revealWindow = () => {
    clearReadyToShowFallback();
    if (ctx.readyToShow) return;
    if (windowId === "main") startupTiming.mark("first-frame");
    ctx.readyToShow = true;
    if (revealOnReady && !win.isDestroyed()) {
      if (process.platform === "win32" && !detached) applyRestoredChrome(win, state);
      win.show?.();
    }
  };
  if (windowId === "main") {
    // The wait page counts for the shell, but the application itself may
    // first load from a recovery probe. Give it one timed retry per window.
    ctx.watchInitialPage = (url) => {
      if (isErrorPageUrl(url) || typeof setTimeout !== "function") return;
      clearInitialLoadStallTimer();
      initialLoadStallTimer = setTimeout(() => {
        initialLoadStallTimer = null;
        ctx.watchInitialPage = null;
        if (win.isDestroyed()) return;
        try {
          win.webContents.stop?.();
        } catch {
          /* ignore stop errors */
        }
        invalidateWorkerStartUrlCache();
        startWindowRecovery(ctx);
      }, 12_000);
      initialLoadStallTimer.unref?.();
    };
    win.webContents.on("dom-ready", () => {
      if (initialLoadStallTimer === null || isErrorPageUrl(win.webContents.getURL())) return;
      ctx.watchInitialPage = null;
      clearInitialLoadStallTimer();
    });
    win.webContents.once("did-finish-load", () => {
      firstLoadDone = true;
      startupTiming.mark("first-load");
      if (typeof firstWindowLoaded === "function") firstWindowLoaded();
      if (!ctx.readyToShow && typeof setTimeout === "function") {
        readyToShowFallbackTimer = setTimeout(revealWindow, 1500);
        readyToShowFallbackTimer.unref?.();
      }
    });
  }
  windows.set(windowId, ctx);
  contextsByBrowserWindowId.set(win.id, ctx);
  if (windowId !== "main") {
    recordSessionWindowsSoon();
    for (const change of ["move", "resize", "closed"]) win.on(change, recordSessionWindowsSoon);
  }
  win.on("focus", () => { lastFocusedWindowId = ctx.id; });
  // The main-menu overlay is anchored to the ⋮ button; a window blur or
  // resize invalidates its position — dismiss it. (Its own view blur
  // handles outside clicks inside the window.)
  win.on("blur", () => closeMainMenu(ctx));
  win.on("resize", () => closeMainMenu(ctx));
  win.on("close", (event) => {
    // Windows embedded in the page go back to the desktop before it closes.
    if (embeddedWindows && embeddedWindows.windowClosing(ctx, event, () => {
      if (appQuitting) app.quit();
      else if (!win.isDestroyed()) win.close();
    })) return;
    if (tabTransfers.windowClosing(ctx, event)) return;
    // Its place, for opening it again; a window its last tab moved out of is done.
    ctx.closedBounds = tabTransfers.closesWindow(ctx.id) ? null : win.getNormalBounds?.() || null;
  });
  win.on("closed", () => {
    clearInitialLoadStallTimer();
    clearReadyToShowFallback();
    if (windowId === "main" && !firstLoadDone && typeof firstWindowLoaded === "function") {
      firstWindowLoaded();
    }
    cleanupWindowContext(ctx);
    if (ctx.closedBounds && !appQuitting) closedWindows().record(ctx.id, ctx.closedBounds);
  });
  // Tear-offs may be revealed mid-drag before the commit path would
  // have shown them. Main also waits here so the first visible frame
  // is already maximized, not a small rect zooming from the top-left.
  ctx.readyToShow = false;
  win.once("ready-to-show", revealWindow);
  // External links from the app itself (not web tabs) open in the system browser.
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (uiVerificationGuard.blocked(win.webContents)) return { action: "deny" };
    try {
      const u = new URL(url);
      if (u.protocol === "http:" || u.protocol === "https:") shell.openExternal(url);
    } catch (_e) {
      /* ignore */
    }
    return { action: "deny" };
  });
  // The app renderer must never leave the local UI origin: the preload
  // bridge is exposed to whatever document runs there. Remote links
  // (docs footer, message content) go to the system browser instead.
  win.webContents.on("will-navigate", (e, url) => {
    if (uiVerificationGuard.blocked(win.webContents)) { e.preventDefault(); return; }
    try {
      const dest = new URL(url);
      if (dest.origin === UI_ORIGIN) return;
      e.preventDefault();
      if (dest.protocol === "http:" || dest.protocol === "https:")
        shell.openExternal(url);
    } catch (_e) {
      e.preventDefault();
    }
  });
  win.webContents.on(
    "did-fail-load",
    (_event, errorCode, _description, _url, isMainFrame) => {
      if (errorCode === -3 || isMainFrame === false) return;
      clearInitialLoadStallTimer();
      if (typeof invalidateWorkerStartUrlCache === "function") invalidateWorkerStartUrlCache();
      startWindowRecovery(ctx);
    },
  );
  // Renderer reload (Cmd+R) resets the renderer's view bookkeeping —
  // orphaned WebContentsViews would leak until quit. Start clean.
  win.webContents.on("did-navigate", (_event, url) => {
    // The real UI is back: the picture it stood in for is done with.
    if (windowId === "main" && updateSnapshot && !isErrorPageUrl(url)) forgetUpdateSnapshot();
    clearOwnedViews(ctx);
    selfUpdateReopen.observeNavigation(ctx, url);
  });
  win.webContents.on("did-navigate-in-page", (_event, url, isMainFrame) => {
    if (isMainFrame) selfUpdateReopen.observeNavigation(ctx, url);
  });
  const rawStartUrl = await selfUpdateReopen.resolveStartUrl(ctx, await resolveStartUrl());
  if (win.isDestroyed()) return ctx;
  const startUrl = typeof applyPendingOpenSession === "function"
    ? applyPendingOpenSession(ctx, rawStartUrl)
    : rawStartUrl;
  if (windowId === "main") startupTiming.mark("start-url");
  ctx.watchInitialPage?.(startUrl);
  void win.loadURL(startUrl).catch(() => {});
  if (isErrorPageUrl(startUrl)) {
    startWindowRecovery(ctx, false);
  }
  return ctx;
}

// Electron renders file:// files but leaves directories blank. Serve a
// Chrome-style listing for directories; everything else passes through.
function registerFileDirectoryListing() {
  const { protocol, session, net } = require("electron");
  const url = require("url");
  const { directoryListingHtml } = require("./main/files/directory-listing");
  const passthrough = (request) =>
    net.fetch(request.url, { bypassCustomProtocolHandlers: true });
  const formatSize = (bytes) => {
    if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${bytes} B`;
  };
  // webtab 的 BrowserView 走 persist:webtabs 分区，默认 session 的
  // protocol.handle 对它不生效——必须在该分区的 session 上注册。
  // 默认 session 也注册一份，覆盖将来不带分区的视图。
  // Asynchronous: a large folder or a network drive never stalls the App.
  const handler = async (request) => {
    try {
      const dirPath = url.fileURLToPath(request.url);
      if (!(await fs.promises.stat(dirPath)).isDirectory()) return passthrough(request);
      const entries = await fs.promises.readdir(dirPath, { withFileTypes: true });
      const byName = (a, b) => a.name.localeCompare(b.name);
      // ponytail: hidden files listed in place, sorted with the rest
      const dirs = entries.filter((e) => e.isDirectory()).sort(byName);
      const files = entries.filter((e) => !e.isDirectory()).sort(byName);
      const sizes = new Map(await Promise.all(files.map(async (entry) => {
        try {
          return [entry, formatSize((await fs.promises.stat(path.join(dirPath, entry.name))).size)];
        } catch (_e) {
          return [entry, ""]; /* unreadable entry — show without size */
        }
      })));
      const listingHtml = directoryListingHtml(
        dirPath,
        [...dirs, ...files].map((entry) => ({
          name: entry.name, isDirectory: entry.isDirectory(), size: sizes.get(entry) || "",
        })),
        themeChrome.directoryListingCss(currentChrome),
      );
      return new Response(listingHtml, {
        headers: { "content-type": "text/html; charset=utf-8" },
      });
    } catch (_e) {
      return passthrough(request);
    }
  };
  protocol.handle("file", handler);
  session.fromPartition("persist:webtabs").protocol.handle("file", handler);
}

// Torn-off windows open at quit come back on the next launch, with their
// tabs (each window's tabs persist under its id in the renderer).
const sessionWindowsFile = () => path.join(app.getPath("userData"), sessionWindows.FILE_NAME);
let sessionWindowsWaiting = []; // of the last run, not opened again yet
let sessionWindowsTimer = null;

function recordSessionWindows() {
  clearTimeout(sessionWindowsTimer);
  sessionWindowsTimer = null;
  try {
    sessionWindows.recordOpenWindows(sessionWindowsFile(), [
      ...[...windows.values()]
        .filter((ctx) => ctx.id !== "main" && !ctx.pendingTransferToken && !ctx.win.isDestroyed())
        // A minimized window's own bounds are off the screen.
        .map((ctx) => ({ windowId: ctx.id, bounds: ctx.win.getNormalBounds?.() || ctx.win.getBounds() })),
      ...sessionWindowsWaiting,
    ]);
  } catch (error) {
    console.error(`[desktop] could not record open windows: ${error.message}`);
  }
}

/** Windows ends the App at sign-out and shutdown without `before-quit`, as a crash does, so the list is also
 *  written while the App runs: a few seconds after a window opened, moved or closed. The wait keeps a window
 *  the App crashes on at once out of the next start. */
function recordSessionWindowsSoon() {
  if (appQuitting || sessionWindowsTimer) return;
  sessionWindowsTimer = setTimeout(recordSessionWindows, 5000);
  sessionWindowsTimer.unref?.();
}

app.on("before-quit", () => {
  appQuitting = true;
  // Browsing history is written asynchronously; what is pending goes now.
  flushHistorySync();
  recordSessionWindows();
});

function boundsOnScreen(bounds) {
  return !!bounds && currentDisplays().some(({ workArea: area }) =>
    Math.min(bounds.x + bounds.width, area.x + area.width) - Math.max(bounds.x, area.x) >= 100
    && Math.min(bounds.y + bounds.height, area.y + area.height) - Math.max(bounds.y, area.y) >= 100);
}

let sessionWindowsReopened = null;
const sessionWindowsDone = new Promise((resolve) => { sessionWindowsReopened = resolve; });

async function reopenSessionWindows() {
  sessionWindowsWaiting = sessionWindows.takeOpenWindows(sessionWindowsFile());
  while (sessionWindowsWaiting.length) {
    const [entry] = sessionWindowsWaiting;
    if (!windows.has(entry.windowId)) await reopenWindow(entry, { focus: false });
    sessionWindowsWaiting = sessionWindowsWaiting.slice(1);
  }
  sessionWindowsReopened();
}

/** Open a window again under its id, which brings its tabs back; false when that failed. */
async function reopenWindow(entry, { focus }) {
  try {
    const ctx = entry.windowId === "main" ? await ensureMainWindow() : await createWindow({
      windowId: entry.windowId, detached: true, show: false,
      size: isSmallWindow(entry.windowId) ? smallWindowOptions() : undefined,
    });
    // The main window keeps its own place (window-state.js).
    if (entry.windowId !== "main") {
      if (boundsOnScreen(entry.bounds)) ctx.win.setBounds(entry.bounds);
      const reveal = () => {
        if (ctx.win.isDestroyed()) return;
        if (focus) focusExistingWindow(ctx.win); else ctx.win.showInactive();
      };
      if (ctx.readyToShow) reveal(); else ctx.win.once("ready-to-show", reveal);
    }
    return true;
  } catch (error) {
    console.error(`[desktop] could not reopen window ${entry.windowId}: ${error.message}`);
    // It keeps its tabs and drafts, and "Reopen Closed Tab or Window" tries it again.
    closedWindows().record(entry.windowId, entry.bounds);
    return false;
  }
}

let closedWindowList = null;
const closedWindows = () => closedWindowList ??= createClosedWindows({
  filePath: path.join(app.getPath("userData"), CLOSED_WINDOWS_NAME),
});

/** Open the window closed last, unless something newer than `newerThan` was; false when there is none. */
async function reopenClosedWindow(newerThan = 0) {
  const entry = closedWindows().take({ newerThan, isOpen: (id) => windows.has(id) });
  return entry ? reopenWindow(entry, { focus: true }) : false;
}

/** Place a new small window beside the window it comes from and keep it above others. */
function setUpSmallWindow(ctx, beside) {
  const others = [...windows.keys()].filter((id) => id !== ctx.id && isSmallWindow(id)).length;
  placeSmallWindow(ctx.win, { screen: require("electron").screen, beside, others });
  windowPins?.pin(ctx.win, ctx.id);
}

/** Show a conversation no tab of the asking window has: in the small window that has it, else in a new one. */
async function openSmallWindow(source, sessionId, holders, onlyOpen = false) {
  if (typeof sessionId !== "string" || !OPEN_SESSION_ID.test(sessionId)) return false;
  const holder = (Array.isArray(holders) ? holders : [])
    .map((id) => (isSmallWindow(id) ? windows.get(id) : null)).find((ctx) => ctx && !ctx.win.isDestroyed());
  if (holder) {
    focusExistingWindow(holder.win);
    return true;
  }
  if (onlyOpen) return false;
  // Until its page has saved its tabs, `holders` does not name the window made for it a moment ago.
  const made = [...windows.values()].find((ctx) => isSmallWindow(ctx.id) && ctx.openSession === sessionId
    && Date.now() - ctx.madeAt < 15_000 && !ctx.win.isDestroyed());
  if (made) {
    focusExistingWindow(made.win);
    return true;
  }
  const ctx = await createWindow({
    windowId: newSmallWindowId(), detached: true, show: false, size: smallWindowOptions(), openSession: sessionId,
  });
  setUpSmallWindow(ctx, source.win);
  const reveal = () => focusExistingWindow(ctx.win);
  if (ctx.readyToShow) reveal(); else ctx.win.once("ready-to-show", reveal);
  return true;
}

function registerSmallWindowIpc() {
  ipcMain.handle("window:open-small", (event, sessionId, holders, onlyOpen) => {
    const ctx = contextForSender(event);
    return ctx ? openSmallWindow(ctx, sessionId, holders, onlyOpen === true) : false;
  });
  ipcMain.handle("window:reopen-closed", (event, newerThan) =>
    contextForSender(event) ? reopenClosedWindow(Number(newerThan) || 0) : false);
  // The windows whose tabs are still wanted; the main window's page removes what is kept for any other.
  ipcMain.handle("window:known-ids", async (event) => {
    if (contextForSender(event)?.id !== "main") return null;
    await sessionWindowsDone;
    const known = [...windows.keys(), ...closedWindows().ids()];
    windowPins?.keep(known);
    return known;
  });
}

let webTabPermissionDecisions = null;

// The window a web tab's WebContents is shown in (a WebContentsView child).
function windowForWebContents(contents) {
  return BrowserWindow.getAllWindows().find((win) =>
    !win.isDestroyed() && win.contentView.children.some((view) => view.webContents === contents),
  ) || BrowserWindow.getFocusedWindow() || null;
}

function webTabWatched(contents) {
  const win = BrowserWindow.getAllWindows().find((candidate) =>
    !candidate.isDestroyed() && candidate.contentView.children.some((view) => view.webContents === contents));
  const view = win?.contentView.children.find((child) => child.webContents === contents);
  return Boolean(win && view && win.isFocused() && view.getVisible?.() !== false);
}

// Web tabs present themselves as the Chromium they are and ask before a site
// uses a device (main/web-views/webtab-client-hints.js, webtab-permissions.js).
function registerWebTabIdentity() {
  const webTabs = session.fromPartition("persist:webtabs");
  registerClientHints(webTabs, () => readClientHints(webTabs));
  webTabPermissionDecisions = webTabPermissions.registerWebTabPermissions(webTabs, {
    filePath: path.join(app.getPath("userData"), webTabPermissions.FILE_NAME),
    ask: async ({ origin, purpose, webContents }) => {
      const options = {
        type: "question",
        message: text(`${new URL(origin).host} wants to ${purpose}`, `${new URL(origin).host} 想要${purpose}`),
        detail: origin,
        buttons: [text("Allow", "允许"), text("Block", "阻止")],
        defaultId: 1,
        cancelId: 1,
        noLink: true,
      };
      const parent = webContents ? windowForWebContents(webContents) : null;
      // A page the user is not looking at (an Agent's, or one in a window
      // behind another application) is not answered for them, and its
      // question does not come in front of what they are doing.
      if (webContents && !webTabWatched(webContents)) return null;
      const result = parent
        ? await dialog.showMessageBox(parent, options)
        : await dialog.showMessageBox(options);
      return result.response === 0;
    },
  });
}

let deferredServicesInitialized = false;
function initDeferredDesktopServices() {
  if (deferredServicesInitialized) return;
  deferredServicesInitialized = true;
  const ownsPage = (event) => Boolean(contextForSender(event));
  require("./main/windows/pointer-follow").createPointerFollow({
    ipcMain, screen: require("electron").screen, spawn: require("node:child_process").spawn, ownsPage,
  });
  webTabRecorder = require("./main/web-views/webtab-recorder").createWebTabRecorder({
    views: () => [...windows.values()].flatMap((ctx) => [...ctx.views.values()]),
    ownerOf,
    postJson: (...args) => postWorkerJson(...args),
  });
  require("./main/windows/recording-bar").createRecordingBar({
    BrowserWindow, ipcMain, path, screen: require("electron").screen,
    uiOrigin: overlayUiOrigin, ownsPage, pages: webTabRecorder,
  });
  const stopLiveControlSession = async () => {
    try {
      const token = ownerAuthTokenFromStartUrl(await resolveWorkerStartUrl());
      const target = new URL("/api/live-control/stop", START_URL);
      const mod = target.protocol === "https:" ? https : http;
      await new Promise((resolve) => {
        const req = mod.request(target, {
          method: "POST",
          timeout: 3000,
          headers: {
            "Content-Type": "application/json",
            "Content-Length": 2,
            Origin: START_URL,
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          },
        }, (res) => { res.resume(); resolve(); });
        req.on("timeout", () => { req.destroy(); resolve(); });
        req.on("error", () => resolve());
        req.end("{}");
      });
    } catch (_error) { /* best effort */ }
  };
  if (process.platform === "win32") {
    displayOverlays = require("./main/worker/display-overlays").createDisplayOverlays({
      BrowserWindow, nativeTheme, screen: require("electron").screen, overlayUiOrigin, path, setTimeout, clearTimeout,
    });
  }
  if (process.platform === "darwin" || process.platform === "win32") {
    liveControlBar = require("./main/windows/live-control-bar").createLiveControlBar({
      BrowserWindow, ipcMain, path, screen: require("electron").screen,
      uiOrigin: overlayUiOrigin, ownsPage,
      app, globalShortcut: require("electron").globalShortcut,
      onCloseSession: () => {
        // The page that would report the end is the one that closes.
        displayOverlays?.closeAll();
        return stopLiveControlSession();
      },
      onChange: () => workerTray?.render?.(),
      onShortcutRefused: (accelerator) => {
        if (!Notification.isSupported()) return;
        new Notification({ title: "OpenProgram", body: text(
          `Another program uses ${accelerator}. Choose another Live Control shortcut in Settings → Keyboard shortcuts.`,
          `${accelerator} 已被其他程序占用，请在 设置 → 快捷键 里为实时控制换一个。`),
        }).show();
      },
      ensureMainWindow: () => ensureMainWindow(),
      deliver: (...message) => quickEntry.deliver(...message),
      targetWindow: () => focusedContext()?.win
        || [...windows.values()].find((ctx) => !ctx.win.isDestroyed())?.win || null,
    });
  }
  const requestScreenPermission = async () => {
    try {
      const token = ownerAuthTokenFromStartUrl(await resolveWorkerStartUrl());
      const target = new URL("/api/system/access/guide", START_URL);
      const mod = target.protocol === "https:" ? https : http;
      const body = JSON.stringify({ capabilities: ["screen_recording"] });
      await new Promise((resolve) => {
        const req = mod.request(target, {
          method: "POST",
          timeout: 4000,
          headers: {
            "Content-Type": "application/json",
            "Content-Length": Buffer.byteLength(body),
            Origin: START_URL,
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          },
        }, (res) => { res.resume(); resolve(); });
        req.on("timeout", () => { req.destroy(); resolve(); });
        req.on("error", () => resolve());
        req.end(body);
      });
    } catch (_error) { /* best effort */ }
  };
  const workerJson = async (route, timeoutMs = 4000) => {
    const token = ownerAuthTokenFromStartUrl(await resolveWorkerStartUrl());
    return readLocalJson(new URL(route, START_URL).toString(), token ? { Authorization: `Bearer ${token}` } : {}, timeoutMs);
  };
  /** POST to the Worker; its JSON answer, or null when it does not answer with one. */
  const postWorkerJson = async (route, payload, { signal } = {}) => {
    const token = ownerAuthTokenFromStartUrl(await resolveWorkerStartUrl());
    const target = new URL(route, START_URL);
    const mod = target.protocol === "https:" ? https : http;
    const body = JSON.stringify(payload);
    return new Promise((resolve) => {
      const req = mod.request(target, {
        method: "POST",
        timeout: 20_000,
        signal,
        headers: {
          "Content-Type": "application/json",
          "Content-Length": Buffer.byteLength(body),
          Origin: START_URL,
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
      }, (res) => {
        let answer = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => { answer += chunk; });
        res.on("error", () => resolve(null));
        res.on("end", () => {
          try { resolve(res.statusCode === 200 ? JSON.parse(answer) : null); } catch (_error) { resolve(null); }
        });
      });
      req.on("timeout", () => req.destroy(new Error("timeout")));
      req.on("error", () => resolve(null));
      req.end(body);
    });
  };
  screenshots = require("./main/windows/screenshot").createScreenshot({
    app, BrowserWindow, Menu, ipcMain, clipboard, dialog, path, fs,
    globalShortcut: require("electron").globalShortcut,
    desktopCapturer: require("electron").desktopCapturer,
    screen: require("electron").screen,
    nativeImage: require("electron").nativeImage,
    systemPreferences,
    requestScreenPermission,
    uiOrigin: overlayUiOrigin,
    ownsPage,
    fetchJson: workerJson,
    // The App window the user was last in gets a screenshot sent to its conversation.
    targetWindow: () => focusedContext()?.win
      || [...windows.values()].find((ctx) => !ctx.win.isDestroyed())?.win || null,
  });
  quickEntry = require("./main/windows/quick-entry").createQuickEntry({
    app,
    BrowserWindow,
    ipcMain,
    globalShortcut: require("electron").globalShortcut,
    screen: require("electron").screen,
    desktopCapturer: require("electron").desktopCapturer,
    fetchJson: workerJson,
    path,
    uiOrigin: overlayUiOrigin,
    ownsPage,
    targetWindow: pageWindow,
    ensureMainWindow: () => ensureMainWindow(),
  });
  /** A notification of the system; `page` is the settings page a click on it opens. */
  const systemNotice = (body, page) => {
    if (!Notification.isSupported()) return;
    const notice = new Notification({ title: "OpenProgram", body });
    if (page) notice.on("click", () => { void openSettingsPage(page); });
    notice.show();
  };
  dictation = require("./main/windows/dictation").createDictation({
    app, BrowserWindow, ipcMain, clipboard, path,
    globalShortcut: require("electron").globalShortcut,
    screen: require("electron").screen,
    uiOrigin: overlayUiOrigin,
    fetchJson: workerJson,
    postJson: postWorkerJson,
    openSettings: openSettingsPage,
    notify: systemNotice,
  });
  const selectionBar = require("./main/windows/selection-toolbar");
  selectionToolbar = selectionBar.createSelectionToolbar({
    app, BrowserWindow, ipcMain, clipboard, path,
    globalShortcut: require("electron").globalShortcut,
    screen: require("electron").screen,
    uiOrigin: overlayUiOrigin,
    settings: selectionBar.createSettings({ filePath: path.join(app.getPath("userData"), selectionBar.FILE_NAME) }),
    ownsPage,
    fetchJson: workerJson,
    postJson: postWorkerJson,
    rewrite: (target) => dictation.rewrite(target),
    ask: (context) => quickEntry.open(context),
    openSettings: openSettingsPage,
    notify: systemNotice,
    // The App's last window can have closed while the toolbar was open; off macOS the App then quits.
    onHidden: () => { if (process.platform !== "darwin") closeHiddenWindows(BrowserWindow, appWindows); },
    onChange: (settings) => {
      workerTray?.render?.();
      for (const win of appWindows()) win.webContents.send("selection-toolbar:changed", settings);
    },
  });
  registerSystemShortcuts(keybindings, { screenshots, quickEntry, dictation, selectionToolbar, liveControl: liveControlBar });
  // A changed shortcut rebuilds the menu and moves the system-wide keys.
  keybindings.onChange(() => {
    buildMenu();
    registerSystemShortcuts(keybindings, { screenshots, quickEntry, dictation, selectionToolbar, liveControl: liveControlBar });
    workerTray?.render?.();
  });
  embeddedWindows = require("./main/windows/embedded-windows").createEmbeddedWindows({
    ipcMain, desktopCapturer: require("electron").desktopCapturer, screen: require("electron").screen,
    systemPreferences, requestScreenPermission,
    contextForSender, platform: process.platform, pid: process.pid, setTimeout, clearTimeout,
  });
  require("./main/windows/pane-recording").createPaneRecording({
    ipcMain, session: session.defaultSession, fs, path, homeDir: app.getPath("home"),
    uiOrigin: UI_ORIGIN,
    // Only a window's own page records, never an overlay or an embedded site.
    ownsPage: (event) => {
      const ctx = contextForSender(event);
      return Boolean(ctx && event.sender === ctx.win.webContents);
    },
    // Allow capturing the main frame of a web tab owned by the requesting window.
    resolveWebTabFrame: (event, tabId) => {
      const ctx = contextForSender(event);
      const record = recordFor(ctx, tabId);
      const wc = record?.view?.webContents;
      if (!wc || wc.isDestroyed?.() || !wc.mainFrame || wc.mainFrame.isDestroyed?.()) return null;
      return wc.mainFrame;
    },
  });
  // The development App moves with each deploy, never by release updates.
  if (!INSTANCE.development) {
    initializeDesktopUpdates();
    void desktopUpdates.removeOldPackages();
  }
  registerProtocolClient(app, {
    scheme: protocolSchemeForInstance(INSTANCE),
    isPackaged: Boolean(app.isPackaged),
  });
  buildMenu();
  createBackgroundTray();
}

const registerMainWindow = () => registerSingleMainWindow({
  app,
  BrowserWindow,
  ensureMainWindow,
  afterFirstWindow: async () => {
    initDeferredDesktopServices();
    void openPaths.start().catch(() => {});
    void chatLinks.start().catch(() => {});
    void refreshExplorerMenu?.();
    await reopenSessionWindows();
  },
  recoverErroredWindows,
  appWindows,
  fullWindows,
  onSecondInstance: (argv) => {
    const sid = parseOpenSessionArg(argv);
    if (sid) openSessionInMainWindow(sid);
    else chatLinks.add(argv);
    openPaths.add(argv);
  },
  singleInstance: !trialSandbox.inTrial(),
  async onReady() {
    startupTiming.mark("app-ready");
    resolveStartupChrome();
    registerFileDirectoryListing();
    const webTabUserAgent = useBrowserUserAgent(session.fromPartition("persist:webtabs"));
    // Before any tab loads, so a restored tab does not meet its old challenge.
    await forgetClearanceOnChange(session.fromPartition("persist:webtabs"),
      path.join(app.getPath("userData"), "webtab-user-agent.json"), webTabUserAgent).catch(() => 0);
    registerWebTabIdentity();
    require("./main/web-views/office-caches").keepOfficeCachesSmall({
      app, session: session.defaultSession, webContents: require("electron").webContents,
    });
    session.fromPartition("persist:webtabs").registerPreloadScript({ type: "frame", id: "webtab-pinch", filePath: path.join(__dirname, "main", "web-views", "webtab-preload.js") });
    session.fromPartition("persist:webtabs").registerPreloadScript({ type: "frame", id: "webtab-recorder", filePath: path.join(__dirname, "main", "web-views", "webtab-recorder-preload.js") });
    registerDownloads(undefined, { deferLoad: true });
    registerWebTabIpc();
    registerTabTransferIpc();
    registerSmallWindowIpc();
    registerOwnerAuthIpc();
    const editorFiles = require("./main/files/open-in-editor");
    const editors = editorFiles.createEditorService({
      fs, path, platform: process.platform, env: process.env, home: app.getPath("home"), spawn, execFile,
      prefsPath: path.join(app.getPath("userData"), editorFiles.PREFS_FILE),
    });
    editorFiles.registerEditorIpc({
      ipcMain, contextForSender, service: editors,
      pickProgram: async (win) => {
        const windows = process.platform === "win32";
        const { canceled, filePaths } = await dialog.showOpenDialog(win, {
          properties: ["openFile"],
          defaultPath: windows ? process.env.ProgramFiles : process.platform === "darwin" ? "/Applications" : "/usr/bin",
          filters: windows ? [{ name: text("Programs", "程序"), extensions: ["exe"] }] : [],
        });
        return canceled ? null : filePaths[0] || null;
      },
    });
    require("./main/files/open-default").registerOpenFileIpc({
      ipcMain, shell, fs, path, platform: process.platform, contextForSender, openText: editors.openText,
    });
    registerUpdateIpc();
    registerAttentionIpc();
    registerAppShell();
    registerNativeTitleBarIpc({ ipcMain, BrowserWindow, platform: process.platform, getChrome: () => currentChrome });
    registerWindowZoomIpc({
      ipcMain,
      BrowserWindow,
      platform: process.platform,
      getChrome: () => currentChrome,
      applyChrome: applyNativeTitleBarChrome,
    });
    ipcMain.on("theme:trace", (event, payload) => {
      // Only the app document can write diagnostics, not embedded websites.
      if (!appDocumentWindow(event)) return;
      themeChrome.recordThemeEvent(app.getPath("userData"), payload);
    });
    ipcMain.on("theme:set-chrome", (event, payload) => {
      // Only a verified main-window App document can mutate native window chrome
      // or persist theme preferences, never an embedded webtab or subframe.
      if (!appDocumentWindow(event)) return;
      applyWindowChrome(payload || {});
    });
    // Pages get the value at creation (main/windows/system-appearance.js);
    // a reloaded page confirms it here without blocking.
    ipcMain.handle("theme:system-dark", () => systemPrefersDark());
    try {
      let announcedDark = systemPrefersDark();
      require("electron").nativeTheme.on("updated", () => {
        const dark = systemPrefersDark();
        if (dark === announcedDark) return;
        announcedDark = dark;
        // Windows, menus and overlays each resolve "auto" themselves.
        for (const contents of require("electron").webContents.getAllWebContents()) {
          try {
            if (!contents.isDestroyed()) contents.send("theme:system-changed", dark);
          } catch (_error) {
            /* A page being torn down reads the value on its next load. */
          }
        }
        const resolved = resolveStartupChrome("native-system");
        applyWindowChrome({
          theme: resolved.theme,
          style: resolved.style,
          mode: resolved.mode,
          accentColor: resolved.accentColor,
        });
      });
    } catch {
      /* nativeTheme.updated is best-effort */
    }
    startupTiming.mark("services-ready");
  },
});

// The worker in the menu bar or notification area (main/worker/worker-tray.js).
// "Stop background" stops the worker the way switching versions does, then
// quits, because the App's windows would otherwise start it again.
let workerTray = null;
let appLanguage = null;
let appInterface = null;
let refreshExplorerMenu = null;
let windowPins = null;

/** The App's language, its taskbar button, and the pin and sign-in switches. */
function registerAppShell() {
  const language = require("./main/app-language");
  appLanguage = language.createAppLanguage({
    filePath: path.join(app.getPath("userData"), language.FILE_NAME),
    systemLocale: app.getLocale?.() || "",
  });
  appLanguage.onChange(() => { buildMenu(); workerTray?.render?.(); });
  ipcMain.on("app:language", (event, next) => {
    if (appDocumentWindow(event)) appLanguage.set(next);
  });
  const interfaceView = require("./main/app-interface");
  appInterface = interfaceView.createAppInterface({
    filePath: path.join(app.getPath("userData"), interfaceView.FILE_NAME),
    pages: () => [focusedContext()?.win, ...appWindows()].filter(Boolean).map((win) => win.webContents),
  });
  appInterface.onChange(() => { buildMenu(); workerTray?.render?.(); });
  ipcMain.on("interface:state", (event, state) => {
    if (appDocumentWindow(event)) appInterface.told(state, event.sender);
  });
  // The View menu was built before its two check boxes were known.
  buildMenu();
  taskbar = require("./main/windows/taskbar").createTaskbar({
    nativeImage: require("electron").nativeImage, appWindows,
  });
  if (taskbar) app.on("browser-window-created", (_event, win) => taskbar.adopt(win));
  const explorer = require("./main/windows/explorer-menu");
  const explorerMenu = explorer.createExplorerMenu({
    offered: process.platform === "win32" && app.isPackaged && !INSTANCE.development && !trialSandbox.inTrial(),
    settingPath: path.join(app.getPath("userData"), explorer.FILE_NAME),
  });
  appLanguage.onChange(() => { void explorerMenu.refresh(); });
  refreshExplorerMenu = explorerMenu.refresh;
  const windowShell = require("./main/windows/window-shell");
  windowPins = windowShell.createWindowPins({ filePath: path.join(app.getPath("userData"), windowShell.PINS_NAME) });
  windowShell.registerWindowShellIpc({
    ipcMain, app, appDocumentWindow, development: INSTANCE.development, explorerMenu,
    windowId: (win) => contextsByBrowserWindowId.get(win.id)?.id || null,
    pins: windowPins,
  });
}

function showMainWindow() {
  const ctx = windows.get("main");
  // One still loading shows itself with its first frame.
  if (ctx?.readyToShow) focusExistingWindow(ctx.win);
  else void ensureMainWindow();
}

function createBackgroundTray() {
  if (workerTray) return;
  const electron = require("electron");
  workerTray = require("./main/worker/worker-tray").createWorkerTray({
    Tray: electron.Tray,
    Menu,
    nativeImage: electron.nativeImage,
    nativeTheme: electron.nativeTheme,
    iconRoot: path.join(__dirname, "main", "worker", "tray"),
    probe: async () => ({ running: await probe(HEALTH_URL, 1000) }),
    open: showMainWindow,
    screenshot: () => { void screenshots?.start(); },
    screenshotAccelerator: () => keybindings.accelerator("app.screenshot"),
    selectionToolbar: selectionToolbar && {
      enabled: () => selectionToolbar.settings().enabled,
      set: (enabled) => selectionToolbar.set({ enabled }),
    },
    interfaceItems: () => appInterface?.menuItems({ accelerator: (id) => keybindings.accelerator(id) }) || [],
    liveControl: liveControlBar ? () => { void liveControlBar.startOrStop().catch(() => {}); } : undefined,
    liveControlOn: () => Boolean(liveControlBar?.isOpen()),
    liveControlAccelerator: () => keybindings.accelerator("app.liveControl"),
    stop: async () => {
      invalidateWorkerStartUrlCache();
      if (shellContext) await shellContext.stopWorker();
      else spawnWorker("stop");
      app.quit();
    },
  });
}

let firstWindowLoaded = null;
let started = null;

/**
 * The contract with the shell loader. Resolves when this main process is ready
 * and the first window has loaded a page, even if that page is the wait page.
 */
function start(context = null) {
  if (started) return started;
  shellContext = context;
  if (trialSandbox.inTrial() && !trialSandbox.chromiumCanStart()) {
    // Before app ready, so Chromium never meets the sandbox that would stop it.
    console.error("this trial's sandbox refuses Chromium's helper service, so this code loaded without a window");
    started = Promise.resolve();
    return started;
  }
  started = new Promise((resolve) => { firstWindowLoaded = resolve; });
  registerMainWindow();
  return started;
}

startupTiming.mark("main-loaded");
if (typeof module !== "undefined") module.exports = { start };
if (!globalThis.__OPENPROGRAM_SHELL_LOADER__) void start();

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
