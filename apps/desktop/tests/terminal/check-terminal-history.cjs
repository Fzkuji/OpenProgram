"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { createTerminalHistory, withoutAlternateScreen, MAX_TEXT, MAX_RUNS } = require("../../main/terminal/terminal-history");
const { registerTerminalResourceIpc } = require("../../main/terminal/terminal-resource-ipc");

/** A disk in memory: nothing on this computer is written or removed. */
function disk() {
  const files = new Map();
  let clock = 0;
  const missing = () => { throw Object.assign(Error("ENOENT"), { code: "ENOENT" }); };
  return { files,
    mkdirSync() {}, readdirSync: () => [...files.keys()].map((file) => file.split(/[\\/]/).at(-1)),
    readFileSync: (file) => files.has(file) ? files.get(file).text : missing(),
    writeFileSync: (file, text) => files.set(file, { text, time: ++clock }),
    renameSync: (from, to) => { files.set(to, files.get(from)); files.delete(from); },
    statSync: (file) => ({ mtimeMs: files.get(file)?.time ?? missing() }),
    unlinkSync: (file) => { if (!files.delete(file)) missing(); },
  };
}
const open = (fileSystem) => createTerminalHistory({ directory: "/data", fileSystem, now: () => 5 });
const run = (text) => ({ text, cols: 80, rows: 24, ended_at: 5 });

test("text saved in one run of the App is history in the next, not in the same", () => {
  const fileSystem = disk(), first = open(fileSystem);
  first.save({ id: "t", text: "one\r\n", cols: 80, rows: 24 });
  first.save({ id: "t", text: "one\r\ntwo\r\n", cols: 80, rows: 24 });
  assert.deepEqual(first.read("t"), []);
  const second = open(fileSystem);
  assert.deepEqual(second.read("t"), [run("one\r\ntwo\r\n")]);
  second.save({ id: "t", text: "three\r\n", cols: 100, rows: 30 });
  assert.deepEqual(open(fileSystem).read("t").map((item) => [item.text, item.cols]), [["one\r\ntwo\r\n", 80], ["three\r\n", 100]]);
});
test("the text of a program that ended is history in the same run of the App", () => {
  const history = open(disk());
  history.save({ id: "t", text: "kept\n", cols: 80, rows: 24 }); history.settle("t");
  history.save({ id: "t", text: "next\n", cols: 80, rows: 24 });
  assert.deepEqual(history.read("t").map((item) => item.text), ["kept\n"]);
});
test("forgotten text is gone from the disk", () => {
  const fileSystem = disk(), history = open(fileSystem);
  history.save({ id: "t", text: "secret\n", cols: 80, rows: 24 });
  history.forget("t"); history.forget("t");
  assert.equal(fileSystem.files.size, 0); assert.deepEqual(open(fileSystem).read("t"), []);
});
test("length, runs and files are limited; a damaged file is no history", () => {
  const fileSystem = disk();
  for (let index = 0; index < MAX_RUNS + 2; index += 1) open(fileSystem).save({ id: "t", text: `run ${index}\n`, cols: 80, rows: 24 });
  assert.deepEqual(open(fileSystem).read("t").map((item) => item.text), ["run 2\n", "run 3\n", "run 4\n", "run 5\n", "run 6\n"]);
  open(fileSystem).save({ id: "t", text: "0123456789\n".repeat(MAX_TEXT / 5), cols: 80, rows: 24 });
  const [long] = open(fileSystem).read("t").slice(-1);
  assert.ok(long.text.length <= MAX_TEXT); assert.ok(long.text.startsWith("0123456789\n"));
  for (const file of fileSystem.files.values()) file.text = "{";
  assert.deepEqual(open(fileSystem).read("t"), []);
  const many = open(fileSystem);
  for (let index = 0; index < 80; index += 1) many.save({ id: `t${index}`, text: "x\n", cols: 80, rows: 24 });
  assert.ok(open(fileSystem).save({ id: "last", text: "x\n", cols: 80, rows: 24 }));
  assert.equal(fileSystem.files.size, 64);
});
test("text of full-screen programs is left out", () => {
  const enter = "\x1b[?1049h", leave = "\x1b[?1049l";
  assert.equal(withoutAlternateScreen(`a${enter}vim${leave}b${enter}less`), "ab");
  assert.equal(withoutAlternateScreen(`rest of vim${leave}prompt`), "prompt");
  assert.equal(withoutAlternateScreen("plain"), "plain");
});

/** `slow`: a stopped shell ends only when the test says so. */
function app(t, fileSystem, { slow = false } = {}) {
  const handlers = new Map(), listeners = new Map(), pties = [], ticks = [];
  const electron = new EventEmitter(); electron.getPath = () => "/workspace";
  let event, ctx;
  const openWindow = () => {
    const sender = new EventEmitter(); sender.isDestroyed = () => false; sender.send = () => {};
    sender.mainFrame = { url: "http://127.0.0.1:18100/chat" };
    event = { sender, senderFrame: sender.mainFrame }; ctx = { id: "main", win: { webContents: sender } };
  };
  openWindow();
  registerTerminalResourceIpc({
    ipcMain: { handle: (name, fn) => handlers.set(name, fn), on: (name, fn) => listeners.set(name, fn) },
    app: electron, contextForSender: () => ctx, origin: "http://127.0.0.1:18100", getOwnerToken: () => "",
    fileSystem: { realpathSync: (p) => p, statSync: () => ({ isDirectory: () => true }), existsSync: () => true },
    platform: "linux", env: { SHELL: "/bin/bash" }, history: open(fileSystem), kill: (pid) => pties.find((pty) => pty.pid === -pid)?.kill(), listProcesses: () => "",
    timers: { setTimeout, clearTimeout, setInterval: (fn) => { ticks.push(fn); return 1; }, clearInterval() {} },
    spawn(command, args) {
      const pty = { pid: 900 + pties.length, command, args, onData(fn) { this.output = fn; }, onExit(fn) { this.exit = fn; },
        write() {}, resize() {}, kill() { if (!slow && !this.ended) { this.ended = true; this.exit({ exitCode: 0 }); } } };
      pties.push(pty); return pty;
    },
  });
  t.after(() => electron.emit("before-quit"));
  return { pties, ticks, openWindow, closeWindow: () => { event.sender.isDestroyed = () => true; event.sender.emit("destroyed"); }, quit: () => electron.emit("before-quit"),
    start: (id = "terminal:main:shell", extra = {}) => handlers.get("terminal:start")(event, { id, preset: "shell", cwd: "/workspace", ...extra }),
    history: (id = "terminal:main:shell") => handlers.get("terminal:history")(event, id),
    send: (channel, ...args) => listeners.get(channel)(event, ...args), call: (channel, ...args) => handlers.get(channel)(event, ...args) };
}
test("quitting keeps the text of terminals that were used", async (t) => {
  const fileSystem = disk(), first = app(t, fileSystem);
  await first.start(); await first.start("terminal:main:shell:tab-1", { shell: "/bin/bash" });
  first.pties[0].output("$ "); first.pties[1].output("$ ");
  first.send("terminal:write", "terminal:main:shell", "ls\r"); first.pties[0].output("ls\r\nfile\r\n");
  first.quit();
  const second = app(t, fileSystem);
  assert.equal(second.history().platform, "linux");
  assert.deepEqual(second.history().runs.map((item) => item.text), ["$ ls\r\nfile\r\n"]);
  assert.deepEqual(second.history("terminal:main:shell:tab-1").runs, [], "an unused prompt is not worth keeping");
  await second.start(); second.pties[0].output("$ "); second.quit();
  assert.equal(app(t, fileSystem).history().runs.length, 1, "an unused run changes nothing");
});
test("text is also kept while the App runs, and dropped when the tab closes", async (t) => {
  const fileSystem = disk(), first = app(t, fileSystem);
  await first.start(); first.send("terminal:write", "terminal:main:shell", "a\r"); first.pties[0].output("a\r\n");
  first.ticks[0]();
  assert.equal(fileSystem.files.size, 1);
  first.send("terminal:stop", "terminal:main:shell"); first.send("terminal:forget", "terminal:main:shell");
  first.pties[0].output("late"); first.quit();
  assert.equal(fileSystem.files.size, 0);
});
test("clearing a running terminal keeps only what it writes afterwards", async (t) => {
  const fileSystem = disk(), first = app(t, fileSystem);
  await first.start(); first.send("terminal:write", "terminal:main:shell", "a\r"); first.pties[0].output("secret\r\n");
  first.send("terminal:forget", "terminal:main:shell"); first.pties[0].output("after\r\n"); first.quit();
  assert.deepEqual(app(t, fileSystem).history().runs.map((item) => item.text), ["after\r\n"]);
});
test("ids of other windows and malformed tab names are refused", async (t) => {
  const f = app(t, disk());
  for (const id of ["terminal:other:shell", "terminal:main:shell:", "terminal:main:shell:../x", "terminal:main:claude:x", null]) {
    assert.equal((await f.start(id)).ok, false, String(id)); assert.equal(f.history(id).ok, false);
  }
  assert.equal((await f.start("terminal:main:shell:tab-1")).shell.id, "/bin/bash");
  assert.equal((await f.call("terminal:shells")).ok, true);
  assert.deepEqual(f.call("terminal:set-default-shell", "/tmp/evil"), { ok: false });
});

test("closing a terminal of which only the folder was left deletes it", () => {
  const fileSystem = disk(), directory = "/data/terminal-history";
  createTerminalHistory({ directory, fileSystem }).save({ id: "t", text: "", cols: 80, rows: 24, folder: "/work", shell: "bash" });
  const history = createTerminalHistory({ directory, fileSystem });
  assert.deepEqual([history.read("t"), history.place("t")], [[], { folder: "/work", shell: "bash" }]);
  history.forget("t");
  assert.equal(history.place("t"), null);
  assert.equal(fileSystem.files.size, 0);
});
const SHELL = "terminal:main:shell";
const texts = (runs) => runs.map((item) => item.text);
test("a window that opens again in the same run of the App starts its terminals again", async (t) => {
  const fileSystem = disk(), f = app(t, fileSystem);
  await f.start(); f.send("terminal:write", SHELL, "a\r"); f.pties[0].output("a\r\n");
  f.closeWindow(); f.openWindow();
  assert.deepEqual(texts(f.history().runs), ["a\r\n"]);
  const again = await f.start();
  assert.equal(again.ok, true, again.error); assert.equal(again.reused, false);
  f.send("terminal:write", SHELL, "b\r"); f.pties[1].output("b\r\n"); f.quit();
  assert.deepEqual(texts(app(t, fileSystem).history().runs), ["a\r\n", "b\r\n"]);
});
test("what a shell writes while its closed window stops it is kept once", async (t) => {
  const fileSystem = disk(), f = app(t, fileSystem, { slow: true });
  await f.start(); f.send("terminal:write", SHELL, "a\r"); f.pties[0].output("a\r\n");
  f.closeWindow();
  f.pties[0].output("terminated\r\n"); f.ticks[0]();
  f.openWindow();
  const history = f.history(), start = f.start();
  assert.equal(f.pties.length, 1, "never two shells under one id");
  f.pties[0].output("$ "); f.pties[0].exit({ exitCode: 0 });
  assert.deepEqual(texts((await history).runs), ["a\r\nterminated\r\n$ "]);
  assert.equal((await start).ok, true); assert.equal(f.pties.length, 2);
  f.pties[1].output("$ "); f.ticks[0]();
  assert.deepEqual(texts(open(fileSystem).read(SHELL)), ["a\r\nterminated\r\n$ "]);
  f.pties[1].exit({ exitCode: 0 });
});
test("the text of a shell that ended by itself stays when another starts in its tab", async (t) => {
  const fileSystem = disk(), f = app(t, fileSystem);
  await f.start(); f.send("terminal:write", SHELL, "one\r"); f.pties[0].output("one\r\n");
  f.ticks[0](); f.pties[0].output("exit\r\n"); f.pties[0].exit({ exitCode: 0 });
  assert.deepEqual(texts(f.history().runs), ["one\r\nexit\r\n"], "the last lines too, before any timer");
  assert.equal((await f.start()).reused, false);
  f.send("terminal:write", SHELL, "two\r"); f.pties[1].output("two\r\n"); f.ticks[0](); f.quit();
  assert.deepEqual(texts(app(t, fileSystem).history().runs), ["one\r\nexit\r\n", "two\r\n"]);
});
test("text written before the switch or while it was off is not kept later", async (t) => {
  const fileSystem = disk(), f = app(t, fileSystem);
  await f.start(); f.send("terminal:write", SHELL, "a\r"); f.pties[0].output("before\r\n"); f.ticks[0]();
  f.call("terminal:keep-text", false); f.pties[0].output("password\r\n"); f.ticks[0]();
  f.call("terminal:keep-text", true); f.pties[0].output("after\r\n"); f.ticks[0]();
  const plain = [...fileSystem.files.values()].map((file) => file.text).join("");
  assert.match(plain, /after/); assert.doesNotMatch(plain, /password|before/);
  f.call("terminal:keep-text", true); f.pties[0].output("more\r\n"); f.quit();
  assert.deepEqual(texts(app(t, fileSystem).history().runs), ["after\r\nmore\r\n"], "the same choice again changes nothing");
});
