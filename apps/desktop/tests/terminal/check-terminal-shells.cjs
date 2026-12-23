"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { createTerminalShells, parseWslDistributions } = require("../../main/terminal/terminal-shells");

const WINDOWS = "C:\\Windows\\System32";
const REG = [
  "", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Lxss\\{a}",
  "    DistributionName    REG_SZ    Ubuntu-24.04", "",
  "    DistributionName    REG_SZ    docker-desktop", "    DistributionName    REG_SZ    Debian", "",
].join("\r\n");
function windows({ installed = [], links = [], files = {}, directory = null, reg = REG, env = {} } = {}) {
  const present = new Set([`${WINDOWS}\\WindowsPowerShell\\v1.0\\powershell.exe`, `${WINDOWS}\\cmd.exe`, ...installed]);
  const calls = [];
  const fileSystem = {
    existsSync: (file) => present.has(file),
    lstatSync: (file) => { if (!links.includes(file)) throw Error("ENOENT"); return {}; },
    readFileSync: (file) => { if (!(file in files)) throw Error("ENOENT"); return files[file]; },
    mkdirSync() {}, writeFileSync: (file, text) => { files[file] = text; },
    renameSync: (from, to) => { files[to] = files[from]; delete files[from]; },
  };
  const shells = createTerminalShells({ platform: "win32", fileSystem, directory,
    env: { SystemRoot: "C:\\Windows", ProgramFiles: "C:\\Program Files", LOCALAPPDATA: "C:\\Users\\u\\AppData\\Local", ...env },
    execFileImpl: (file, args, options, done) => { calls.push([file, args, options]); done(reg === null ? Error("1") : null, reg || ""); } });
  return { shells, files, calls };
}

test("Windows lists PowerShell 7, Windows PowerShell, cmd, Git Bash and each WSL distribution", async () => {
  const { shells, calls } = windows({ installed: [
    "C:\\Program Files\\PowerShell\\7\\pwsh.exe", "C:\\Program Files\\Git\\bin\\bash.exe", `${WINDOWS}\\wsl.exe`,
  ] });
  const { shells: rows, default_shell: chosen } = await shells.list();
  assert.deepEqual(rows.map((row) => row.id), ["pwsh", "powershell", "cmd", "git-bash", "wsl:Ubuntu-24.04", "wsl:Debian"]);
  assert.deepEqual(rows.at(-1), { id: "wsl:Debian", label: "WSL: Debian" });
  assert.equal(chosen, "powershell", "nothing chosen: the shell terminals have always run");
  assert.equal(calls.length, 1); assert.equal(calls[0][0], `${WINDOWS}\\reg.exe`); assert.equal(calls[0][2].windowsHide, true);
});
test("without WSL no registry is read; without a distribution the list has none", async () => {
  const bare = windows();
  assert.deepEqual((await bare.shells.list()).shells.map((row) => row.id), ["powershell", "cmd"]);
  assert.equal(bare.calls.length, 0);
  const empty = windows({ installed: [`${WINDOWS}\\wsl.exe`], reg: null });
  assert.deepEqual((await empty.shells.list()).shells.map((row) => row.id), ["powershell", "cmd"]);
  assert.deepEqual(parseWslDistributions("    DistributionName    REG_SZ    -e calc\r\n"), []);
});
test("a Store PowerShell and a Git found through PATH are shells too", async () => {
  const store = "C:\\Users\\u\\AppData\\Local\\Microsoft\\WindowsApps\\pwsh.exe";
  const { shells } = windows({ links: [store], installed: ["D:\\tools\\Git\\cmd\\git.exe", "D:\\tools\\Git\\bin\\bash.exe"],
    env: { Path: "relative;D:\\tools\\Git\\cmd" } });
  assert.equal(shells.launch("pwsh").command, store);
  const git = shells.launch("git-bash");
  assert.equal(git.command, "D:\\tools\\Git\\bin\\bash.exe"); assert.deepEqual(git.args, ["--login", "-i"]);
  assert.equal(git.useConpty, true);
});
test("only known ids start a shell; anything else runs the default", () => {
  const { shells } = windows({ installed: [`${WINDOWS}\\wsl.exe`] });
  assert.deepEqual(shells.launch("wsl:Debian").args, ["-d", "Debian"]);
  for (const id of ["C:\\evil.exe", "wsl:-e calc", "wsl:a b", "git-bash", "", undefined, 7]) {
    assert.equal(shells.launch(id).shell.id, "powershell", String(id));
    assert.equal(shells.setDefault(id), false);
  }
});
test("the default shell is remembered, and a removed one falls back", async () => {
  const files = {};
  const first = windows({ files, directory: "C:\\data" });
  assert.equal(first.shells.setDefault("cmd"), true);
  assert.equal(first.shells.launch().shell.id, "cmd");
  assert.equal(first.shells.launch("powershell").shell.id, "powershell", "a tab's own shell wins");
  const second = windows({ files, directory: "C:\\data" });
  assert.equal((await second.shells.list()).default_shell, "cmd");
  for (const name of Object.keys(files)) files[name] = JSON.stringify({ version: 1, shell: "git-bash" });
  const third = windows({ files, directory: "C:\\data" });
  assert.equal(third.shells.launch().shell.id, "powershell");
  assert.equal((await third.shells.list()).default_shell, "powershell");
});
test("macOS and Linux list the shells of /etc/shells once each, SHELL first", async () => {
  const present = ["/bin/zsh", "/bin/bash", "/usr/bin/bash", "/opt/homebrew/bin/bash", "/usr/bin/tmux", "/opt/homebrew/bin/fish"];
  const shells = createTerminalShells({ platform: "darwin", env: { SHELL: "/bin/zsh", PATH: "/usr/bin:/opt/homebrew/bin" }, fileSystem: {
    existsSync: (file) => present.includes(file),
    realpathSync: (file) => file === "/usr/bin/bash" ? "/bin/bash" : file,
    readFileSync: (file) => { if (file !== "/etc/shells") throw Error("ENOENT");
      return "# shells\n/bin/bash\n/usr/bin/bash\n/bin/zsh\n/opt/homebrew/bin/bash\n/usr/bin/tmux\n/bin/missing\n"; },
  } });
  const { shells: rows, default_shell: chosen } = await shells.list();
  assert.deepEqual(rows, [
    { id: "/bin/zsh", label: "zsh" }, { id: "/bin/bash", label: "bash (/bin/bash)" },
    { id: "/opt/homebrew/bin/bash", label: "bash (/opt/homebrew/bin/bash)" }, { id: "/opt/homebrew/bin/fish", label: "fish" },
  ]);
  assert.equal(chosen, "/bin/zsh");
  assert.deepEqual(shells.launch(), { command: "/bin/zsh", args: ["-l"], useConpty: false, shell: { id: "/bin/zsh", label: "zsh" } });
  assert.equal(shells.launch("/usr/bin/tmux").command, "/bin/zsh");
});
