"use strict";

const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const path = require("node:path");

const WORKER_PID_FILE = "worker.pid";
const WORKER_LOCK_FILE = "worker.lock";
// The request of a backup restore while a worker carries it out, before it
// answers (openprogram/operations/backup_requests.py, RUNNING_FILE).
const RESTORE_FILE = ".restore-running.json";

function defaultProcessAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code === "EPERM";
  }
}

/** The PID that `<stateDir>/<file>` names, or null when it names no live process. */
function livePidIn(stateDir, file, isAlive) {
  if (!stateDir) return null;
  let raw = "";
  try {
    raw = fs.readFileSync(path.join(stateDir, file), "utf8");
  } catch {
    return null;
  }
  const match = raw.match(/^\s*(\d+)/);
  if (!match) return null;
  const pid = Number.parseInt(match[1], 10);
  if (!Number.isSafeInteger(pid) || pid <= 0) return null;
  try {
    return isAlive(pid) ? pid : null;
  } catch {
    return null;
  }
}

/**
 * The PID of this profile's worker, or null when no named process is alive.
 * `worker.lock` comes first: a worker writes its PID there when it starts, and
 * to `worker.pid` only once its web server runs. Hint only, never an ownership
 * or authentication credential: after a crash either file can name a PID that
 * another program now uses. The lock itself and the HTTP challenge decide.
 */
function liveWorkerPid(stateDir, isAlive = defaultProcessAlive) {
  return livePidIn(stateDir, WORKER_LOCK_FILE, isAlive) ?? livePidIn(stateDir, WORKER_PID_FILE, isAlive);
}

/**
 * Whether `worker.pid` names a live process: the worker's web server has run,
 * so another health attempt before the first `worker start` is worth its time.
 * A PID only in `worker.lock` does not count here: such a worker has nothing
 * to answer with yet, and a stale one must not hold back that first start.
 */
function hasServedWorkerPid(stateDir, isAlive = defaultProcessAlive) {
  return livePidIn(stateDir, WORKER_PID_FILE, isAlive) !== null;
}

function startupProbePlan({ platform = process.platform, workerPidAlive = false } = {}) {
  if (workerPidAlive) {
    return {
      attempts: 2,
      timeoutMs: platform === "win32" ? 450 : 500,
    };
  }
  return {
    attempts: 1,
    timeoutMs: platform === "win32" ? 250 : 500,
  };
}

/**
 * Single-connect local health check distinguishing healthy 200 JSON responses,
 * non-200/non-HTTP listeners (`listening: true, healthy: false`), and unbound
 * ports (`listening: false, healthy: false`) within `timeoutMs`.
 */
function probeLocalHealth(urlString, timeoutMs = 450) {
  return new Promise((resolve) => {
    let settled = false;
    let connected = false;
    let req;
    const done = (result) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      resolve(result);
    };
    const deadline = setTimeout(() => {
      try {
        req?.destroy?.(new Error("timeout"));
      } catch {
        /* ignore */
      }
      done({ healthy: false, listening: connected, health: null });
    }, timeoutMs);
    deadline.unref?.();

    const transport = String(urlString).startsWith("https:") ? https : http;
    try {
      req = transport.get(urlString, { timeout: timeoutMs, agent: false }, (res) => {
        connected = true;
        if (res.statusCode !== 200) {
          res.resume?.();
          done({ healthy: false, listening: true, health: null });
          return;
        }
        let body = "";
        res.setEncoding?.("utf8");
        res.on("data", (chunk) => {
          body += chunk;
          if (body.length > 65536) {
            req.destroy();
            done({ healthy: false, listening: true, health: null });
          }
        });
        res.on("end", () => {
          try {
            const parsed = JSON.parse(body);
            if (parsed && typeof parsed === "object") {
              done({ healthy: true, listening: true, health: parsed });
              return;
            }
          } catch {
            /* invalid JSON */
          }
          done({ healthy: false, listening: true, health: null });
        });
      });
    } catch {
      done({ healthy: false, listening: false, health: null });
      return;
    }

    req.on("socket", (socket) => {
      if (!socket) return;
      if (socket.connecting) {
        socket.once("connect", () => {
          connected = true;
        });
      } else {
        connected = true;
      }
    });
    req.on("timeout", () => {
      req.destroy(new Error("timeout"));
      done({ healthy: false, listening: connected, health: null });
    });
    req.on("error", () => {
      done({ healthy: false, listening: connected, health: null });
    });
  });
}

/**
 * How long a worker whose process is alive may go without answering before it
 * counts as hung. A worker that ends is the launcher's to handle: it counts the
 * start and moves to the fallback. One that is alive is starting or busy, and
 * on a slow Windows computer a first start after an update takes minutes.
 */
const HUNG_WORKER_MS = 10 * 60_000;

/** How long it may be silent before the wait page says so and offers a restart. */
const SILENT_NOTICE_MS = 20_000;

/** A restore that has not got further for this long no longer holds back the restart of its worker. */
const RESTORE_MAX_MS = 2 * 60 * 60_000;

/**
 * Whether the live worker process `workerPid` restores a backup. It answers
 * nothing until that is done, which takes minutes for a large profile, and
 * ending it reverses the restore.
 */
function restoreRunning(stateDir, workerPid, now = Date.now()) {
  if (!stateDir || workerPid === null) return false;
  try {
    return now - fs.statSync(path.join(stateDir, RESTORE_FILE)).mtimeMs < RESTORE_MAX_MS;
  } catch {
    return false;
  }
}

/** Whether an outage of `unreachableMs` may still end on its own. */
function workerMayStillAnswer({ workerAlive = false, unreachableMs = 0 } = {}) {
  return Boolean(workerAlive) && unreachableMs < HUNG_WORKER_MS;
}

module.exports = {
  HUNG_WORKER_MS,
  RESTORE_FILE,
  RESTORE_MAX_MS,
  SILENT_NOTICE_MS,
  WORKER_LOCK_FILE,
  WORKER_PID_FILE,
  hasServedWorkerPid,
  liveWorkerPid,
  restoreRunning,
  workerMayStillAnswer,
  probeLocalHealth,
  startupProbePlan,
};
