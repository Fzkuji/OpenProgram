"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const {
  HUNG_WORKER_MS,
  WORKER_LOCK_FILE,
  WORKER_PID_FILE,
  hasServedWorkerPid,
  liveWorkerPid,
  workerMayStillAnswer,
  probeLocalHealth,
  startupProbePlan,
} = require("../../main/worker/startup-probe");

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      resolve(server.address().port);
    });
  });
}

function close(server) {
  return new Promise((resolve) => server.close(() => resolve()));
}

(async () => {
  // 0. A live worker that is slow to answer is starting, not a failed version;
  //    a dead one, or one silent past the hang limit, is for recovery.
  assert.equal(workerMayStillAnswer({ workerAlive: true, unreachableMs: 180_000 }), true,
    "a first start after an update took 2 min 40 s on a Windows computer");
  assert.equal(workerMayStillAnswer({ workerAlive: true, unreachableMs: HUNG_WORKER_MS }), false);
  assert.equal(workerMayStillAnswer({ workerAlive: false, unreachableMs: 1_000 }), false);
  assert.equal(workerMayStillAnswer(), false);

  // 1. Platform probe plans keep cold Windows starts bounded to 1 fast attempt.
  assert.deepEqual(startupProbePlan({ platform: "win32", workerPidAlive: false }), {
    attempts: 1,
    timeoutMs: 250,
  });
  assert.deepEqual(startupProbePlan({ platform: "win32", workerPidAlive: true }), {
    attempts: 2,
    timeoutMs: 450,
  });
  assert.deepEqual(startupProbePlan({ platform: "darwin", workerPidAlive: false }), {
    attempts: 1,
    timeoutMs: 500,
  });
  assert.deepEqual(startupProbePlan({ platform: "darwin", workerPidAlive: true }), {
    attempts: 2,
    timeoutMs: 500,
  });

  // 2. Live worker PID detection is resilient to missing/invalid files.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "op-probe-"));
  try {
    for (const file of [WORKER_PID_FILE, WORKER_LOCK_FILE]) {
      assert.equal(liveWorkerPid(dir), null);
      assert.equal(liveWorkerPid(null), null);
      fs.writeFileSync(path.join(dir, file), "not-a-pid\n", "utf8");
      assert.equal(liveWorkerPid(dir), null);
      fs.writeFileSync(path.join(dir, file), "999999\n", "utf8");
      assert.equal(liveWorkerPid(dir, (pid) => pid === 4242), null);
      fs.writeFileSync(path.join(dir, file), "4242\nextra\n", "utf8");
      assert.equal(liveWorkerPid(dir, (pid) => pid === 4242), 4242);
      assert.equal(hasServedWorkerPid(dir, (pid) => pid === 4242), file === WORKER_PID_FILE,
        "a PID only in worker.lock is a worker whose web server has not started");
      fs.rmSync(path.join(dir, file));
    }
    // The lock names the newer worker while worker.pid still names the last.
    fs.writeFileSync(path.join(dir, WORKER_PID_FILE), "4242\n", "utf8");
    fs.writeFileSync(path.join(dir, WORKER_LOCK_FILE), "4343\n", "utf8");
    assert.equal(liveWorkerPid(dir, () => true), 4343);
    assert.equal(liveWorkerPid(dir, (pid) => pid === 4242), 4242);
    // A worker that stopped leaves its lock file empty.
    fs.writeFileSync(path.join(dir, WORKER_LOCK_FILE), "", "utf8");
    fs.rmSync(path.join(dir, WORKER_PID_FILE));
    assert.equal(liveWorkerPid(dir, () => true), null);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }

  // 3. Single-connect health probe distinguishes 200 JSON, non-200, stalled TCP, and unbound ports.
  const healthyServer = http.createServer((_req, res) => {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, version: "1.2.3" }));
  });
  const healthyPort = await listen(healthyServer);
  try {
    const res = await probeLocalHealth(`http://127.0.0.1:${healthyPort}/api/health`, 400);
    assert.deepEqual(res, {
      healthy: true,
      listening: true,
      health: { ok: true, version: "1.2.3" },
    });
  } finally {
    await close(healthyServer);
  }

  const unhealthyServer = http.createServer((_req, res) => {
    res.writeHead(503);
    res.end("starting");
  });
  const unhealthyPort = await listen(unhealthyServer);
  try {
    const res = await probeLocalHealth(`http://127.0.0.1:${unhealthyPort}/api/health`, 400);
    assert.deepEqual(res, {
      healthy: false,
      listening: true,
      health: null,
    });
  } finally {
    await close(unhealthyServer);
  }

  const silentSockets = new Set();
  const silentTcpServer = net.createServer((socket) => {
    silentSockets.add(socket);
    socket.once("close", () => silentSockets.delete(socket));
  });
  const silentPort = await listen(silentTcpServer);
  try {
    const res = await probeLocalHealth(`http://127.0.0.1:${silentPort}/api/health`, 120);
    assert.deepEqual(res, {
      healthy: false,
      listening: true,
      health: null,
    });
  } finally {
    for (const sock of silentSockets) sock.destroy();
    await close(silentTcpServer);
  }

  const closedServer = net.createServer();
  const unusedPort = await listen(closedServer);
  await close(closedServer);
  const res = await probeLocalHealth(`http://127.0.0.1:${unusedPort}/api/health`, 250);
  assert.deepEqual(res, {
    healthy: false,
    listening: false,
    health: null,
  });

  // 4. probeLocalHealth must never reuse stale keep-alive sockets after a worker restarts.
  const keepAliveServer = http.createServer((_req, res) => {
    res.writeHead(200, { "Content-Type": "application/json", Connection: "keep-alive" });
    res.end(JSON.stringify({ ok: true }));
  });
  const keepAlivePort = await listen(keepAliveServer);
  assert.equal((await probeLocalHealth(`http://127.0.0.1:${keepAlivePort}/healthz`, 400)).healthy, true);
  await close(keepAliveServer);
  assert.deepEqual(
    await probeLocalHealth(`http://127.0.0.1:${keepAlivePort}/healthz`, 250),
    { healthy: false, listening: false, health: null },
  );

  // 5. main.js keeps the 1500ms Windows probe timeout in runWindowRecoveryProbe.
  const mainSource = fs.readFileSync(require.resolve("../../main.js"), "utf8");
  assert.match(mainSource, /const probeTimeoutMs = process\.platform === "win32" \? 1500 : 1000;/);

  console.log("startup probe checks passed");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
