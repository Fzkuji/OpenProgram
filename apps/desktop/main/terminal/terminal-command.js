"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");

function existingAbsolute(value, existsSync, pathApi = path) {
  return typeof value === "string"
    && pathApi.isAbsolute(value)
    && existsSync(value)
    ? value
    : null;
}

function resolveWindowsShell(env, existsSync) {
  const systemRoot = env.SystemRoot || env.SYSTEMROOT || "C:\\Windows";
  const powershell = existingAbsolute(
    path.win32.join(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
    existsSync,
    path.win32,
  );
  if (powershell) return { command: powershell, kind: "powershell" };
  const comspec = existingAbsolute(env.ComSpec || env.COMSPEC, existsSync, path.win32);
  if (comspec) return { command: comspec, kind: "cmd" };
  return { command: "powershell.exe", kind: "powershell" };
}

/** The name that starts `program` in PowerShell without a script file.
 * npm puts program.ps1 beside program.cmd; PowerShell prefers the .ps1 and
 * the default execution policy refuses it. */
function windowsProgramName(program, env, existsSync) {
  const searchPath = Object.entries(env).find(([name]) => name.toUpperCase() === "PATH")?.[1] || "";
  for (const entry of searchPath.split(";")) {
    const folder = entry.trim().replace(/^"(.*)"$/, "$1");
    if (!path.win32.isAbsolute(folder)) continue;
    for (const extension of [".exe", ".cmd"]) {
      if (existsSync(path.win32.join(folder, program + extension))) return program + extension;
    }
  }
  return program;
}

function resolveTerminalCommand(
  preset,
  {
    platform = process.platform,
    env = process.env,
    existsSync = fs.existsSync,
  } = {},
) {
  if (preset !== "shell" && preset !== "claude") {
    throw new Error(`unsupported terminal preset: ${preset}`);
  }
  if (platform === "win32") {
    const shell = resolveWindowsShell(env, existsSync);
    if (shell.kind === "cmd") {
      return {
        command: shell.command,
        args: preset === "claude" ? ["/d", "/k", "claude"] : ["/d"],
        useConpty: true,
      };
    }
    return {
      command: shell.command,
      args: preset === "claude"
        ? ["-NoLogo", "-NoExit", "-Command", windowsProgramName("claude", env, existsSync)]
        : ["-NoLogo"],
      useConpty: true,
    };
  }
  const defaults = platform === "darwin"
    ? ["/bin/zsh", "/bin/bash", "/bin/sh"]
    : ["/bin/bash", "/bin/sh"];
  const command = existingAbsolute(env.SHELL, existsSync)
    || defaults.find((candidate) => existsSync(candidate));
  if (!command) throw new Error("No usable terminal shell found; configure SHELL with an installed absolute path");
  return {
    command,
    args: preset === "claude" ? ["-l", "-i", "-c", "exec claude"] : ["-l"],
    useConpty: false,
  };
}

const WSL_DISTRIBUTION = /^[A-Za-z0-9_][A-Za-z0-9._-]*$/;

/** A terminal in a folder of a WSL distribution: its user's login shell there.
 * The folder is an argument of the shell line, never part of its text. */
function resolveWslTerminalCommand(
  preset,
  { distribution, folder },
  {
    platform = process.platform,
    env = process.env,
    existsSync = fs.existsSync,
  } = {},
) {
  if (preset !== "shell" && preset !== "claude") {
    throw new Error(`unsupported terminal preset: ${preset}`);
  }
  if (platform !== "win32") throw new Error("WSL exists on Windows only");
  if (typeof distribution !== "string" || !WSL_DISTRIBUTION.test(distribution)) throw new Error("invalid WSL distribution");
  if (folder && (typeof folder !== "string" || !folder.startsWith("/") || folder.includes("\0"))) throw new Error("invalid_cwd");
  const systemRoot = env.SystemRoot || env.SYSTEMROOT || "C:\\Windows";
  const command = existingAbsolute(path.win32.join(systemRoot, "System32", "wsl.exe"), existsSync, path.win32) || "wsl.exe";
  const start = preset === "claude" ? "-l -i -c 'exec claude'" : "-l";
  return {
    command,
    args: ["--distribution", distribution, "--exec", "sh", "-c",
      `cd "\${1:-$HOME}" || cd; exec "\${SHELL:-/bin/sh}" ${start}`, "sh", folder || ""],
    useConpty: true,
  };
}

async function waitForTerminalPid(
  terminal,
  {
    timeoutMs = 3_000,
    pollMs = 10,
    now = Date.now,
    delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds)),
  } = {},
) {
  const deadline = now() + timeoutMs;
  while (!Number.isInteger(terminal?.pid) || terminal.pid <= 0) {
    if (now() >= deadline) return null;
    await delay(pollMs);
  }
  return terminal.pid;
}

function killWindowsProcessTree(
  pid,
  {
    platform = process.platform,
    env = process.env,
    spawnImpl = spawn,
  } = {},
) {
  if (platform !== "win32" || !Number.isInteger(pid) || pid <= 0) return false;
  const systemRoot = env.SystemRoot || env.SYSTEMROOT || "C:\\Windows";
  const taskkill = path.win32.join(systemRoot, "System32", "taskkill.exe");
  try {
    const child = spawnImpl(taskkill, ["/F", "/T", "/PID", String(pid)], {
      windowsHide: true,
      stdio: "ignore",
    });
    child.on?.("error", () => {});
    child.unref?.();
    return true;
  } catch (_error) {
    return false;
  }
}

module.exports = {
  killWindowsProcessTree,
  resolveTerminalCommand,
  resolveWslTerminalCommand,
  waitForTerminalPid,
  windowsProgramName,
};
