"use strict";
// The shells a terminal can run: found on this computer, named by an id.
// The renderer and the Agent only pass ids; a path never comes from them.

const fs = require("node:fs");
const path = require("node:path");
const { execFile } = require("node:child_process");
const { text } = require("../app-language");
const { resolveTerminalCommand, resolveWslTerminalCommand, windowsProgramName } = require("./terminal-command");

const FILE_NAME = "terminal-shell.json";
const WSL_KEY = "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Lxss";
const WSL_NAME = /^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
// Distributions that hold another program's service, not a user's shell.
const WSL_SERVICE = /^(docker-desktop|rancher-desktop|podman-)/;
// /etc/shells also lists programs such as tmux, git-shell and nologin.
const UNIX_SHELLS = new Set(["bash", "zsh", "fish", "sh", "dash", "ksh", "mksh", "tcsh", "csh", "nu", "pwsh", "xonsh"]);
// Shells people install without an entry in /etc/shells.
const UNIX_ON_PATH = ["fish", "nu", "pwsh"];

function searchFolders(env, windows) {
  const value = Object.entries(env).find(([name]) => (windows ? name.toUpperCase() : name) === "PATH")?.[1] || "";
  const api = windows ? path.win32 : path.posix;
  return value.split(windows ? ";" : ":")
    .map((entry) => entry.trim().replace(/^"(.*)"$/, "$1"))
    .filter((entry) => api.isAbsolute(entry));
}

function windowsShells(env, exists) {
  const join = path.win32.join;
  const folders = searchFolders(env, true);
  const first = (candidates) => candidates.find((candidate) => path.win32.isAbsolute(candidate) && exists(candidate));
  const under = (roots, ...parts) => roots.filter(Boolean).map((root) => join(root, ...parts));
  const programs = [env.ProgramFiles || "C:\\Program Files", env.ProgramW6432];
  const systemRoot = env.SystemRoot || env.SYSTEMROOT || "C:\\Windows";
  const rows = [];
  const add = (id, label, command, args) => { if (command) rows.push({ id, label, command, args }); };
  add("pwsh", "PowerShell 7", first([
    ...under(folders, "pwsh.exe"),
    ...under(programs, "PowerShell", "7", "pwsh.exe"),
    ...under([env.LOCALAPPDATA], "Microsoft", "WindowsApps", "pwsh.exe"),
  ]), ["-NoLogo"]);
  add("powershell", "Windows PowerShell",
    first([join(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")]), ["-NoLogo"]);
  add("cmd", text("Command Prompt", "命令提示符"),
    first([join(systemRoot, "System32", "cmd.exe"), env.ComSpec || env.COMSPEC || ""]), ["/d"]);
  const gitRoots = folders.filter((folder) => exists(join(folder, "git.exe")))
    .flatMap((folder) => [join(folder, ".."), join(folder, "..", "..")]);
  add("git-bash", "Git Bash", first([
    (env.OPENPROGRAM_GIT_BASH_PATH || "").trim().replace(/^"(.*)"$/, "$1"),
    ...under(programs, "Git", "bin", "bash.exe"),
    ...under([env.LOCALAPPDATA], "Programs", "Git", "bin", "bash.exe"),
    ...under(gitRoots, "bin", "bash.exe"),
  ]), ["--login", "-i"]);
  return rows;
}

function unixShells(env, exists, fileSystem) {
  let listed = "";
  try { listed = String(fileSystem.readFileSync("/etc/shells", "utf8")); } catch { /* not every system has it */ }
  const candidates = [
    env.SHELL || "",
    ...listed.split("\n").map((line) => line.replace(/#.*/, "").trim()),
    ...UNIX_ON_PATH.flatMap((name) => searchFolders(env, false).map((folder) => path.posix.join(folder, name))),
  ];
  const rows = [], seen = new Set();
  for (const command of candidates) {
    const name = path.posix.basename(command);
    if (!path.posix.isAbsolute(command) || !UNIX_SHELLS.has(name) || !exists(command)) continue;
    let real = command;
    try { real = fileSystem.realpathSync(command); } catch { /* the path itself identifies it */ }
    // /bin/bash and /usr/bin/bash can be one file; sh and dash stay two shells.
    const key = `${name}\0${real}`;
    if (seen.has(key)) continue;
    seen.add(key);
    rows.push({ id: command, label: name, command, args: ["-l"] });
  }
  return rows.map((row) => rows.some((other) => other !== row && other.label === row.label)
    ? { ...row, label: `${row.label} (${row.command})` } : row);
}

/** The arguments that run Claude Code in a shell. Where the shell can, it stays
 * open afterwards, so that what Claude Code printed last can be read. */
function claudeArguments(row, { env, existsSync }) {
  const name = row.id.startsWith("/") ? path.posix.basename(row.id) : row.id;
  if (name === "powershell") return ["-NoLogo", "-NoExit", "-Command", windowsProgramName("claude", env, existsSync)];
  if (name === "pwsh") return ["-NoLogo", "-NoExit", "-Command", row.id === "pwsh" ? windowsProgramName("claude", env, existsSync) : "claude"];
  if (name === "cmd") return ["/d", "/k", "claude"];
  if (name === "git-bash") return ["--login", "-i", "-c", "claude; exec bash --login -i"];
  if (name === "nu") return ["-l", "-i", "-c", "claude"];
  // csh and tcsh take -l only alone, and read their start files with -i.
  if (name === "csh" || name === "tcsh") return ["-i", "-c", "exec claude"];
  return ["-l", "-i", "-c", "exec claude"];
}

/** The names in `reg query ... /v DistributionName`, without starting WSL. */
function parseWslDistributions(output) {
  const names = [];
  for (const line of String(output).split(/\r?\n/)) {
    const name = line.match(/^\s+DistributionName\s+REG_SZ\s+(.+?)\s*$/)?.[1];
    if (name && WSL_NAME.test(name) && !WSL_SERVICE.test(name) && !names.includes(name)) names.push(name);
  }
  return names;
}

function createTerminalShells({ platform = process.platform, env = process.env, fileSystem = fs,
  directory = null, execFileImpl = execFile } = {}) {
  const windows = platform === "win32";
  const file = directory && path.join(directory, FILE_NAME);
  const systemRoot = env.SystemRoot || env.SYSTEMROOT || "C:\\Windows";
  let saved = null, savedForClaude = null;
  if (file) {
    try {
      const value = JSON.parse(fileSystem.readFileSync(file, "utf8"));
      if (value?.version === 1 && typeof value.shell === "string") saved = value.shell;
      if (value?.version === 1 && typeof value.claude_shell === "string") savedForClaude = value.claude_shell;
    } catch { /* none was chosen */ }
  }
  function store(shell, claudeShell) {
    if (file) {
      fileSystem.mkdirSync(directory, { recursive: true });
      const staged = `${file}.tmp-${process.pid}`;
      fileSystem.writeFileSync(staged, `${JSON.stringify({ version: 1, ...(shell ? { shell } : {}),
        ...(claudeShell ? { claude_shell: claudeShell } : {}) })}\n`, "utf8");
      fileSystem.renameSync(staged, file);
    }
    saved = shell; savedForClaude = claudeShell;
  }
  // A Store PowerShell is an app execution alias, which stat cannot follow.
  function exists(candidate) {
    if (fileSystem.existsSync(candidate)) return true;
    if (!windows) return false;
    try { fileSystem.lstatSync(candidate); return true; } catch { return false; }
  }
  const installed = () => windows ? windowsShells(env, exists) : unixShells(env, exists, fileSystem);
  const wslProgram = () => {
    const program = path.win32.join(systemRoot, "System32", "wsl.exe");
    return windows && exists(program) ? program : null;
  };
  const wslShell = (name, command) => ({ id: `wsl:${name}`, label: `WSL: ${name}`, command, args: ["-d", name] });
  function find(id, rows = installed()) {
    if (typeof id !== "string" || !id) return null;
    if (id.startsWith("wsl:")) {
      const name = id.slice(4), command = wslProgram();
      return command && WSL_NAME.test(name) ? wslShell(name, command) : null;
    }
    return rows.find((row) => row.id === id) || null;
  }
  /** The shell a terminal runs when no shell was chosen. */
  function system(rows) {
    const launch = resolveTerminalCommand("shell", { platform, env, existsSync: fileSystem.existsSync });
    const same = (row) => windows ? row.command.toLowerCase() === launch.command.toLowerCase() : row.command === launch.command;
    const known = rows.find(same);
    const name = (windows ? path.win32 : path.posix).basename(launch.command);
    return { ...launch, shell: known ? { id: known.id, label: known.label } : { id: launch.command, label: name } };
  }
  function wslDistributions() {
    if (!wslProgram()) return Promise.resolve([]);
    return new Promise((resolve) => {
      try {
        execFileImpl(path.win32.join(systemRoot, "System32", "reg.exe"),
          ["query", WSL_KEY, "/s", "/v", "DistributionName"],
          { encoding: "utf8", windowsHide: true, timeout: 5_000 },
          // reg exits with 1 when WSL has no distribution.
          (error, stdout) => resolve(error ? [] : parseWslDistributions(stdout)));
      } catch { resolve([]); }
    });
  }
  return {
    /** Every shell to choose from, the one a new terminal runs, and the one
     *  chosen for Claude Code; null runs it in the system's shell. */
    async list() {
      const rows = installed(), command = wslProgram();
      const names = await wslDistributions();
      const all = [...rows, ...names.map((name) => wslShell(name, command))];
      let current = all.find((row) => row.id === saved)?.id ?? null;
      if (!current) { try { current = system(rows).shell.id; } catch { /* no shell at all */ } }
      return { shells: all.map(({ id, label }) => ({ id, label })), default_shell: current,
        claude_shell: all.find((row) => row.id === savedForClaude)?.id ?? null };
    },
    setDefault(id) {
      if (!find(id)) return false;
      store(id, savedForClaude);
      return true;
    },
    /** The shell Claude Code starts in; null leaves it to the system's again. */
    setClaude(id) {
      if (id !== null && !find(id)) return false;
      store(saved, id);
      return true;
    },
    /** How to start Claude Code: in the shell chosen for it, else in the system's. */
    launchClaude() {
      const row = find(savedForClaude, savedForClaude ? installed() : []);
      if (!row) return resolveTerminalCommand("claude", { platform, env, existsSync: fileSystem.existsSync });
      const shell = { id: row.id, label: row.label };
      if (row.id.startsWith("wsl:")) {
        // In the Windows folder the terminal starts in, which the distribution mounts.
        return { command: row.command, useConpty: true, shell,
          args: ["-d", row.id.slice(4), "--exec", "sh", "-c", "exec \"${SHELL:-/bin/sh}\" -l -i -c 'exec claude'"] };
      }
      return { command: row.command, useConpty: windows, shell, args: claudeArguments(row, { env, existsSync: exists }) };
    },
    /** What to start: the asked shell, else the chosen default, else the
     *  system's. A shell that was uninstalled never leaves a tab unusable. */
    launch(id) {
      const rows = id || saved ? installed() : [];
      const row = find(id, rows) || find(saved, rows);
      if (!row) return system(installed());
      return { command: row.command, args: [...row.args], useConpty: windows, shell: { id: row.id, label: row.label } };
    },
    /** A distribution's shell in one of its own folders, or in the home folder where that is gone. */
    launchWslFolder(id, folder) {
      const row = find(id);
      return { ...resolveWslTerminalCommand("shell", { distribution: row.id.slice(4), folder },
        { platform, env, existsSync: fileSystem.existsSync }), shell: { id: row.id, label: row.label } };
    },
  };
}

module.exports = { createTerminalShells, parseWslDistributions, FILE_NAME };
