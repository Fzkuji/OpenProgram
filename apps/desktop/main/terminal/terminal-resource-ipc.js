"use strict";

const fs = require("node:fs");
const http = require("node:http");
const { execFile } = require("node:child_process");
const { prepareShellIntegration } = require("./terminal-shell-integration");
const { createTerminalResourceManager } = require("./terminal-resource-manager");
const { resolveWslTerminalCommand, waitForTerminalPid, killWindowsProcessTree } = require("./terminal-command");
const { createTerminalShells } = require("./terminal-shells");
const { createTerminalHistory } = require("./terminal-history");
const { withFolderReports } = require("./terminal-folder");

const TAB_NAME = /^[a-z0-9-]{1,64}$/;

/** Redeem a single-use worker intention at the fixed local owner-auth endpoint.
 * Renderer input never supplies an executable, environment, principal or URL.
 */
function nativeTerminalRequest(origin, token, route, payload) {
  let url;
  try { url = new URL(`/api/terminal/${route}`, origin); } catch { return Promise.reject(Error("terminal_authority_unavailable")); }
  if (!["claim", "result"].includes(route) || url.protocol !== "http:"
    || !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)
    || url.username || url.password || typeof token !== "string" || !token
    || !/^[0-9a-f]{64}$/.test(payload?.ticket || "")) {
    return Promise.reject(Error("terminal_authority_unavailable"));
  }
  return new Promise((resolve, reject) => {
    let settled = false, timer;
    const finish = (error, result) => {
      if (settled) return;
      settled = true; clearTimeout(timer); error ? reject(error) : resolve(result);
    };
    const body = JSON.stringify(payload);
    if (Buffer.byteLength(body) > 260_000) { finish(Error("terminal_result_too_large")); return; }
    const req = http.request(url, { method: "POST", headers: {
      Authorization: `Bearer ${token}`, "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body),
    } }, (res) => {
      let size = 0; const chunks = [];
      res.on("data", (chunk) => {
        size += chunk.length;
        if (size > 100_000) { req.destroy(); finish(Error("terminal_claim_too_large")); return; }
        chunks.push(chunk);
      });
      res.on("aborted", () => finish(Error("terminal_claim_failed")));
      res.on("error", () => finish(Error("terminal_claim_failed")));
      res.on("end", () => {
        try {
          if (res.statusCode !== 200) throw Error("terminal_claim_rejected");
          const result = JSON.parse(Buffer.concat(chunks).toString("utf8"));
          if (result.ok !== true) throw Error("terminal_claim_rejected");
          finish(null, result);
        } catch { finish(Error("terminal_claim_rejected")); }
      });
    });
    timer = setTimeout(() => { req.destroy(); finish(Error("terminal_claim_timeout")); }, 4_000);
    req.on("error", () => finish(Error("terminal_claim_failed")));
    req.end(body);
  });
}

async function redeemTerminalTicket(origin, token, ticket, windowId) {
  const result = await nativeTerminalRequest(origin, token, "claim", { ticket, window_id: windowId });
  if (!result.plan || result.plan.window_id !== windowId) throw Error("terminal_claim_rejected");
  return result.plan;
}

async function acknowledgeTerminalResult(origin, token, ticket, windowId, result) {
  return nativeTerminalRequest(origin, token, "result", { ticket, window_id: windowId, result });
}

/** `ps -axo pid=,ppid=` without blocking the main process. */
function listProcessTable(execFileImpl = execFile) {
  return new Promise((resolve, reject) => {
    execFileImpl("/bin/ps", ["-axo", "pid=,ppid="], { encoding: "utf8" }, (error, stdout) => {
      if (error) reject(error); else resolve(stdout);
    });
  });
}

function registerTerminalResourceIpc({ ipcMain, app, contextForSender, origin, getOwnerToken,
  spawn = (...args) => require("node-pty").spawn(...args),
  redeem = redeemTerminalTicket, acknowledge = acknowledgeTerminalResult, platform = process.platform,
  env = process.env, fileSystem = fs, kill = process.kill.bind(process),
  listProcesses = listProcessTable,
  windowsKill = killWindowsProcessTree, waitForPid = waitForTerminalPid,
  shells = createTerminalShells({ platform, env, fileSystem }), history = createTerminalHistory(),
  timers = { setTimeout, clearTimeout, setInterval, clearInterval } } = {}) {
  const registered = new WeakSet();
  const descendants = new WeakMap();
  // The process tree is read once, before the first signal (afterwards the
  // tree is gone); `ps` is a process start, so it never blocks the main
  // process: signals wait for the table when it is still being read.
  function descendantsOf(pid, table) {
    const all = new Map(), selected = [], seen = new Set([pid]);
    for (const row of String(table).split("\n")) {
      const match = row.trim().match(/^(\d+)\s+(\d+)$/);
      if (!match) continue;
      const child = Number(match[1]), parent = Number(match[2]);
      all.set(parent, [...(all.get(parent) || []), child]);
    }
    const pending = [...(all.get(pid) || [])];
    while (pending.length) {
      const child = pending.pop(); if (seen.has(child)) continue;
      seen.add(child); selected.push(child); pending.push(...(all.get(child) || []));
    }
    return selected;
  }
  function signalTree(pty, pid, signal, children) {
    let group = false;
    if (Number.isSafeInteger(pid) && pid > 0) {
      try { kill(-pid, signal); group = true; } catch { /* fall back to root */ }
    }
    for (const child of children) { try { kill(child, signal); } catch { /* already exited */ } }
    if (!group) pty.kill(signal);
  }
  function stop(pty, signal) {
    const pid = pty.pid;
    if (platform === "win32") { windowsKill(pid); pty.kill(); return; }
    if (!descendants.has(pty)) {
      let table;
      try { table = listProcesses(); } catch { table = ""; /* group/root cleanup remains available */ }
      descendants.set(pty, typeof table?.then === "function"
        ? Promise.resolve(table).then((value) => descendantsOf(pid, value), () => [])
        : descendantsOf(pid, table));
    }
    const known = descendants.get(pty);
    if (Array.isArray(known)) { signalTree(pty, pid, signal, known); return; }
    void known.then((children) => {
      if (descendants.get(pty) === known) descendants.set(pty, children);
      signalTree(pty, pid, signal, children);
    });
  }
  const manager = createTerminalResourceManager({ spawn, stop, timers,
    finalizeStop(pty) {
      const known = descendants.get(pty) || [];
      descendants.delete(pty);
      const killAll = (children) => {
        for (const child of children) {
          try { kill(child, "SIGKILL"); } catch { /* child may already have exited */ }
        }
      };
      if (Array.isArray(known)) killAll(known); else void known.then(killAll);
    },
    waitForPid: (pty, options) => platform === "win32" ? waitForPid(pty, options) : pty.pid,
    platform,
    processFolder(pty) {
      if (platform !== "linux") return null;
      try { return fileSystem.readlinkSync(`/proc/${pty.pid}/cwd`); } catch { return null; }
    },
    resolveLaunch(request) {
      const terminalEnv = { ...env, TERM: "xterm-256color", COLORTERM: "truecolor" };
      const place = request.preset === "shell" ? request.place : null;
      // A distribution's folder means nothing outside it.
      const placeInWsl = (id) => (place?.shell === id && place.folder.startsWith("/") ? place.folder : null);
      if (request.wsl) {
        const id = `wsl:${request.wsl}`, folder = placeInWsl(id) || request.cwd;
        // The folder is in the distribution: only its shell can look at it.
        return withFolderReports({ ...resolveWslTerminalCommand(request.preset, { distribution: request.wsl, folder },
          { platform, env, existsSync: fileSystem.existsSync }),
          shell: { id, label: `WSL: ${request.wsl}` },
          cwd: app.getPath("home"), startCwd: folder || "~", env: terminalEnv,
          integrationReason: "unsupported_launch" }, platform);
      }
      let command = request.preset === "shell" ? shells.launch(request.shell) : shells.launchClaude();
      const inWsl = command.shell?.id.startsWith("wsl:") ? placeInWsl(command.shell.id) : null;
      if (inWsl) command = { ...shells.launchWslFolder(command.shell.id, inWsl), startCwd: inWsl };
      const cwd = fileSystem.realpathSync((!inWsl && existingFolder(place)) || request.cwd || app.getPath("home"));
      if (!fileSystem.statSync(cwd).isDirectory()) throw Error("invalid_cwd");
      const launch = { ...command, cwd, env: terminalEnv };
      // An Agent's own terminal ends with the App: nobody asks for its folder.
      const reports = request.preset === "shell" && !request.id.startsWith("terminal-resource:");
      return prepareShellIntegration(reports ? withFolderReports(launch, platform) : launch,
        { preset: request.preset, platform });
    },
    emit(sender, kind, value) {
      if (sender.isDestroyed()) return;
      sender.send(kind === "data" ? "terminal:data" : "terminal:resource", value);
    },
    // Whatever ended it, the text is complete now: the next shell with this id adds a run of its own.
    onEnded(id, text) {
      if (id.startsWith("terminal-resource:")) return;
      if (text) history.save(text);
      history.settle(id);
    },
  });
  /** The folder a terminal was in before, on this computer and still there; else null. */
  function existingFolder(place) {
    if (!place || !(platform === "win32" ? /^[A-Za-z]:[\\/]/ : /^\//).test(place.folder)) return null;
    try { return fileSystem.statSync(place.folder).isDirectory() ? place.folder : null; } catch { return null; }
  }
  function owner(event) {
    const ctx = contextForSender(event);
    if (!ctx || event.sender !== ctx.win.webContents) return null;
    if (!event.senderFrame || event.senderFrame !== event.sender.mainFrame) return null;
    try { if (new URL(event.senderFrame.url).origin !== origin) return null; } catch { return null; }
    if (!registered.has(event.sender)) {
      registered.add(event.sender);
      event.sender.once("destroyed", () => {
        keepTexts(event.sender); manager.releaseHost(event.sender);
      });
    }
    return ctx;
  }
  /** The user's own terminals of a window: one per preset, and one for each
   *  further shell tab. An Agent's terminal has another kind of id. */
  function ownTerminal(ctx, id, preset) {
    if (typeof id !== "string") return false;
    const base = `terminal:${ctx.id}:`;
    if (preset !== "claude" && (id === `${base}shell`
      || (id.startsWith(`${base}shell:`) && TAB_NAME.test(id.slice(base.length + 6))))) return true;
    return preset !== "shell" && id === `${base}claude`;
  }
  function keepTexts(host) {
    for (const text of manager.textsToKeep(host)) {
      if (!text.id.startsWith("terminal-resource:")) history.save(text);
    }
  }
  ipcMain.handle("terminal:start", async (event, request) => {
    const ctx = owner(event);
    if (!ctx) return { ok: false, error: "unauthorized_sender" };
    const preset = request?.preset;
    if (!["shell", "claude"].includes(preset)) return { ok: false, error: "invalid_preset" };
    if (!ownTerminal(ctx, request.id, preset)) return { ok: false, error: "invalid_terminal" };
    const cols = Number.isInteger(request.cols) ? Math.min(500, Math.max(20, request.cols)) : 80;
    const rows = Number.isInteger(request.rows) ? Math.min(200, Math.max(5, request.rows)) : 24;
    const shell = typeof request.shell === "string" ? request.shell : undefined;
    // Where the shell of this terminal was last, in this run of the App or the one before.
    const place = manager.lastPlace(request.id, event.sender) || history.place(request.id);
    const result = await manager.open({ id: request.id, preset, shell, place, cwd: request.cwd, wsl: request.wsl, shared: true, cols, rows }, event.sender);
    if (result.ok && result.reused) {
      manager.human("resize", { terminal_id: request.id, generation: result.generation, cols, rows }, event.sender);
      // Reattaching a view does not launch or change the shell's cwd.
      let cursor = 0;
      do {
        const read = manager.human("read", { terminal_id: request.id, generation: result.generation, cursor }, event.sender);
        if (!read.ok) break;
        if (read.data && !event.sender.isDestroyed()) event.sender.send("terminal:data", {
          id: request.id, generation: result.generation, data: read.data,
        });
        cursor = read.next_cursor; if (!read.has_more) break;
      } while (!event.sender.isDestroyed());
    }
    return result;
  });
  for (const [channel, action] of [["terminal:write", "input"], ["terminal:resize", "resize"], ["terminal:stop", "close"]]) {
    ipcMain.on(channel, (event, id, a, b) => {
      const ctx = owner(event); if (!ctx) return;
      if (!ownTerminal(ctx, id)) return;
      manager.human(action, { terminal_id: id, data: a, cols: a, rows: b }, event.sender);
    });
  }
  ipcMain.on("terminal:forget", (event, id) => {
    const ctx = owner(event); if (!ctx || !ownTerminal(ctx, id)) return;
    manager.dropText(id, event.sender); history.forget(id);
  });
  ipcMain.handle("terminal:history", (event, id) => {
    const ctx = owner(event);
    if (!ctx || !ownTerminal(ctx, id)) return { ok: false, runs: [] };
    const answer = () => ({ ok: true, platform, runs: history.read(id) });
    // The shell of the closed window or of the last start may still write its last lines.
    return manager.whenEnded(id)?.then(answer) ?? answer();
  });
  ipcMain.handle("terminal:shells", async (event) =>
    owner(event) ? { ok: true, ...await shells.list() } : { ok: false, shells: [], default_shell: null, claude_shell: null });
  ipcMain.handle("terminal:set-claude-shell", (event, id) => {
    if (!owner(event)) return { ok: false };
    try { return { ok: shells.setClaude(id ?? null) }; } catch { return { ok: false }; }
  });
  // Asked without a value it answers the state.
  ipcMain.handle("terminal:keep-text", (event, keep) => {
    if (!owner(event)) return { ok: false, keep: false };
    const before = history.keeping();
    const ok = typeof keep !== "boolean" || history.setKeeping(keep);
    // What was written before the switch, or while it was off, is not kept later.
    if (history.keeping() !== before) manager.skipTexts();
    return { ok, keep: history.keeping() };
  });
  ipcMain.handle("terminal:set-default-shell", (event, id) => {
    if (!owner(event)) return { ok: false };
    try { return { ok: shells.setDefault(id) }; } catch { return { ok: false }; }
  });
  ipcMain.handle("terminal:resource", (event, action, request = {}) => {
    if (!owner(event)) return { ok: false, error: "unauthorized_sender" };
    if (!["list", "read", "input", "resize", "close", "share"].includes(action)) return { ok: false, error: "unsupported_action" };
    if (!request || typeof request !== "object" || (action !== "list"
      && (typeof request.generation !== "string" || !request.generation))) return { ok: false, error: "generation_required" };
    return manager.human(action, request, event.sender);
  });
  ipcMain.handle("terminal:agent-ticket", async (event, ticket) => {
    const ctx = owner(event);
    if (!ctx || typeof ticket !== "string" || !/^[0-9a-f]{64}$/.test(ticket)) return { ok: false, error: "unauthorized_sender" };
    try {
      const token = await getOwnerToken();
      const plan = await redeem(origin, token, ticket, ctx.id);
      if (!/^[0-9a-f]{64}$/.test(plan.result_ticket || "")) return { ok: false, error: "terminal_authority_unavailable" };
      const result = !owner(event) || plan.window_id !== ctx.id
        ? { ok: false, error: "terminal_host_unavailable" }
        : await manager.agent(plan, event.sender);
      // Completion travels native-to-worker with a separate one-use receipt.
      // The renderer never receives the owner token or this receipt ticket.
      await acknowledge(origin, token, plan.result_ticket, ctx.id, result);
      return result;
    } catch { return { ok: false, error: "terminal_result_unconfirmed", result_unconfirmed: true }; }

  });
  // Also kept while running, for a crash or a power cut.
  const timer = timers.setInterval(() => { manager.sweep(); keepTexts(); }, 30_000); timer?.unref?.();
  app.on("before-quit", () => { timers.clearInterval(timer); keepTexts(); manager.dispose(); });
  return manager;
}

module.exports = { registerTerminalResourceIpc, listProcessTable, redeemTerminalTicket, acknowledgeTerminalResult };
