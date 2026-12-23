"use strict";
// How the recovery page stops the worker before it moves `current`. Windows
// has no signal to ask with, so the request is the `worker.stop` file the
// worker reads; the process tree is ended only when that was not answered.
// The Windows branch runs here against a stand-in for the process table and
// for taskkill; it has not run on Windows.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");
const recovery = require("../shell/recovery");

const PID = 4242;
const WORKER_COMMAND = "/runtime/bin/python -I -B -u -m openprogram worker run";
const stopWorker = (root, platform, options) =>
  recovery.stopWorker(root, platform, { commandLine: async () => WORKER_COMMAND, ...options });

// Each check gets its own directory under one scratch directory, removed on exit.
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "recovery-stop-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));

function temporaryRoot() {
  const directory = fs.mkdtempSync(path.join(scratch, "check-"));
  const root = path.join(directory, "state", "runtime");
  fs.mkdirSync(root, { recursive: true });
  fs.writeFileSync(path.join(directory, "state", "worker.pid"), `${PID} 1700000000\n`);
  return root;
}

const stopFile = (root) => path.join(path.dirname(root), "worker.stop");

async function checkAnOrderlyWindowsStopKillsNothing() {
  const root = temporaryRoot();
  const ended = [];
  let seen = null;
  // The worker: gone once it has read a request that names it.
  const isAlive = (pid) => {
    assert.equal(pid, PID);
    try {
      seen = fs.readFileSync(stopFile(root), "utf8");
    } catch {
      return true;
    }
    return seen.trim() !== String(PID);
  };
  await stopWorker(root, "win32", {
    isAlive, endTree: (pid) => ended.push(pid), orderlyMs: 2_000, waitMs: 4_000, pollMs: 5,
  });
  assert.equal(seen, `${PID}\n`, "the request names the worker's PID the way lifecycle.request_stop writes it");
  assert.deepEqual(ended, [], "a worker that stops when asked is not ended by force");
  assert.equal(fs.existsSync(stopFile(root)), false, "the request is cleared, so a reused PID is never asked");
  assert.equal(fs.existsSync(path.join(root, "recovery.log")), false, "nothing to report");
}

async function checkAWindowsWorkerThatIgnoresTheRequestIsEnded() {
  const root = temporaryRoot();
  const ended = [];
  let alive = true;
  let askedBeforeEnd = false;
  const started = Date.now();
  await stopWorker(root, "win32", {
    isAlive: () => alive,
    endTree: (pid) => {
      askedBeforeEnd = fs.existsSync(stopFile(root));
      ended.push([pid, Date.now() - started]);
      alive = false;
    },
    orderlyMs: 120, waitMs: 2_000, pollMs: 5,
  });
  assert.equal(ended.length, 1);
  assert.equal(ended[0][0], PID);
  assert.ok(ended[0][1] >= 100, `the orderly wait comes first (ended after ${ended[0][1]} ms)`);
  assert.equal(askedBeforeEnd, true, "it was asked before it was ended");
  assert.equal(fs.existsSync(stopFile(root)), false);
  assert.match(fs.readFileSync(path.join(root, "recovery.log"), "utf8"), /PID 4242\) did not stop within 120 ms/);
}

async function checkAWindowsWorkerThatSurvivesChangesNothing() {
  const root = temporaryRoot();
  const ended = [];
  await assert.rejects(
    stopWorker(root, "win32", {
      isAlive: () => true, endTree: (pid) => ended.push(pid), orderlyMs: 30, waitMs: 120, pollMs: 5,
    }),
    /did not stop, so nothing was changed/,
  );
  assert.deepEqual(ended, [PID], "force is tried once");
  assert.equal(fs.existsSync(stopFile(root)), false, "no request is left for a later process");
}

async function checkNoWorkerMeansNothingToDo() {
  const root = temporaryRoot();
  const ended = [];
  await stopWorker(root, "win32", { isAlive: () => false, endTree: (pid) => ended.push(pid) });
  assert.deepEqual(ended, []);
  assert.equal(fs.existsSync(stopFile(root)), false);
}

async function checkPosixStillSignals() {
  const root = temporaryRoot();
  const signals = [];
  const realKill = process.kill;
  let alive = true;
  process.kill = (pid, signal) => {
    signals.push([pid, signal]);
    alive = false;
    return true;
  };
  try {
    await stopWorker(root, "linux", { isAlive: () => alive, endTree: () => assert.fail("no taskkill"), pollMs: 5 });
  } finally {
    process.kill = realKill;
  }
  assert.deepEqual(signals, [[PID, "SIGTERM"]]);
  assert.equal(fs.existsSync(stopFile(root)), false, "the file is the Windows route only");
}

async function checkAStartingWorkerIsStoppedNotTheOldPid() {
  const root = temporaryRoot();
  // worker.pid still names a crashed worker, whose PID another program now
  // uses; the worker that is starting has written only its lock.
  fs.writeFileSync(path.join(path.dirname(root), "worker.lock"), "4343\n");
  const signals = [];
  const realKill = process.kill;
  const alive = new Set([PID, 4343]);
  process.kill = (pid, signal) => {
    signals.push([pid, signal]);
    alive.delete(pid);
    return true;
  };
  try {
    await stopWorker(root, "darwin", { isAlive: (pid) => alive.has(pid), pollMs: 5 });
  } finally {
    process.kill = realKill;
  }
  assert.deepEqual(signals, [[4343, "SIGTERM"]]);
}

async function checkAReusedPidIsNotStopped() {
  // Both files name a PID that another program took after the worker crashed.
  const root = temporaryRoot();
  const other = spawn("/bin/sleep", ["30"], { stdio: "ignore" });
  const ended = new Promise((resolve) => other.once("exit", (_code, signal) => resolve(signal)));
  try {
    for (const file of ["worker.lock", "worker.pid"]) {
      fs.writeFileSync(path.join(path.dirname(root), file), `${other.pid}\n`);
    }
    await recovery.stopWorker(root, process.platform, { orderlyMs: 500, waitMs: 1_000, pollMs: 5 });
    const signal = await Promise.race([ended, new Promise((resolve) => setTimeout(resolve, 200, "still running"))]);
    assert.equal(signal, "still running", "another program under a reused PID is left alone");
  } finally {
    other.kill("SIGKILL");
    await ended;
  }

  // The lock's PID was reused, and worker.pid still names the worker.
  const split = temporaryRoot();
  fs.writeFileSync(path.join(path.dirname(split), "worker.lock"), "4343\n");
  const ends = [];
  const alive = new Set([PID, 4343]);
  await stopWorker(split, "win32", {
    isAlive: (pid) => alive.has(pid), endTree: (pid) => { ends.push(pid); alive.delete(pid); },
    commandLine: async (pid) => (pid === PID ? WORKER_COMMAND : "C:\\Windows\\System32\\notepad.exe"),
    orderlyMs: 20, waitMs: 500, pollMs: 5,
  });
  assert.deepEqual(ends, [PID]);

  // A command line that cannot be read says nothing: the worker is stopped.
  const unread = temporaryRoot();
  alive.add(PID);
  await stopWorker(unread, "win32", {
    isAlive: (pid) => alive.has(pid), endTree: (pid) => { ends.push(pid); alive.delete(pid); },
    commandLine: async () => "", orderlyMs: 20, waitMs: 500, pollMs: 5,
  });
  assert.deepEqual(ends, [PID, PID]);
}

async function checkPosixWorkerThatIgnoresSigtermIsKilled() {
  const root = temporaryRoot();
  const signals = [];
  const realKill = process.kill;
  let alive = true;
  const started = Date.now();
  process.kill = (pid, signal) => {
    signals.push([pid, signal, Date.now() - started]);
    if (signal === "SIGKILL") alive = false;
    return true;
  };
  try {
    await stopWorker(root, "darwin", {
      isAlive: () => alive, endTree: () => assert.fail("no taskkill"),
      orderlyMs: 120, waitMs: 2_000, pollMs: 5,
    });
  } finally {
    process.kill = realKill;
  }
  assert.equal(signals.length, 2);
  assert.deepEqual([signals[0][0], signals[0][1]], [PID, "SIGTERM"]);
  assert.deepEqual([signals[1][0], signals[1][1]], [PID, "SIGKILL"]);
  assert.ok(signals[1][2] >= 100, `SIGKILL waits for orderlyMs (sent after ${signals[1][2]} ms)`);
  assert.match(fs.readFileSync(path.join(root, "recovery.log"), "utf8"), /PID 4242\) did not stop within 120 ms of SIGTERM/);
}

async function checkPosixEsrchMeansAlreadyGone() {
  const root = temporaryRoot();
  const realKill = process.kill;
  process.kill = () => {
    const error = new Error("No such process");
    error.code = "ESRCH";
    throw error;
  };
  try {
    await stopWorker(root, "darwin", { isAlive: () => true, pollMs: 5 });
  } finally {
    process.kill = realKill;
  }
}

(async () => {
  await checkAnOrderlyWindowsStopKillsNothing();
  await checkAWindowsWorkerThatIgnoresTheRequestIsEnded();
  await checkAWindowsWorkerThatSurvivesChangesNothing();
  await checkNoWorkerMeansNothingToDo();
  await checkPosixStillSignals();
  await checkAStartingWorkerIsStoppedNotTheOldPid();
  if (process.platform !== "win32") await checkAReusedPidIsNotStopped();
  await checkPosixWorkerThatIgnoresSigtermIsKilled();
  await checkPosixEsrchMeansAlreadyGone();
  console.log("recovery stop ok");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
