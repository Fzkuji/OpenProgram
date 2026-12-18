"use strict";

const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const path = require("node:path");

const WORKER_PID_FILE = "worker.pid";

function defaultProcessAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code === "EPERM";
  }
}

/**
 * Hint only: check whether `<stateDir>/worker.pid` names a currently alive PID.
 * Never treated as an ownership or authentication credential (`worker.lock` and
 * the HTTP challenge remain authoritative); only used to avoid blind multi-round
 * loopback timeouts before spawning a worker on Windows.
 */
function hasLiveWorkerPid(stateDir, isAlive = defaultProcessAlive) {
  if (!stateDir) return false;
  let raw = "";
  try {
    raw = fs.readFileSync(path.join(stateDir, WORKER_PID_FILE), "utf8");
  } catch {
    return false;
  }
  const match = raw.match(/^\s*(\d+)/);
  if (!match) return false;
  const pid = Number.parseInt(match[1], 10);
  if (!Number.isSafeInteger(pid) || pid <= 0) return false;
  try {
    return Boolean(isAlive(pid));
  } catch {
    return false;
  }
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

/** Whether an outage of `unreachableMs` may still end on its own. */
function workerMayStillAnswer({ workerAlive = false, unreachableMs = 0 } = {}) {
  return Boolean(workerAlive) && unreachableMs < HUNG_WORKER_MS;
}

module.exports = {
  HUNG_WORKER_MS,
  WORKER_PID_FILE,
  hasLiveWorkerPid,
  workerMayStillAnswer,
  probeLocalHealth,
  startupProbePlan,
};
