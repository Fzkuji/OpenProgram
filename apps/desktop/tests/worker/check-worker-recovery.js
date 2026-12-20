const assert = require("node:assert/strict");
const {
  UNRESPONSIVE_AFTER_MS,
  createRecoveryState,
  createRecoveryCoordinator,
  recordWorkerCommandExit,
  startRecoveryCycle,
  beginRecoveryProbe,
  finishRecoveryProbe,
  workerVersionAction,
} = require("../../main/worker/worker-recovery-state");

const state = createRecoveryState();
const coordinator = createRecoveryCoordinator();
startRecoveryCycle(state);
assert.equal(beginRecoveryProbe(state, 0), true);
assert.equal(beginRecoveryProbe(state, 0), false, "overlapping probes must be skipped");
assert.equal(finishRecoveryProbe(state, coordinator, false, false, 0), "spawn");

assert.equal(beginRecoveryProbe(state, 3_000), true);
assert.equal(
  finishRecoveryProbe(state, coordinator, false, false, 3_000),
  null,
  "a recovery cycle must spawn the worker at most once",
);

recordWorkerCommandExit(coordinator, "start", 1);
assert.equal(beginRecoveryProbe(state, 6_000), true);
assert.equal(
  finishRecoveryProbe(state, coordinator, false, false, 6_000),
  null,
  "a rejected start must allow a grace period for a busy worker",
);
assert.equal(beginRecoveryProbe(state, 9_000), true);
assert.equal(
  finishRecoveryProbe(state, coordinator, false, false, 9_000),
  "restart",
  "a live but unresponsive worker is restarted after four failed probes",
);
assert.equal(coordinator.restartIssued, true);
assert.equal(beginRecoveryProbe(state, 12_000), true);
assert.equal(
  finishRecoveryProbe(state, coordinator, true, true, 12_000),
  "load",
);
assert.equal(coordinator.startRejected, false);
assert.equal(coordinator.unreachableProbes, 0);

startRecoveryCycle(state);
assert.equal(beginRecoveryProbe(state, 15_000), true);
assert.equal(
  finishRecoveryProbe(state, coordinator, true, false, 15_000),
  null,
  "a reachable worker without an authenticated URL must keep waiting",
);

assert.equal(beginRecoveryProbe(state, 18_000), true);
assert.equal(finishRecoveryProbe(state, coordinator, true, true, 18_000), "load");
assert.equal(state.active, false);
assert.equal(beginRecoveryProbe(state, 18_000), false);

startRecoveryCycle(state);
assert.equal(
  beginRecoveryProbe(state, 18_000),
  false,
  "a failed recovered navigation must wait before probing again",
);
assert.equal(beginRecoveryProbe(state, 21_000), true);
assert.equal(
  finishRecoveryProbe(state, coordinator, false, false, 21_000),
  "spawn",
  "a new recovery cycle may start the worker once",
);

const firstWindow = createRecoveryState();
const secondWindow = createRecoveryState();
const sharedCoordinator = createRecoveryCoordinator();
startRecoveryCycle(firstWindow);
startRecoveryCycle(secondWindow);
assert.equal(beginRecoveryProbe(firstWindow, 0), true);
assert.equal(beginRecoveryProbe(secondWindow, 0), true);
assert.deepEqual(
  [
    finishRecoveryProbe(firstWindow, sharedCoordinator, false, false, 0),
    finishRecoveryProbe(secondWindow, sharedCoordinator, false, false, 0),
  ],
  ["spawn", null],
  "two windows in the same backend outage must spawn the worker once",
);

const failedRestartState = createRecoveryState();
const failedRestartCoordinator = createRecoveryCoordinator();
startRecoveryCycle(failedRestartState);
const failedActions = [];
for (let i = 0; i < 20; i += 1) {
  assert.equal(beginRecoveryProbe(failedRestartState, i * 3_000), true);
  const action = finishRecoveryProbe(
    failedRestartState, failedRestartCoordinator, false, false, i * 3_000,
  );
  if (action) {
    failedActions.push(action);
    recordWorkerCommandExit(failedRestartCoordinator, action === "spawn" ? "start" : "restart", 1);
  }
}
assert.deepEqual(
  failedActions, ["spawn", "restart"],
  "a failed restart must not repeatedly kill a worker waiting for system access",
);
assert.equal(beginRecoveryProbe(failedRestartState, 60_000), true);
assert.equal(
  finishRecoveryProbe(failedRestartState, failedRestartCoordinator, true, true, 60_000), "load",
  "health checks must recover the page after the worker becomes available",
);
assert.equal(failedRestartCoordinator.restartIssued, false);
startRecoveryCycle(failedRestartState);
assert.equal(beginRecoveryProbe(failedRestartState, 63_000), true);
assert.equal(
  finishRecoveryProbe(failedRestartState, failedRestartCoordinator, false, false, 63_000), "spawn",
  "verified recovery resets the allowance for a later outage",
);

// While an installer holds the App install lock the backend is down on
// purpose: the App neither starts nor restarts a worker, and the outage
// clock restarts once the installer is gone.
const installState = createRecoveryState();
const installCoordinator = createRecoveryCoordinator();
startRecoveryCycle(installState);
for (let i = 0; i < 30; i += 1) {
  assert.equal(beginRecoveryProbe(installState, i * 1_000), true);
  assert.equal(
    finishRecoveryProbe(installState, installCoordinator, false, false, i * 1_000, 1_000, true),
    "installing",
    "no worker is started while the App is being installed",
  );
}
assert.equal(installCoordinator.workerSpawned, false);
assert.equal(installCoordinator.unreachableProbes, 0);
assert.equal(beginRecoveryProbe(installState, 30_000), true);
assert.equal(
  finishRecoveryProbe(installState, installCoordinator, false, false, 30_000, 1_000),
  "spawn",
  "once the installer is gone the worker is started as usual",
);
recordWorkerCommandExit(installCoordinator, "start", 1);
// The spawn probe was the first unreachable one; the restart comes once
// UNRESPONSIVE_AFTER_MS of one-second probes have failed.
const restartProbe = 30 + UNRESPONSIVE_AFTER_MS / 1_000 - 1;
for (let i = 31; i < restartProbe; i += 1) {
  assert.equal(beginRecoveryProbe(installState, i * 1_000), true);
  assert.equal(
    finishRecoveryProbe(installState, installCoordinator, false, false, i * 1_000, 1_000),
    null,
    `a live worker gets ${UNRESPONSIVE_AFTER_MS / 1_000}s to boot at a 1s cadence (probe ${i})`,
  );
}
assert.equal(beginRecoveryProbe(installState, restartProbe * 1_000), true);
assert.equal(
  finishRecoveryProbe(installState, installCoordinator, false, false, restartProbe * 1_000, 1_000),
  "restart",
  "the restart allowance is a duration, not a probe count",
);
assert.equal(beginRecoveryProbe(installState, (restartProbe + 1) * 1_000), true);
assert.equal(
  finishRecoveryProbe(installState, installCoordinator, true, true, (restartProbe + 1) * 1_000, 1_000, true),
  "load",
  "a reachable worker loads even while the lock is still held",
);

// An App update leaves the old background worker running. The App replaces it
// once, when it can tell the worker is from another version.
{
  const coordinator = createRecoveryCoordinator();
  assert.equal(workerVersionAction(coordinator, null, "1.0.1"), null, "an unknown version proves nothing");
  assert.equal(workerVersionAction(coordinator, "unknown", "1.0.1"), null);
  assert.equal(coordinator.workerVersionChecked, false, "an unknown answer may be asked again");
  assert.equal(workerVersionAction(coordinator, "1.0.0", null), null, "a development App keeps any worker");
  assert.equal(workerVersionAction(coordinator, "1.0.0", "1.0.1"), "restart");
  assert.equal(workerVersionAction(coordinator, "1.0.0", "1.0.1"), null, "one restart per launch, never a loop");

  const matching = createRecoveryCoordinator();
  assert.equal(workerVersionAction(matching, "1.0.1", "1.0.1"), null);
  assert.equal(matching.workerVersionChecked, true);

  const source = require("node:fs").readFileSync(require.resolve("../../main.js"), "utf8");
  assert.match(source, /if \(await restartWorkerFromOtherVersion\(authenticated, probed\.health\)\) return errorPageUrl\(\);/,
    "the first window waits while the other version's worker is replaced");
  assert.match(source, /spawnWorker\("restart"\);\n  return true;/);
  assert.match(source, /probed\.healthy && await workerVersionSettled\(\)/,
    "the old worker's health answer does not count while it is being replaced");
  assert.match(source, /INSTANCE\.development \|\| !app\.isPackaged \|\| process\.env\.OPENPROGRAM_DESKTOP_URL/,
    "development instances and a pointed-at server are left alone");
}

// Production main.js cache invalidation, restart gating, recovery probe safety,
// Windows maximized reveal deferral, and one-shot snapshot consumption.
async function checkMainAuthCacheAndRecovery() {
  const fs = require("node:fs");
  const os = require("node:os");
  const path = require("node:path");
  const vm = require("node:vm");
  const { EventEmitter } = require("node:events");
  const mainSource = fs.readFileSync(require.resolve("../../main.js"), "utf8");

  // 1. Verify resolveWorkerStartUrl, owner-auth:refresh, and runWindowRecoveryProbe in VM.
  const startUrlSection = mainSource.slice(
    mainSource.indexOf("let portHeldBy = null;"),
    mainSource.indexOf("// The worker moved this account's port"),
  );
  const ownerAuthSection = mainSource.slice(
    mainSource.indexOf("function registerOwnerAuthIpc()"),
    mainSource.indexOf("function fetchDiagnosticsWithAuth("),
  );
  const versionRestartSection = mainSource.slice(
    mainSource.indexOf("// While a worker from another version"),
    mainSource.indexOf("let permissionRestartChecked = false;"),
  );
  const recoveryProbeSection = mainSource.slice(
    mainSource.indexOf("async function runWindowRecoveryProbe(ctx)"),
    mainSource.indexOf("function startWindowRecovery(ctx"),
  );

  let currentToken = "old_" + "a".repeat(39);
  let resolveSlowAuth = null;
  let authCallCount = 0;
  let healthState = { healthy: true, listening: true, health: { version: "1.15.3" } };
  let ipcHandler = null;
  let spawnedActions = [];
  let loadedUrls = [];
  let throwOnReopen = false;

  const ctx = vm.createContext({
    URL,
    Date,
    Promise,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    console,
    process: { platform: "win32" },
    HEALTH_URL: "http://127.0.0.1:18100/healthz",
    START_URL: "http://127.0.0.1:18100/chat",
    UI_ORIGIN: "http://127.0.0.1:18100",
    RECOVERY_INTERVAL_MS: 250,
    PORT_HELD_INTERVAL_MS: 5000,
    WEB_PORT_CHOICE: { port: 18100, source: "default" },
    webPort: { portIsFixed: () => false },
    ipcMain: { handle: (_ch, fn) => { ipcHandler = fn; } },
    ownerAuthTokenFromStartUrl: (url) => {
      try {
        const m = /^#token=([A-Za-z0-9_-]{43})$/.exec(new URL(url).hash);
        return m ? m[1] : null;
      } catch {
        return null;
      }
    },
    expectedWorkerVersion: () => "1.15.3",
    runningWorkerVersion: async () => healthState.health?.version || null,
    workerVersionAction,
    recoveryCoordinator: createRecoveryCoordinator(),
    spawnWorker: (action = "start") => {
      spawnedActions.push(action);
    },
    followMovedWebPort: () => false,
    probeLocalHealth: async () => healthState,
    appInstallInProgress: () => false,
    watchManagedRecovery: () => {},
    showWaitPage: () => {},
    isErrorPageUrl: (url) => String(url || "").startsWith("data:text/html"),
    beginRecoveryProbe,
    finishRecoveryProbe,
    startRecoveryCycle,
    applyPendingOpenSession: (_c, url) => url,
    selfUpdateReopen: {
      async resolveStartUrl(_c, url) {
        if (throwOnReopen) throw new Error("reopen failed");
        return url;
      },
    },
    authenticatedStartUrl: async () => {
      authCallCount += 1;
      if (authCallCount === 1) {
        return await new Promise((resolve) => { resolveSlowAuth = resolve; });
      }
      return `http://127.0.0.1:18100/chat#token=${currentToken}`;
    },
  });

  vm.runInContext(
    `${startUrlSection}\n${ownerAuthSection}\n${versionRestartSection}\n${recoveryProbeSection}`,
    ctx,
  );
  ctx.registerOwnerAuthIpc();

  // Case A: in-flight task started BEFORE fresh:true must NOT leak old token or poison cache.
  const staleInFlight = ctx.resolveWorkerStartUrl();
  const nextToken = "new_" + "b".repeat(39);
  currentToken = nextToken;
  const freshResult = await ctx.resolveWorkerStartUrl({ fresh: true });
  assert.equal(freshResult, `http://127.0.0.1:18100/chat#token=${nextToken}`);
  resolveSlowAuth(`http://127.0.0.1:18100/chat#token=${"old_" + "a".repeat(39)}`);
  assert.equal(await staleInFlight, null, "pre-invalidation in-flight task must return null");
  assert.equal(await ctx.resolveWorkerStartUrl(), `http://127.0.0.1:18100/chat#token=${nextToken}`,
    "stale in-flight task must not overwrite newer cached URL");

  // Case B: beginWorkerRestart() blocks owner-auth:refresh & runWindowRecoveryProbe from using dying worker.
  ctx.beginWorkerRestart();
  const refreshDuringRestart = await ipcHandler({
    senderFrame: { url: "http://127.0.0.1:18100/chat" },
  });
  assert.equal(refreshDuringRestart, null, "owner-auth:refresh must return null while worker restart is settling");

  const winState = createRecoveryState();
  startRecoveryCycle(winState);
  const probeWinCtx = {
    id: "main",
    recovery: winState,
    win: {
      isDestroyed: () => false,
      webContents: { getURL: () => "data:text/html,waiting" },
      loadURL: (url) => { loadedUrls.push(url); return Promise.resolve(); },
    },
  };
  await ctx.runWindowRecoveryProbe(probeWinCtx);
  assert.equal(loadedUrls.length, 0, "recovery probe must not load dying worker during restart");
  assert.equal(winState.probeInFlight, false);

  // Finish restart with a rotated token and verify fresh token is loaded.
  const rotatedToken = "rot_" + "c".repeat(39);
  currentToken = rotatedToken;
  ctx.finishWorkerRestart();
  winState.nextProbeAt = 0;
  await ctx.runWindowRecoveryProbe(probeWinCtx);
  assert.deepEqual(loadedUrls, [`http://127.0.0.1:18100/chat#token=${rotatedToken}`]);
  assert.equal(
    await ipcHandler({ senderFrame: { url: "http://127.0.0.1:18100/chat" } }),
    rotatedToken,
  );

  // Case B2: owner-auth:refresh allows the Live Control bar main frame,
  // rejects subframes inside it, and rejects windows owned by neither
  // contextForSender nor liveControlBar.
  const mainFrame = { url: "http://127.0.0.1:18100/chat" };
  const mainSender = { mainFrame, getURL: () => mainFrame.url };
  const barMainFrame = { url: "http://127.0.0.1:18100/menu-overlay/live-control" };
  const barSubFrame = { url: "http://127.0.0.1:18100/menu-overlay/live-control" };
  const barSender = { mainFrame: barMainFrame, getURL: () => barMainFrame.url };
  const unknownMainFrame = { url: "http://127.0.0.1:18100/chat" };
  const unknownSender = { mainFrame: unknownMainFrame, getURL: () => unknownMainFrame.url };
  ctx.contextForSender = (event) => (event?.sender === mainSender ? { id: "main" } : null);
  ctx.liveControlBar = { ownsSender: (event) => event?.sender === barSender };

  assert.equal(
    await ipcHandler({ sender: mainSender, senderFrame: mainFrame }),
    rotatedToken,
    "main window main frame must receive the refreshed owner auth token",
  );
  assert.equal(
    await ipcHandler({ sender: barSender, senderFrame: barMainFrame }),
    rotatedToken,
    "Live Control bar main frame must receive the refreshed owner auth token",
  );
  assert.equal(
    await ipcHandler({ sender: barSender, senderFrame: barSubFrame }),
    null,
    "subframe inside the Live Control bar must not receive the owner auth token",
  );
  assert.equal(
    await ipcHandler({ sender: unknownSender, senderFrame: unknownMainFrame }),
    null,
    "window that is neither a main window nor the Live Control bar must not receive the owner auth token",
  );

  // Case C: exception inside runWindowRecoveryProbe must always reset probeInFlight=false.
  const errState = createRecoveryState();
  startRecoveryCycle(errState);
  throwOnReopen = true;
  await assert.rejects(() => ctx.runWindowRecoveryProbe({
    id: "main",
    recovery: errState,
    win: {
      isDestroyed: () => false,
      webContents: { getURL: () => "data:text/html,waiting" },
      loadURL: () => Promise.resolve(),
    },
  }), /reopen failed/);
  assert.equal(errState.probeInFlight, false, "probeInFlight must reset even when probe throws");

  // 2. Verify Windows maximized reveal is deferred until ready-to-show in createWindow().
  const createWinEntry = mainSource.slice(
    mainSource.indexOf("async function createWindow(options"),
    mainSource.indexOf("// Electron renders file://"),
  );
  class WinMock extends EventEmitter {
    constructor() {
      super();
      this.id = 1;
      this.calls = [];
      this.webContents = Object.assign(new EventEmitter(), {
        setWindowOpenHandler() {},
        getURL: () => "",
        stop() {},
      });
    }
    setBounds(b) { this.calls.push(["setBounds", b]); }
    maximize() { this.calls.push(["maximize"]); }
    show() { this.calls.push(["show"]); }
    loadURL(url) { this.calls.push(["loadURL", url]); return Promise.resolve(); }
    isDestroyed() { return false; }
  }
  const winCalls = [];
  const winCtx = vm.createContext({
    BrowserWindow: WinMock, __dirname, path,
    process: { ...process, platform: "win32" }, URL, setTimeout, clearTimeout,
    loadWindowState: () => ({ isMaximized: true, displayWorkArea: { x: 0, y: 0, width: 1280, height: 800 } }),
    browserWindowOptionsForPlan: () => ({ width: 1000, height: 700 }),
    browserWindowChromeOptions: require("../../main/windows/window-chrome").browserWindowChromeOptions,
    applyNativeTitleBarChrome: () => {},
    attachWindowStatePersistence: () => {},
    applyRestoredChrome: (w, s) => { winCalls.push(["applyRestoredChrome", Boolean(s.isMaximized)]); w.maximize(); },
    stateFile: () => "", currentDisplays: () => [], currentChrome: { bg: "#1e1e20" },
    makeWindowContext: (id, win) => ({ id, win, recovery: createRecoveryState() }),
    windows: new Map(), contextsByBrowserWindowId: new Map(), closeMainMenu: () => {},
    tabTransfers: { windowClosing: () => {} }, cleanupWindowContext: () => {},
    clearOwnedViews: () => {}, startWindowRecovery: () => {},
    invalidateWorkerStartUrlCache: () => {},
    resolveStartUrl: async () => "http://127.0.0.1:18100/chat#token=" + rotatedToken,
    isErrorPageUrl: () => false, UI_ORIGIN: "http://127.0.0.1:18100",
    updateSnapshot: null, forgetUpdateSnapshot: () => {},
    systemAppearance: require("../../main/windows/system-appearance"),
    nativeTheme: { shouldUseDarkColors: true },
    startupTiming: { mark: () => {} },
    firstWindowLoaded: () => {},
    selfUpdateReopen: { resolveStartUrl: async (_c, url) => url, observeNavigation: () => {} },
  });
  vm.runInContext(createWinEntry, winCtx);
  const created = await winCtx.createWindow();
  assert.deepEqual(winCalls, [], "win32 must not maximize a hidden window before ready-to-show");
  created.win.emit("ready-to-show");
  assert.deepEqual(winCalls, [["applyRestoredChrome", true]]);
  created.win.webContents.emit("did-finish-load");
  created.win.emit("closed");

  // 3. Verify readUpdateSnapshot() consumes the snapshot file on first read.
  const snapDir = fs.mkdtempSync(path.join(os.tmpdir(), "op-snap-"));
  try {
    const snapSection = mainSource.slice(
      mainSource.indexOf("const UPDATE_SNAPSHOT_MAX_AGE_MS"),
      mainSource.indexOf("async function captureUpdateSnapshot()"),
    );
    const snapCtx = vm.createContext({
      app: { getPath: () => snapDir },
      fs,
      path,
      Date,
    });
    const snapPath = path.join(snapDir, "update-snapshot.jpg");
    fs.writeFileSync(snapPath, Buffer.from("fakejpeg"));
    vm.runInContext(snapSection, snapCtx);
    const firstSnap = snapCtx.readUpdateSnapshot();
    assert.match(firstSnap, /^data:image\/jpeg;base64,/);
    // Allow async fs.rm callback to finish
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(fs.existsSync(snapPath), false, "snapshot file must be consumed once on read");
  } finally {
    fs.rmSync(snapDir, { recursive: true, force: true });
  }

  // 4. After a switch in which the App goes on, no window is loaded again: the
  // pages change over by themselves, and a new worker is asked for its address.
  const hotStart = mainSource.indexOf("function handleHotSwitch(");
  const hotEnd = mainSource.indexOf("\nfunction ensureDesktopUpdates(", hotStart);
  assert.ok(hotStart !== -1 && hotEnd > hotStart);
  const forgotten = [];
  const hotCtx = vm.createContext({
    invalidateWorkerStartUrlCache: () => { forgotten.push("address"); },
    clearRunningBuildCache: () => { forgotten.push("build"); },
  });
  vm.runInContext(mainSource.slice(hotStart, hotEnd), hotCtx);
  hotCtx.handleHotSwitch();
  assert.deepEqual(forgotten, ["address", "build"]);
}

checkMainAuthCacheAndRecovery().then(() => {
  console.log("worker recovery checks passed");
}).catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
