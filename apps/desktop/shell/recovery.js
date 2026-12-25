"use strict";
// The windows the shell owns: first-run setup and the recovery page. Neither
// needs Python, the worker, or any code from a version.
const fs = require("node:fs");
const path = require("node:path");
const { execFile, execFileSync } = require("node:child_process");
const pointers = require("./pointer");
const store = require("./store");
const { adopt, restoreBuiltIn, seed } = require("./seed");

const STOP_WAIT_MS = 20_000;
// How long a Windows worker gets to shut down in order before it is ended.
// It looks for the request four times a second and its shutdown fits in five.
const ORDERLY_STOP_MS = 8_000;
const REASONS = new Set(["failed", "menu", "shift"]);
const THEME_PREFS = "theme-prefs.json";

/** The command line of `pid`, or "" when it cannot be read. */
function processCommandLine(pid, platform = process.platform) {
  if (platform === "linux") {
    try {
      return Promise.resolve(fs.readFileSync(`/proc/${pid}/cmdline`, "utf8").replaceAll("\0", " ").trim());
    } catch {
      return Promise.resolve("");
    }
  }
  const windows = path.join(process.env.SystemRoot || "C:\\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
  const [command, args] = platform === "win32"
    ? [windows, ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
      `[Console]::OutputEncoding=[Text.Encoding]::UTF8;(Get-CimInstance Win32_Process -Filter "ProcessId = ${pid}").CommandLine`]]
    : ["/bin/ps", ["-ww", "-p", String(pid), "-o", "command="]];
  return new Promise((resolve) => {
    execFile(command, args, { encoding: "utf8", timeout: 5_000, windowsHide: true }, (error, stdout) => {
      resolve(error ? "" : String(stdout).trim());
    });
  });
}

/**
 * The live process to stop. `worker.lock` comes first: a worker writes its PID
 * there when it starts, and to `worker.pid` only once its web server runs. Until
 * then `worker.pid` can still name a crashed worker whose PID another program
 * now uses. Both files survive a crash, so a process whose command line is
 * readable and does not name OpenProgram is such a program and is left alone.
 */
async function workerPid(state, isAlive, commandLine) {
  for (const file of ["worker.lock", "worker.pid"]) {
    let pid = NaN;
    try {
      const raw = fs.readFileSync(path.join(state, file), "utf8").trim();
      pid = Number.parseInt(raw.split(/\s+/)[0], 10);
      if (!Number.isInteger(pid) && raw.startsWith("{")) pid = Number(JSON.parse(raw)?.pid);
    } catch {
      continue; // No readable file: the next one may still name the worker.
    }
    if (!Number.isInteger(pid) || pid <= 0 || !isAlive(pid)) continue;
    const command = await commandLine(pid);
    if (!command || /openprogram/i.test(command)) return pid;
  }
  return null;
}

function waitFor(condition, timeoutMs, intervalMs = 100) {
  return new Promise((resolve) => {
    const started = Date.now();
    const timer = setInterval(() => {
      if (condition() || Date.now() - started >= timeoutMs) {
        clearInterval(timer);
        resolve(condition());
      }
    }, intervalMs);
  });
}

/**
 * Ask a Windows worker to stop in order. No signal can ask there, so the
 * request is a file naming the PID, which the worker's main loop reads
 * (`request_stop` in operations/worker/lifecycle.py writes the same file).
 */
function requestWindowsStop(state, pid) {
  const target = path.join(state, "worker.stop");
  const staged = `${target}.${process.pid}.tmp`;
  try {
    fs.writeFileSync(staged, `${pid}\n`, "utf8");
    fs.renameSync(staged, target);
    return true;
  } catch {
    fs.rmSync(staged, { force: true });
    return false;
  }
}

function endWindowsTree(pid) {
  const system = process.env.SystemRoot || "C:\\Windows";
  const taskkill = path.join(system, "System32", "taskkill.exe");
  try {
    execFileSync(taskkill, ["/PID", String(pid), "/T", "/F"], { windowsHide: true, stdio: "ignore" });
  } catch {
    // Already gone; the wait that follows decides.
  }
}

function signalPosix(pid, signal) {
  try {
    process.kill(pid, signal);
    return true;
  } catch (error) {
    if (error && error.code === "ESRCH") return false;
    throw error;
  }
}

/**
 * Stop the worker before `current` moves. POSIX sends SIGTERM first, then
 * escalates to SIGKILL if the worker outlives `orderlyMs`. Windows asks
 * through `worker.stop` first, so checkpoints are written and the web server
 * closes, and ends the process tree only if it is still there after
 * `orderlyMs`. Throws when the worker outlives `waitMs`.
 */
async function stopWorker(root, platform = process.platform, {
  isAlive = store.processAlive, endTree = endWindowsTree,
  commandLine = (pid) => processCommandLine(pid, platform),
  orderlyMs = ORDERLY_STOP_MS, waitMs = STOP_WAIT_MS, pollMs = 100,
} = {}) {
  const state = path.dirname(root);
  const pid = await workerPid(state, isAlive, commandLine);
  if (pid === null) return;
  const gone = () => !isAlive(pid);
  if (platform === "win32") {
    const started = Date.now();
    const asked = requestWindowsStop(state, pid);
    try {
      if (!asked || !await waitFor(gone, orderlyMs, pollMs)) {
        endTree(pid);
        store.appendRecoveryLog(root, asked
          ? `the worker (PID ${pid}) did not stop within ${orderlyMs} ms of being asked and was ended`
          : `the worker (PID ${pid}) could not be asked to stop and was ended`);
      }
      if (await waitFor(gone, Math.max(0, waitMs - (Date.now() - started)), pollMs)) return;
    } finally {
      fs.rmSync(path.join(state, "worker.stop"), { force: true });
    }
  } else {
    const started = Date.now();
    if (!signalPosix(pid, "SIGTERM")) return;
    if (await waitFor(gone, orderlyMs, pollMs)) return;
    if (signalPosix(pid, "SIGKILL")) {
      store.appendRecoveryLog(root, `the worker (PID ${pid}) did not stop within ${orderlyMs} ms of SIGTERM and was ended`);
    }
    if (await waitFor(gone, Math.max(0, waitMs - (Date.now() - started)), pollMs)) return;
  }
  throw new store.ShownError("The background process did not stop, so nothing was changed.", "后台进程没有停止，因此未做任何更改。");
}

/** Forget the failures that would send the chosen version straight back. */
function clearFailures(root, id) {
  fs.rmSync(store.failedMarker(root, id), { force: true });
  for (const record of ["attempts", "serving"]) fs.rmSync(path.join(root, "boot", `${id}.${record}`), { force: true });
}

/** Point `current` at a retained version the way a person choosing one means it. */
async function useVersion({ root, compat, id, shellVersion, platform }) {
  if (!pointers.validId(id)) throw new store.ShownError("That isn't a version on this computer.", "这台电脑上没有这个版本。");
  const manifest = store.readManifest(root, id);
  if (!manifest || !store.usable(root, manifest, compat)) {
    throw new store.ShownError("That version can't be started by this App.", "此 App 无法启动该版本。");
  }
  if (store.switchingInProgress(root)) {
    throw new store.ShownError("OpenProgram is switching versions right now. Try again when that finishes.",
      "OpenProgram 正在切换版本，请在完成后重试。");
  }
  let pointer = null;
  try {
    pointer = pointers.readOrRecover(root);
  } catch {
    pointer = null;
  }
  if (pointer && pointer.version === id) {
    clearFailures(root, id);
    return { moved: false };
  }
  await stopWorker(root, platform);
  const changes = { version: id, base: String(manifest.base), probation: "", probation_deadline: "" };
  if (pointer) pointers.compareAndSet(root, pointer.generation, "shell", changes);
  else {
    pointers.replaceLost(root, {
      generation: 1, version: id, base: String(manifest.base), writer: "shell",
      last_good: "", last_good_base: "", previous_good: "", previous_good_base: "",
      probation: "", probation_deadline: "", extras: [],
    });
  }
  clearFailures(root, id);
  store.appendRecoveryLog(root, `moved to ${id} from the recovery page (shell ${shellVersion})`);
  return { moved: true };
}

function pageTheme(userData) {
  try {
    const prefs = JSON.parse(fs.readFileSync(path.join(userData, THEME_PREFS), "utf8"));
    const mode = Object.entries(prefs).find(([key]) => /mode/i.test(key))?.[1];
    if (mode === "dark" || mode === "light") return mode;
  } catch {
    // No saved preference: the page follows the system.
  }
  return "system";
}

function createShellWindows({
  app, BrowserWindow, ipcMain, clipboard, root, compat, shellVersion, seedDirectory, platform = process.platform,
  fullUpdate = null,
}) {
  let recoveryWindow = null;
  let recoveryReason = "failed";
  let setupWindow = null;
  let setupValue = { percent: 0, error: null };
  let setupWork = null;
  let handlersReady = false;
  const text = store.textFor(app);
  const wordsOf = (error) => text(error.message, error.zh || error.message);

  const fromShellWindow = (event) => [recoveryWindow, setupWindow].some((win) =>
    win && !win.isDestroyed() && win.webContents === event.sender);

  function restart() {
    const options = store.relaunchOptions(process.env, process.argv, { relaunchPid: process.pid });
    app.releaseSingleInstanceLock?.();
    if (options) app.relaunch(options);
    else app.relaunch();
    app.exit(0);
  }

  function reportSetup(value) {
    setupValue = { ...setupValue, ...value };
    if (setupWindow && !setupWindow.isDestroyed()) setupWindow.webContents.send("shell:setup", setupValue);
  }

  function runSetup(onFinished) {
    if (setupWork) return setupWork;
    reportSetup({ percent: 0, error: null });
    setupWork = seed({ root, seedDirectory, platform, onProgress: (percent) => reportSetup({ percent }) })
      .then(() => onFinished())
      .catch((error) => {
        store.appendRecoveryLog(root, `first-run setup failed: ${error.message}`);
        reportSetup({ error: wordsOf(error) });
      })
      .finally(() => { setupWork = null; });
    return setupWork;
  }

  function registerHandlers(onSetupFinished) {
    if (handlersReady) return;
    handlersReady = true;
    const guarded = (handler) => (event, ...args) => {
      if (!fromShellWindow(event)) throw new Error("not a shell window");
      return handler(...args);
    };
    ipcMain.handle("shell:recovery-state", guarded(() => {
      let pointer = null;
      try {
        pointer = pointers.readOrRecover(root);
      } catch {
        pointer = null;
      }
      return {
        reason: recoveryReason,
        logPath: path.join(root, "recovery.log"),
        platform,
        versions: store.listVersions(root, compat, shellVersion, pointer),
      };
    }));
    ipcMain.handle("shell:recovery-use", guarded(async (id) => {
      try {
        await useVersion({ root, compat, id, shellVersion, platform });
      } catch (error) {
        return { ok: false, message: wordsOf(error) };
      }
      setTimeout(restart, 150);
      return { ok: true };
    }));
    ipcMain.handle("shell:recovery-copy-log", guarded(() => {
      clipboard.writeText(path.join(root, "recovery.log"));
      return true;
    }));
    ipcMain.handle("shell:recovery-restore", guarded(async () => {
      try {
        const result = await restoreBuiltIn({ root, seedDirectory, platform });
        if (result.restored) setTimeout(restart, 150);
        return { ok: result.restored, message: text(...result.message) };
      } catch (error) {
        store.appendRecoveryLog(root, `restore failed: ${error.message}`);
        return { ok: false, message: wordsOf(error) };
      }
    }));
    // The newest complete App, offered on the recovery page and downloaded
    // only when the person clicks for it.
    ipcMain.handle("shell:recovery-app-update", guarded(async () => {
      if (!fullUpdate) return null;
      try {
        const offer = fullUpdate.ready() || await fullUpdate.available();
        return offer?.installsInPlace ? { version: offer.version } : null;
      } catch {
        return null;
      }
    }));
    ipcMain.handle("shell:recovery-download-app", guarded(async () => {
      const send = (value) => {
        if (recoveryWindow && !recoveryWindow.isDestroyed()) recoveryWindow.webContents.send("shell:download", value);
      };
      try {
        await fullUpdate.prepare((downloaded, total) => send({ downloaded, total }));
        const failure = await fullUpdate.apply();
        if (failure) throw new Error(failure);
        return { ok: true };
      } catch (error) {
        store.appendRecoveryLog(root, `downloading the latest App failed: ${error.message}`);
        return { ok: false, message: wordsOf(error) };
      }
    }));
    ipcMain.handle("shell:setup-retry", guarded(() => {
      void runSetup(onSetupFinished);
    }));
    ipcMain.on("shell:setup-ready", (event) => {
      if (fromShellWindow(event)) event.sender.send("shell:setup", setupValue);
    });
  }

  function pageWindow(page, query, size) {
    const win = new BrowserWindow({
      ...size,
      title: "OpenProgram",
      backgroundColor: "#00000000",
      show: true,
      webPreferences: {
        preload: path.join(__dirname, "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    void win.loadFile(path.join(__dirname, page), {
      query: { ...query, theme: pageTheme(app.getPath("userData")), language: text("en", "zh") },
    });
    return win;
  }

  async function openRecovery(reason = "failed") {
    await app.whenReady();
    recoveryReason = REASONS.has(reason) ? reason : "failed";
    registerHandlers(restart);
    if (recoveryWindow && !recoveryWindow.isDestroyed()) {
      recoveryWindow.show();
      recoveryWindow.focus();
      return recoveryWindow;
    }
    recoveryWindow = pageWindow("recovery.html", {}, { width: 760, height: 720, minWidth: 420, minHeight: 420 });
    recoveryWindow.on("closed", () => { recoveryWindow = null; });
    return recoveryWindow;
  }

  /**
   * A newer App over an older store: bring its version in behind the progress
   * page, then start again on it. A failure starts the version that was
   * running, so the person is never held at this page.
   */
  async function adoptNewer(manifest) {
    await app.whenReady();
    registerHandlers(restart);
    setupWindow = pageWindow("setup.html", { mode: "update" }, { width: 560, height: 360, resizable: false });
    setupWindow.on("closed", () => { setupWindow = null; });
    reportSetup({ percent: 0, error: null });
    await adopt({
      root, seedDirectory, manifest, shellVersion, platform,
      stopWorker: () => stopWorker(root, platform),
      onProgress: (percent) => reportSetup({ percent }),
    });
    restart();
  }

  async function firstRun(onFinished = restart) {
    await app.whenReady();
    registerHandlers(onFinished);
    setupWindow = pageWindow("setup.html", {}, { width: 560, height: 360, resizable: false });
    setupWindow.on("closed", () => { setupWindow = null; });
    return runSetup(onFinished);
  }

  function focus() {
    const win = [recoveryWindow, setupWindow].find((item) => item && !item.isDestroyed());
    if (win) {
      win.show();
      win.focus();
    }
  }

  return { adoptNewer, firstRun, focus, openRecovery };
}

module.exports = { createShellWindows, stopWorker, useVersion };
