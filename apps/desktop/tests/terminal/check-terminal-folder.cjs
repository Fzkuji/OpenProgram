"use strict";
// The folder a shell reports, and the next start of its terminal there; the
// switch that keeps nothing, and the encryption of what is kept.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const path = require("node:path");
const { createFolderReports, reportedFolder, withFolderReports } = require("../../main/terminal/terminal-folder");
const { createTerminalHistory } = require("../../main/terminal/terminal-history");
const { createTerminalShells } = require("../../main/terminal/terminal-shells");
const { createTextCipher } = require("../../main/terminal/terminal-text-cipher");
const { registerTerminalResourceIpc } = require("../../main/terminal/terminal-resource-ipc");

const report = (folder) => `\x1b]9;9;${folder}\x07`;

test("a prompt's report is read in one piece or several", () => {
  const reports = createFolderReports({ platform: "win32", shell: "powershell" });
  assert.equal(reports.folder(), null);
  reports.feed(`text${report("C:\\work")}PS> `);
  assert.equal(reports.folder(), "C:\\work");
  for (const character of `\x1b]0;title\x07\x1b]9;9;D:\\my files\x1b\\`) reports.feed(character);
  assert.equal(reports.folder(), "D:\\my files");
  reports.feed("plain output"); reports.feed(report("\\\\server\\share"));
  assert.equal(reports.folder(), "D:\\my files", "a network folder is never taken");
});
test("each shell's way to write a folder", () => {
  const on = (platform, value, shell) => reportedFolder(value, { platform, shell });
  assert.equal(on("win32", "/c/Users/me", "git-bash"), "C:\\Users\\me");
  assert.equal(on("win32", "/c", "git-bash"), "C:\\");
  assert.equal(on("win32", "/usr/bin", "git-bash"), null);
  assert.equal(on("win32", '"C:\\a b"'), "C:\\a b");
  assert.equal(on("win32", "/home/me", "wsl:Debian"), "/home/me");
  assert.equal(on("darwin", "file://mac.local/Users/me/my%20work"), "/Users/me/my work");
  assert.equal(on("linux", "relative"), null);
  assert.equal(on("linux", "file:///%zz"), null);
});
test("only the prompt of a shell on Windows is asked to report", () => {
  const launch = (id, env = {}, platform = "win32") => withFolderReports({ command: "x", args: ["-NoLogo"], env, shell: { id } }, platform);
  assert.deepEqual(launch("powershell").args.slice(0, 3), ["-NoLogo", "-NoExit", "-Command"]);
  assert.equal(launch("cmd", { PROMPT: "$t$g" }).env.PROMPT, "$e]9;9;$p$e\\$t$g");
  assert.match(launch("git-bash").env.PROMPT_COMMAND, /9;9;%s/);
  assert.match(launch("git-bash", { PROMPT_COMMAND: "mine; " }).env.PROMPT_COMMAND, /^mine; printf .*9;9;%s/, "the user's own comes first");
  assert.match(launch("wsl:Debian", { PROMPT_COMMAND: "mine" }).env.PROMPT_COMMAND, /^printf/);
  assert.equal(launch("wsl:Debian", { WSLENV: "A/p" }).env.WSLENV, "A/p:PROMPT_COMMAND/u");
  assert.deepEqual(launch("/bin/bash", {}, "linux").env, {});
});

function disk(folders = []) {
  const files = new Map(), missing = () => { throw Error("ENOENT"); };
  return { files,
    mkdirSync() {}, readdirSync: () => [...files.keys()].filter((file) => path.basename(path.dirname(file)) === "text").map((file) => path.basename(file)),
    readFileSync: (file) => files.get(file) ?? missing(), writeFileSync: (file, text) => { files.set(file, text); },
    renameSync: (from, to) => { files.set(to, files.get(from)); files.delete(from); },
    statSync: (file) => folders.includes(file) ? { isDirectory: () => true } : files.has(file) ? { mtimeMs: 1, isDirectory: () => false } : missing(),
    unlinkSync: (file) => { if (!files.delete(file)) missing(); },
    existsSync: () => true, lstatSync: () => ({}), realpathSync: (file) => file,
  };
}
const DIRECTORY = path.join("data", "text");
function app(t, files, { platform = "win32", env = { SystemRoot: "C:\\Windows" }, cipher = null, folders = [], links = {} } = {}) {
  const handlers = new Map(), listeners = new Map(), pties = [], electron = new EventEmitter();
  electron.getPath = () => (platform === "win32" ? "C:\\home" : "/home/me");
  const sender = new EventEmitter(); Object.assign(sender, { isDestroyed: () => false, send() {}, mainFrame: { url: "http://127.0.0.1:18100/" } });
  const event = { sender, senderFrame: sender.mainFrame }, ctx = { id: "main", win: { webContents: sender } };
  const fileSystem = { ...files, statSync: (file) => ({ isDirectory: () => folders.includes(file) || file === electron.getPath() }),
    readlinkSync: (link) => links[link] ?? (() => { throw Error("ENOENT"); })() };
  registerTerminalResourceIpc({
    ipcMain: { handle: (name, fn) => handlers.set(name, fn), on: (name, fn) => listeners.set(name, fn) },
    app: electron, contextForSender: () => ctx, origin: "http://127.0.0.1:18100", getOwnerToken: () => "", fileSystem, platform, env,
    shells: createTerminalShells({ platform, env, fileSystem, directory: "data" }),
    history: createTerminalHistory({ directory: DIRECTORY, fileSystem: files, cipher }),
    kill() {}, listProcesses: () => "", windowsKill() {}, waitForPid: async (pty) => pty.pid,
    timers: { setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {} },
    spawn(command, args, options) {
      const pty = { pid: 900 + pties.length, command, args, options, onData(fn) { this.output = fn; }, onExit(fn) { this.exit = fn; },
        write() {}, resize() {}, kill() { this.exit({ exitCode: 0 }); } };
      pties.push(pty); return pty;
    },
  });
  t.after(() => electron.emit("before-quit"));
  return { pties, quit: () => electron.emit("before-quit"), call: (channel, ...args) => handlers.get(channel)(event, ...args),
    send: (channel, ...args) => listeners.get(channel)(event, ...args),
    start: (extra = {}) => handlers.get("terminal:start")(event, { id: "terminal:main:shell", preset: "shell", cwd: "C:\\project", ...extra }) };
}
const used = (f, output) => { f.send("terminal:write", "terminal:main:shell", "x\r"); f.pties.at(-1).output(output); };

test("a terminal starts again in the folder its shell was in, while that exists", async (t) => {
  const files = disk(), folders = ["C:\\project", "C:\\project\\src"];
  const first = app(t, files, { folders });
  assert.equal((await first.start()).start_cwd, "C:\\project");
  used(first, `${report("C:\\project\\src")}PS> `); first.quit();
  const second = app(t, files, { folders });
  assert.equal((await second.start()).start_cwd, "C:\\project\\src");
  assert.equal(second.pties[0].options.cwd, "C:\\project\\src");
  // Restart begins anew, in the project's folder.
  second.send("terminal:stop", "terminal:main:shell"); second.send("terminal:forget", "terminal:main:shell");
  assert.equal((await second.start()).start_cwd, "C:\\project");
  used(second, `${report("C:\\project\\src")}PS> `); second.quit();
  assert.equal((await app(t, files, { folders: ["C:\\project"] }).start()).start_cwd, "C:\\project", "the folder is gone");
});
test("a shell that ended in this run of the App starts again where it was", async (t) => {
  const f = app(t, disk(), { folders: ["C:\\project", "C:\\other"] });
  await f.start(); f.pties[0].output(report("C:\\other")); f.pties[0].exit({ exitCode: 0 });
  assert.equal((await f.start()).start_cwd, "C:\\other");
});
test("a distribution's folder is used only by the shell of that distribution", async (t) => {
  const files = disk(), options = { folders: ["C:\\project"] };
  const first = app(t, files, options);
  await first.start({ cwd: "/home/me/app", wsl: "Debian" });
  assert.match(first.pties[0].options.env.WSLENV, /PROMPT_COMMAND/);
  used(first, report("/home/me/app/src")); first.quit();
  const again = app(t, files, options);
  assert.equal((await again.start({ cwd: "/home/me/app", wsl: "Debian" })).start_cwd, "/home/me/app/src");
  const named = app(t, files, options);
  assert.equal((await named.start({ shell: "wsl:Debian" })).start_cwd, "/home/me/app/src");
  assert.equal(named.pties[0].args.at(-1), "/home/me/app/src");
  assert.equal((await app(t, files, options).start()).start_cwd, "C:\\project");
});
test("on Linux the process itself names its folder", async (t) => {
  const files = disk(), env = { SHELL: "/bin/bash" }, folders = ["/project", "/srv"];
  const first = app(t, files, { platform: "linux", env, folders, links: { "/proc/900/cwd": "/srv" } });
  await first.start({ cwd: "/project" });
  assert.deepEqual(first.pties[0].args, ["-l"]);
  used(first, "$ "); first.quit();
  assert.equal((await app(t, files, { platform: "linux", env, folders }).start({ cwd: "/project" })).start_cwd, "/srv");
});
test("a folder of another computer, reported through ssh, is not taken", async (t) => {
  const reports = createFolderReports({ platform: "darwin", shell: "bash", host: "Mac.local" });
  reports.feed("\x1b]7;file://mac/Users/me\x07"); reports.feed("\x1b]7;file://server/home/bob\x07");
  assert.equal(reports.folder(), "/Users/me");
  reports.feed("\x1b]7;file:///tmp\x07"); assert.equal(reports.folder(), "/tmp");
  // On Linux the process is right, whatever the output says, and up to the line that ends it.
  const files = disk(), links = { "/proc/900/cwd": "/project" }, options = { platform: "linux", env: { SHELL: "/bin/bash" }, folders: ["/project", "/srv", "/home/bob"], links };
  const f = app(t, files, options);
  await f.start({ cwd: "/project" }); used(f, "\x1b]7;file:///home/bob\x07$ ");
  links["/proc/900/cwd"] = "/srv"; used(f, "exit\r\n");
  delete links["/proc/900/cwd"]; f.pties[0].exit({ exitCode: 0 });
  assert.equal((await f.start({ cwd: "/project" })).start_cwd, "/srv"); f.quit();
  assert.equal((await app(t, files, options).start({ cwd: "/project" })).start_cwd, "/srv");
});
test("with the switch off nothing is kept, and what was kept is deleted", async (t) => {
  const files = disk(), folders = ["C:\\project", "C:\\other"];
  const first = app(t, files, { folders });
  await first.start(); used(first, `${report("C:\\other")}secret`); first.quit();
  assert.equal(files.readdirSync().length, 1);
  const second = app(t, files, { folders });
  assert.deepEqual(second.call("terminal:keep-text"), { ok: true, keep: true });
  assert.deepEqual(second.call("terminal:keep-text", false), { ok: true, keep: false });
  assert.equal(files.readdirSync().length, 0);
  assert.equal((await second.start()).start_cwd, "C:\\project");
  used(second, "secret"); second.quit();
  const third = app(t, files, { folders });
  assert.equal(files.readdirSync().length, 0);
  assert.deepEqual(third.call("terminal:keep-text"), { ok: true, keep: false });
  assert.deepEqual(third.call("terminal:history", "terminal:main:shell").runs, []);
  assert.deepEqual(third.call("terminal:keep-text", true), { ok: true, keep: true });
});
test("on Windows the kept text is encrypted; without a key it is kept as it is", async (t) => {
  let available = true;
  const storage = { isEncryptionAvailable: () => available, encryptString: (text) => Buffer.from(text).map((byte) => byte ^ 0x5a),
    decryptString: (data) => Buffer.from(data).map((byte) => byte ^ 0x5a).toString() };
  const files = disk(), folders = ["C:\\project"], cipher = createTextCipher({ storage, platform: "win32" });
  const first = app(t, files, { folders, cipher });
  await first.start(); used(first, "secret 文字\r\n"); first.quit();
  const [stored] = [...files.files].filter(([file]) => file.startsWith(DIRECTORY)).map(([, text]) => text);
  assert.doesNotMatch(stored, /secret|terminal:main/);
  assert.equal(app(t, files, { folders, cipher }).call("terminal:history", "terminal:main:shell").runs[0].text, "secret 文字\r\n");
  assert.deepEqual(app(t, files, { folders }).call("terminal:history", "terminal:main:shell").runs, []);
  available = false;
  const plain = app(t, files, { folders, cipher });
  await plain.start(); used(plain, "open"); plain.quit();
  assert.match([...files.files].find(([file]) => file.startsWith(DIRECTORY))[1], /open/);
  for (const platform of ["darwin", "linux"]) assert.equal(createTextCipher({ storage, platform }), null, "no keychain, no password store");
});
test("Claude Code starts in the shell chosen for it", async (t) => {
  const files = disk(), env = { SystemRoot: "C:\\Windows", Path: "C:\\npm", ProgramFiles: "C:\\Program Files" };
  const open = (f) => f.start({ id: "terminal:main:claude", preset: "claude" });
  const first = app(t, files, { env, folders: ["C:\\project"] });
  await open(first);
  assert.deepEqual(first.pties[0].args.slice(0, 3), ["-NoLogo", "-NoExit", "-Command"]);
  assert.deepEqual(first.call("terminal:set-claude-shell", "C:\\evil.exe"), { ok: false });
  assert.deepEqual(first.call("terminal:set-default-shell", "cmd"), { ok: true });
  for (const [id, args] of [["cmd", ["/d", "/k", "claude"]], ["git-bash", ["--login", "-i", "-c", "claude; exec bash --login -i"]],
    ["wsl:Debian", ["-d", "Debian", "--exec", "sh", "-c", "exec \"${SHELL:-/bin/sh}\" -l -i -c 'exec claude'"]]]) {
    assert.deepEqual(first.call("terminal:set-claude-shell", id), { ok: true });
    const next = app(t, files, { env, folders: ["C:\\project"] });
    const opened = await open(next);
    assert.equal(opened.shell.id, id); assert.deepEqual(next.pties[0].args, args);
    await next.start(); assert.match(next.pties[1].command, /cmd\.exe$/, "other terminals keep their own default");
  }
  assert.deepEqual(first.call("terminal:set-claude-shell", null), { ok: true });
  const last = app(t, files, { env, folders: ["C:\\project"] });
  await open(last); assert.match(last.pties[0].command, /powershell\.exe$/);
});
test("Claude Code in the shells of macOS and Linux", () => {
  const present = ["/bin/zsh", "/bin/tcsh", "/usr/bin/nu", "/usr/bin/pwsh"];
  const shells = createTerminalShells({ platform: "linux", env: { SHELL: "/bin/zsh", PATH: "/usr/bin" }, fileSystem: {
    existsSync: (file) => present.includes(file), realpathSync: (file) => file, readFileSync: () => "/bin/tcsh\n" } });
  const args = (id) => { assert.equal(shells.setClaude(id), true, id); return shells.launchClaude().args; };
  assert.deepEqual(args("/bin/zsh"), ["-l", "-i", "-c", "exec claude"]);
  assert.deepEqual(args("/bin/tcsh"), ["-i", "-c", "exec claude"]);
  assert.deepEqual(args("/usr/bin/pwsh"), ["-NoLogo", "-NoExit", "-Command", "claude"]);
  assert.deepEqual(args("/usr/bin/nu"), ["-l", "-i", "-c", "claude"]);
});
