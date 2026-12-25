const { workerMayStillAnswer } = require("./startup-probe");

function createRecoveryState() {
  return { active: false, probeInFlight: false, nextProbeAt: 0, timer: null };
}

function createRecoveryCoordinator() {
  return {
    workerSpawned: false,
    startRejected: false,
    restartIssued: false,
    unreachableProbes: 0,
    workerVersionChecked: false,
    silentPid: null,
    silentSince: 0,
    silentSeenAt: 0,
    silentMs: 0,
  };
}

// Probes further apart than this were not a watch: the computer slept, or no
// window was waiting. That time says nothing about the worker.
const SILENCE_GAP_MS = 60_000;

/**
 * Measure how long the live worker process `workerPid` has gone unanswered,
 * across all windows. Another process, or a gap in the probes, starts anew.
 */
function recordSilence(coordinator, workerPid, now) {
  const gap = now - coordinator.silentSeenAt;
  if (workerPid === null || workerPid !== coordinator.silentPid || gap < 0 || gap > SILENCE_GAP_MS) {
    coordinator.silentSince = now;
  }
  coordinator.silentPid = workerPid;
  coordinator.silentSeenAt = now;
  coordinator.silentMs = now - coordinator.silentSince;
}

/** Note that the worker is being replaced, so probes neither start nor restart another. */
function recordWorkerRestart(coordinator) {
  coordinator.workerSpawned = true;
  coordinator.restartIssued = true;
  recordSilence(coordinator, null, coordinator.silentSeenAt);
}

/**
 * Whether the worker already running belongs to another version of this App,
 * as after an App update, when the old background process keeps serving. Asked
 * once per App launch, so a version that never matches cannot cause a loop.
 */
function workerVersionAction(coordinator, runningVersion, expectedVersion) {
  if (coordinator.workerVersionChecked || !expectedVersion) return null;
  if (!/^\d+\.\d+/.test(String(runningVersion || ""))) return null;
  coordinator.workerVersionChecked = true;
  return runningVersion === expectedVersion ? null : "restart";
}

function recordWorkerCommandExit(coordinator, action, exitCode) {
  if (exitCode === 0) return;
  coordinator.workerSpawned = false;
  if (action === "start") coordinator.startRejected = true;
  // A failed restart can leave the worker waiting for system authorization.
  // Only a successful health probe renews the forced-restart allowance.
}

function startRecoveryCycle(state) {
  if (state.active) return;
  state.active = true;
  state.probeInFlight = false;
}

function beginRecoveryProbe(state, now) {
  if (!state.active || state.probeInFlight || now < state.nextProbeAt) return false;
  state.probeInFlight = true;
  return true;
}

// How long the backend may stay unreachable after a rejected start before it is
// restarted, when no worker process is alive. A live one is starting or busy
// and may be running turns: it gets HUNG_WORKER_MS (startup-probe.js).
const UNRESPONSIVE_AFTER_MS = 12_000;

/**
 * Decide what a finished health probe calls for. `installing` says an
 * installer holds the App install lock: the backend is down because it is
 * being replaced, so the App only waits for it (starting a worker from a
 * half-installed runtime would run stale code, and the installer boots it
 * out anyway). It is also set while the worker restores a backup, which a
 * restart would reverse. `workerPid` is the live worker process, or null.
 */
function finishRecoveryProbe(
  state,
  coordinator,
  reachable,
  hasAuthenticatedUrl,
  now,
  retryIntervalMs = 3_000,
  installing = false,
  workerPid = null,
) {
  state.probeInFlight = false;
  if (!state.active) return null;
  state.nextProbeAt = now + retryIntervalMs;
  recordSilence(coordinator, reachable || installing ? null : workerPid, now);
  if (reachable) {
    coordinator.workerSpawned = false;
    coordinator.startRejected = false;
    coordinator.restartIssued = false;
    coordinator.unreachableProbes = 0;
  } else if (installing) {
    // The outage is the installer's or the restore's; its end starts the clock afresh.
    coordinator.unreachableProbes = 0;
    return "installing";
  } else {
    coordinator.unreachableProbes += 1;
  }
  if (reachable && hasAuthenticatedUrl) {
    state.active = false;
    return "load";
  }
  if (
    !reachable
    && !coordinator.workerSpawned
    && coordinator.startRejected
  ) {
    // ``worker start`` exits non-zero when another worker holds the lock, so a
    // rejected start is no sign of a hang while that process is alive.
    const probesBeforeRestart = Math.max(1, Math.ceil(UNRESPONSIVE_AFTER_MS / retryIntervalMs));
    if (
      coordinator.unreachableProbes >= probesBeforeRestart
      && !coordinator.restartIssued
      && !workerMayStillAnswer({ workerAlive: workerPid !== null, unreachableMs: coordinator.silentMs })
    ) {
      recordWorkerRestart(coordinator);
      return "restart";
    }
    return null;
  }
  if (!reachable && !coordinator.workerSpawned) {
    coordinator.workerSpawned = true;
    return "spawn";
  }
  return null;
}

module.exports = {
  UNRESPONSIVE_AFTER_MS,
  createRecoveryState,
  createRecoveryCoordinator,
  recordWorkerCommandExit,
  recordWorkerRestart,
  startRecoveryCycle,
  beginRecoveryProbe,
  finishRecoveryProbe,
  workerVersionAction,
};
