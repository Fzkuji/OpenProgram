const assert = require("node:assert/strict");
const { HUNG_WORKER_MS } = require("../../main/worker/startup-probe");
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

// A worker whose process is alive is starting or busy and may be running
// turns: it is replaced once, after HUNG_WORKER_MS without an answer.
{
  const MINUTE = 60_000;
  /** Probe every 250 ms from `from` to `to`; returns `time:action` entries. */
  const watch = (outage, from, to, pidAt, windowCount = 1) => {
    while (outage.windows.length < windowCount) {
      const added = createRecoveryState();
      startRecoveryCycle(added);
      outage.windows.push(added);
    }
    const actions = [];
    for (let now = from; now <= to; now += 250) {
      for (const win of outage.windows) {
        assert.equal(beginRecoveryProbe(win, now), true);
        const action = finishRecoveryProbe(win, outage.coordinator, false, false, now, 250, false, pidAt(now));
        if (!action) continue;
        actions.push(`${now}:${action}`);
        // Another worker holds the lock, so the second `worker start` fails.
        if (action === "spawn") recordWorkerCommandExit(outage.coordinator, "start", 1);
      }
    }
    return actions;
  };
  const outageOf = () => ({ windows: [], coordinator: createRecoveryCoordinator() });

  for (const windowCount of [1, 3]) {
    const outage = outageOf();
    assert.deepEqual(watch(outage, 0, MINUTE, () => 4242, windowCount), ["0:spawn"], "alive and silent for 60 s");
    assert.deepEqual(watch(outage, MINUTE + 250, 5 * MINUTE, () => 4242, windowCount), [], "alive and silent for 5 min");
    assert.deepEqual(watch(outage, 5 * MINUTE + 250, 9 * MINUTE, () => 4242, windowCount), [], "alive and silent for 9 min");
    assert.deepEqual(watch(outage, 9 * MINUTE + 250, 25 * MINUTE, () => 4242, windowCount), [`${HUNG_WORKER_MS}:restart`],
      `exactly one restart after 10 min with ${windowCount} window(s)`);
  }

  assert.deepEqual(watch(outageOf(), 0, 30_000, () => null), ["0:spawn", "11750:restart"],
    "with no live process the restart comes after UNRESPONSIVE_AFTER_MS, as before");
  assert.deepEqual(watch(outageOf(), 0, 5 * MINUTE, (now) => (now < 2 * MINUTE ? 4242 : null)), ["0:spawn", "120000:restart"],
    "a worker that dies while silent is replaced at once");
  assert.deepEqual(watch(outageOf(), 0, 16 * MINUTE, (now) => (now < 6 * MINUTE ? 4242 : 4343)), ["0:spawn", "960000:restart"],
    "another process gets its own ten minutes");

  // The computer sleeps, or no window waits for an hour: that is no silence.
  const slept = outageOf();
  assert.deepEqual(watch(slept, 0, 5 * MINUTE, () => 4242), ["0:spawn"]);
  assert.deepEqual(watch(slept, 65 * MINUTE, 74 * MINUTE, () => 4242), [], "an hour without probes does not count");
}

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
    stateDirForEnv: () => "",
    liveWorkerPid: () => null,
    restoreRunning: () => false,
    SILENT_NOTICE_MS: 20_000,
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
        getURL: () => this.url,
        stop: () => this.calls.push(["stop"]),
      });
    }
    setBounds(b) { this.calls.push(["setBounds", b]); }
    maximize() { this.calls.push(["maximize"]); }
    show() { this.calls.push(["show"]); }
    loadURL(url) { this.url = url; this.calls.push(["loadURL", url]); return new Promise(() => {}); }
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

  // The wait page starts the shell. The first application page may still stall.
  throwOnReopen = false;
  const timers = new Map();
  winCtx.setTimeout = (run, ms) => { timers.set(run, ms); return run; };
  winCtx.clearTimeout = (run) => timers.delete(run);
  winCtx.resolveStartUrl = async () => "data:text/html,waiting";
  winCtx.isErrorPageUrl = ctx.isErrorPageUrl;
  winCtx.startWindowRecovery = (item) => startRecoveryCycle(item.recovery);
  let handshakes = 0;
  winCtx.firstWindowLoaded = () => { handshakes += 1; };
  const delayed = async (platform = "win32") => {
    const before = handshakes;
    winCtx.process.platform = platform;
    const main = await winCtx.createWindow();
    main.win.emit("ready-to-show");
    main.win.webContents.emit("dom-ready");
    main.win.webContents.emit("did-finish-load");
    assert.equal(handshakes, before + 1, "an in-place update can finish its handshake on the wait page");
    assert.equal(timers.size, 0, "waiting for a worker consumes no application-page timeout");
    await ctx.runWindowRecoveryProbe(main);
    assert.equal(main.win.url, `http://127.0.0.1:18100/chat#token=${rotatedToken}`);
    assert.deepEqual([...timers.values()], [12_000], "the recovered application page is watched");
    return main;
  };
  const stalled = await delayed();
  const [timeout] = timers.keys();
  timers.delete(timeout);
  timeout();
  assert.equal(stalled.win.calls.filter(([name]) => name === "stop").length, 1);
  assert.equal(stalled.recovery.active, true);
  stalled.recovery.nextProbeAt = 0;
  await ctx.runWindowRecoveryProbe(stalled);
  assert.equal(stalled.recovery.active, false);
  assert.equal(timers.size, 0, "no loop of timed reloads");
  stalled.win.emit("closed");
  for (const platform of ["win32", "darwin"]) {
    const loaded = await delayed(platform);
    loaded.win.webContents.emit("dom-ready");
    assert.equal(timers.size, 0, "do not interrupt an interactive page");
    loaded.win.emit("closed");
  }
  const closed = await delayed();
  closed.win.emit("closed");
  assert.equal(timers.size, 0, "closing cancels the load timeout");
  const failed = await delayed();
  failed.win.webContents.emit("did-fail-load", {}, -2, "failed", failed.win.url, true);
  assert.equal(timers.size, 0, "a failed load has already started recovery");
  failed.win.emit("closed");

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

// Production main.js with a silent worker: the wait page's restart button, the
// recovery page, and a stale lock file at launch.
async function checkSilentWorker() {
  const fs = require("node:fs");
  const os = require("node:os");
  const path = require("node:path");
  const vm = require("node:vm");
  const { EventEmitter } = require("node:events");
  const startupProbe = require("../../main/worker/startup-probe");
  const recoveryState = require("../../main/worker/worker-recovery-state");
  const themeChrome = require("../../main/windows/theme-chrome");
  const mainSource = fs.readFileSync(require.resolve("../../main.js"), "utf8");
  const start = mainSource.indexOf("let managedRestarts = 0;");
  const end = mainSource.indexOf("// ------------------------------------------------------------- window state");
  assert.ok(start !== -1 && end > start);
  const settle = () => new Promise((resolve) => setImmediate(resolve));

  const open = (stateDir) => {
    const app = { now: 0, alive: new Set(), stops: 0, children: [], recoveryPages: 0, stopping: null };
    const chrome = themeChrome.chromeForTheme("beige-light");
    app.ctx = vm.createContext({
      ...startupProbe,
      ...recoveryState,
      liveWorkerPid: (dir) => startupProbe.liveWorkerPid(dir, (pid) => app.alive.has(pid)),
      hasServedWorkerPid: (dir) => startupProbe.hasServedWorkerPid(dir, (pid) => app.alive.has(pid)),
      probeLocalHealth: async () => ({ healthy: false, listening: false, health: null }),
      recoveryCoordinator: recoveryState.createRecoveryCoordinator(),
      Date: { now: () => app.now },
      console: { log: () => {}, error: () => {} },
      process: { platform: "darwin", env: { OPENPROGRAM_STATE_DIR: stateDir } },
      app: { isPackaged: false },
      fs: { openSync: () => 0, closeSync: () => {} },
      webPort: { movedWebPort: () => null, workerPortEnv: () => ({}), portIsFixed: () => false },
      WEB_PORT_CHOICE: {},
      WEB_PORT_FILES: {},
      HEALTH_URL: "",
      RECOVERY_INTERVAL_MS: 250,
      INSTANCE: {},
      themeChrome,
      errorPageUrl: (phase = "waiting") => themeChrome.buildErrorPageUrl(chrome, "", phase, {}),
      isErrorPageUrl: themeChrome.isErrorPageUrl,
      showWaitPage: (item, phase) => { item.url = themeChrome.buildErrorPageUrl(chrome, "", phase, {}); },
      appInstallInProgress: () => false,
      windows: new Map(),
      macosAppBundlePath: () => null,
      shellContext: {
        resolveWorker: () => ({ command: "worker", args: [], env: {}, logFile: "" }),
        stopWorker: () => { app.stops += 1; return new Promise((resolve, reject) => { app.stopping = resolve; app.stopFailed = reject; }); },
        recoveryDue: (ms) => ms >= 120_000,
        openRecovery: () => { app.recoveryPages += 1; },
      },
      spawn: () => {
        const child = Object.assign(new EventEmitter(), { unref() {} });
        app.children.push(child);
        return child;
      },
    });
    vm.runInContext(mainSource.slice(start, end), app.ctx);
    app.win = { recovery: createRecoveryState(), url: "" };
    const mainFrame = { get url() { return app.win.url; } };
    app.sender = { mainFrame, getURL: () => app.win.url };
    app.win.win = { isDestroyed: () => false, webContents: app.sender };
    app.ctx.windows.set("main", app.win);
    app.phase = () => themeChrome.waitPagePhase(app.win.url);
    app.press = () => app.ctx.restartSilentWorker({ sender: app.sender, senderFrame: mainFrame });
    app.watchUntil = async (to) => {
      for (; app.now <= to; app.now += 1_000) await app.ctx.runWindowRecoveryProbe(app.win);
    };
    startRecoveryCycle(app.win.recovery);
    app.win.url = app.ctx.errorPageUrl();
    return app;
  };

  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "op-silent-"));
  try {
    fs.writeFileSync(path.join(stateDir, "worker.lock"), "4242\n");

    // A worker can first answer while the window is already waiting.
    const versioned = () => {
      const app = open(stateDir);
      app.alive.add(4242);
      app.ctx.process.platform = "win32";
      app.ctx.app.isPackaged = true;
      app.ctx.process.execPath = "/test/app";
      app.ctx.path = path;
      app.ctx.shellContext.versionId = "new";
      app.ctx.runningReleaseVersion = () => "1.2.1";
      app.ctx.START_URL = "http://127.0.0.1:18100/";
      app.ctx.resolveDirectAuthenticatedStartUrl = async () => app.ctx.START_URL;
      app.ctx.readLocalJson = async () => ({ version: app.version });
      app.ctx.probeLocalHealth = async () => ({
        listening: !!app.version, healthy: !!app.version, health: { version: app.version },
      });
      app.ctx.selfUpdateReopen = { resolveStartUrl: async (_, url) => url };
      app.ctx.applyPendingOpenSession = (_, url) => url;
      app.loads = [];
      app.win.win.loadURL = async (url) => { app.loads.push(url); };
      return app;
    };
    // Older workers only report the release on the authenticated endpoint.
    // Closing the last window while that request is pending cancels recovery.
    const dismissed = versioned();
    dismissed.ctx.probeLocalHealth = async () => ({ listening: true, healthy: true, health: { status: "ok" } });
    dismissed.ctx.ownerAuthTokenFromStartUrl = () => "test";
    dismissed.ctx.URL = URL;
    let reply;
    dismissed.ctx.readLocalJson = () => new Promise((resolve) => { reply = resolve; });
    const checking = dismissed.ctx.runWindowRecoveryProbe(dismissed.win);
    await settle();
    assert.equal(typeof reply, "function");
    dismissed.win.win.isDestroyed = () => true;
    dismissed.ctx.stopWindowRecovery(dismissed.win);
    dismissed.ctx.windows.clear();
    reply({ currentVersion: "1.2.0" });
    await checking;
    assert.equal(dismissed.stops, 0, "a closed window cannot restart the worker");
    assert.equal(dismissed.ctx.recoveryCoordinator.workerVersionChecked, false);
    assert.deepEqual(dismissed.loads, []);

    const store = require("../../shell/store");
    const switching = path.join(stateDir, "switching");
    for (const finish of ["commit", "deadline", "controller exit"]) {
      const app = versioned();
      let alive = true;
      fs.writeFileSync(switching, JSON.stringify({ pid: 42, deadline: 5 }));
      app.ctx.shellContext.switchingInProgress = () => store.switchingInProgress(stateDir, {
        now: app.now / 1000, isAlive: (pid) => alive && pid === 42,
      });
      app.ctx.appInstallInProgress = app.ctx.shellContext.switchingInProgress;
      app.version = "1.2.0";
      app.win.url = await app.ctx.resolveStartUrl();
      assert.equal(app.phase(), "updating");
      await app.watchUntil(3_000);
      assert.deepEqual(app.loads, [], "the old worker still answers during a switch");
      assert.equal(app.stops, 0);
      if (finish === "commit") fs.unlinkSync(switching);
      if (finish === "controller exit") alive = false;
      app.version = "1.2.1";
      await app.watchUntil(4_000);
      assert.equal(app.loads.length, finish === "deadline" ? 0 : 1, finish);
      await app.watchUntil(6_000);
      assert.deepEqual(app.loads, [app.ctx.START_URL], finish);
      assert.equal(app.stops, 0);
    }
    fs.unlinkSync(switching);
    const changing = versioned();
    changing.version = "1.2.0";
    changing.ctx.resolveDirectAuthenticatedStartUrl = async () => {
      changing.ctx.shellContext.switchingInProgress = () => true;
      return changing.ctx.START_URL;
    };
    assert.equal(await changing.ctx.resolveStartUrl(), changing.ctx.errorPageUrl("updating"),
      "the switch can begin while the first worker authenticates");
    assert.equal(changing.stops, 0);
    for (const kind of ["current", "unknown", "development", "external"]) {
      const unchanged = versioned();
      unchanged.version = kind === "current" ? "1.2.1" : kind === "unknown" ? "unknown" : "1.2.0";
      if (kind === "development") unchanged.ctx.INSTANCE.development = true;
      if (kind === "external") unchanged.ctx.process.env.OPENPROGRAM_DESKTOP_URL = unchanged.ctx.START_URL;
      await unchanged.watchUntil(1_000);
      assert.equal(unchanged.stops, 0, kind);
      assert.deepEqual(unchanged.loads, [unchanged.ctx.START_URL], kind);
    }
    const silent = versioned();
    silent.version = "1.2.0";
    assert.equal(await silent.ctx.resolveStartUrl(), silent.ctx.errorPageUrl());
    assert.equal(silent.stops, 1);
    silent.version = null;
    silent.stopping();
    await settle();
    await silent.watchUntil(59_000);
    assert.equal(silent.phase(), "waiting");
    await silent.watchUntil(61_000);
    assert.equal(silent.phase(), "silent", "an offline replacement must not hold the version check open");
    assert.equal(silent.stops, 1, "expiry alone must not stop a live worker");
    assert.equal(silent.press(), true);
    assert.equal(silent.stops, 2);

    for (const version of ["1.2.1", "1.2.0"]) {
      const late = versioned();
      assert.equal(await late.ctx.resolveStartUrl(), late.ctx.errorPageUrl());
      late.version = "1.2.0";
      await late.watchUntil(1_000);
      assert.equal(late.stops, 1, "check the worker that answered after the wait page opened");
      assert.deepEqual(late.loads, []);
      late.stopping();
      await settle();
      late.version = version;
      await late.watchUntil(2_000);
      assert.equal(late.loads.length, version === "1.2.1" ? 1 : 0);
      await late.watchUntil(62_000);
      assert.deepEqual(late.loads, [late.ctx.START_URL], "allow fallback after the existing grace period");
      assert.equal(late.stops, 1);
    }

    // After a crash the PID in worker.lock can belong to another program. The
    // first start does not wait for it.
    const launched = open(stateDir);
    launched.alive.add(4242);
    await launched.ctx.resolveStartUrl();
    assert.equal(launched.children.length, 1, "a stale PID in worker.lock does not delay the first start");

    // A booting worker that has only its lock: one refused second start, then
    // the App waits and, after 20 s, offers the restart.
    const waiting = open(stateDir);
    waiting.alive.add(4242);
    await waiting.watchUntil(1_000);
    assert.equal(waiting.children.length, 1);
    waiting.children[0].emit("exit", 1);
    await waiting.watchUntil(19_000);
    assert.equal(waiting.phase(), "waiting");
    assert.equal(waiting.press(), false, "only the page with the button may ask");
    await waiting.watchUntil(9 * 60_000);
    assert.equal(waiting.phase(), "silent");
    assert.equal(waiting.stops, 0, "a live worker is left alone for nine minutes");
    assert.equal(
      waiting.ctx.restartSilentWorker({ sender: waiting.sender, senderFrame: { url: waiting.win.url } }), false,
      "a subframe may not ask",
    );
    assert.equal(
      waiting.ctx.restartSilentWorker({ sender: {}, senderFrame: { url: waiting.win.url } }), false,
      "a page outside the App windows may not ask",
    );
    await waiting.watchUntil(HUNG_WORKER_MS + 5_000);
    assert.equal(waiting.stops, 1, "a hung worker is replaced after ten minutes");
    assert.equal(waiting.recoveryPages, 0, "replacing it comes before the recovery page");
    assert.equal(waiting.phase(), "waiting");

    // A worker that restores a backup answers nothing for as long as that takes. No restart is
    // offered or made, and the time does not count once the restore is over.
    const restoring = open(stateDir);
    restoring.alive.add(4242);
    const running = path.join(stateDir, startupProbe.RESTORE_FILE);
    fs.writeFileSync(running, "{}");
    fs.utimesSync(running, 0, 0);
    await restoring.watchUntil(1_000);
    await restoring.watchUntil(3 * HUNG_WORKER_MS);
    assert.equal(restoring.phase(), "restoring");
    assert.equal(restoring.press(), false);
    assert.deepEqual([restoring.stops, restoring.children.length, restoring.recoveryPages], [0, 0, 0]);
    fs.rmSync(running);
    await restoring.watchUntil(3 * HUNG_WORKER_MS + 5_000);
    assert.equal(restoring.phase(), "waiting");
    // One whose worker ended is not waited for: a worker starts and says how the restore ended.
    fs.writeFileSync(running, "{}");
    fs.utimesSync(running, 0, 0);
    const ended = open(stateDir);
    await ended.watchUntil(1_000);
    assert.equal(ended.children.length, 1);
    // Nor is one that has not got further for hours.
    assert.equal(startupProbe.restoreRunning(stateDir, 4242, startupProbe.RESTORE_MAX_MS), false);
    fs.rmSync(running);

    // The button replaces the worker this App started; that worker's exit
    // does not count against the new one.
    const pressed = open(stateDir);
    pressed.alive.add(4242);
    await pressed.watchUntil(30_000);
    assert.equal(pressed.phase(), "silent", "a worker this App started gets the button too");
    assert.equal(pressed.press(), true);
    assert.equal(pressed.stops, 1);
    assert.equal(pressed.phase(), "waiting");
    assert.equal(pressed.press(), false, "a second press while it is being replaced does nothing");
    pressed.alive.clear();
    pressed.children[0].emit("exit", null);
    pressed.stopping();
    await settle();
    assert.equal(pressed.children.length, 2);
    await pressed.watchUntil(60_000);
    assert.equal(pressed.stops, 1, "the replacement gets its time to start");
    assert.equal(pressed.children.length, 2);
    // A worker this App started that never answers is left to the recovery page.
    pressed.alive.add(4242);
    await pressed.watchUntil(65_000 + HUNG_WORKER_MS);
    assert.deepEqual([pressed.stops, pressed.recoveryPages], [1, 1]);

    // The hung worker outlives the stop and ends only later. Nothing replaced
    // it, so its exit starts the recovery of a dead worker.
    const outlived = open(stateDir);
    outlived.alive.add(4242);
    await outlived.watchUntil(1_000);
    outlived.children[0].emit("exit", 1);
    await outlived.watchUntil(2_000);
    // The App's own earlier worker holds the lock and is still running.
    outlived.ctx.spawnWorker("start");
    await outlived.watchUntil(HUNG_WORKER_MS + 5_000);
    assert.equal(outlived.stops, 1);
    outlived.stopFailed(new Error("still running"));
    await settle();
    assert.equal(outlived.children.length, 2, "no worker starts beside one that did not stop");
    outlived.alive.clear();
    outlived.children[1].emit("exit", null);
    await outlived.watchUntil(HUNG_WORKER_MS + 70_000);
    assert.equal(outlived.stops, 2, "a worker that ended after a failed stop is replaced");
  } finally {
    fs.rmSync(stateDir, { recursive: true, force: true });
  }
}

checkMainAuthCacheAndRecovery().then(checkSilentWorker).then(() => {
  console.log("worker recovery checks passed");
}).catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
