"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { ARGS, EDITORS, candidates, createEditorService, editorEnvironment, registerEditorIpc } = require("../main/files/open-in-editor");
const { registerOpenFileIpc } = require("../main/files/open-default");

const byId = (id) => EDITORS.find((editor) => editor.id === id);
const WINDOWS_ENV = {
  LOCALAPPDATA: "C:\\Users\\me\\AppData\\Local", ProgramFiles: "C:\\Program Files",
  "ProgramFiles(x86)": "C:\\Program Files (x86)", SystemRoot: "C:\\Windows", Path: "D:\\Tools\\VS Code\\bin;relative\\bin",
};
const windows = { platform: "win32", env: WINDOWS_ENV, home: "C:\\Users\\me", path: path.win32 };

/** A service on a computer that has the given files and folders. */
function computer(present, { dirs = {}, target = {}, prefs = {} } = {}) {
  const started = [];
  const service = createEditorService({
    ...windows,
    prefsPath: "prefs",
    fs: {
      promises: {
        stat: async (file) => {
          if (target[file]) return { isFile: () => target[file] === "file", isDirectory: () => target[file] === "folder" };
          if (present.includes(file)) return { isFile: () => true, isDirectory: () => false };
          throw new Error("ENOENT");
        },
        readdir: async (dir) => { if (dirs[dir]) return [...dirs[dir]]; throw new Error("ENOENT"); },
      },
      readFileSync: () => { if (!prefs.text) throw new Error("ENOENT"); return prefs.text; },
      writeFileSync: (_file, text) => { prefs.text = text; },
    },
    spawn: (program, args, options) => {
      started.push({ program, args, options });
      const child = new EventEmitter();
      child.unref = () => {};
      setImmediate(() => child.emit("spawn"));
      return child;
    },
  });
  return { service, started, prefs };
}

const CODE = "C:\\Users\\me\\AppData\\Local\\Programs\\Microsoft VS Code\\Code.exe";
const NPP = "C:\\Program Files\\Notepad++\\notepad++.exe";
const NOTEPAD = "C:\\Windows\\System32\\notepad.exe";

test("each editor gets the position in its own form", () => {
  assert.deepEqual(ARGS.vscode("C:\\w\\a.py", 12, 0), ["--goto", "C:\\w\\a.py:12:1"]);
  assert.deepEqual(ARGS.vscode("C:\\w\\a.py", 0, 0), ["C:\\w\\a.py"]);
  assert.deepEqual(ARGS.suffix("/w/a.py", 12, 3), ["/w/a.py:12:3"]);
  assert.deepEqual(ARGS.jetbrains("/w/a.py", 12, 3), ["--line", "12", "--column", "2", "/w/a.py"]);
  assert.deepEqual(ARGS.notepadpp("C:\\w\\a.py", 12, 0, false), ["-n12", "-c1", "C:\\w\\a.py"]);
  assert.deepEqual(ARGS.notepadpp("C:\\w", 0, 0, true), ["-openFoldersAsWorkspace", "C:\\w"]);
  assert.deepEqual(ARGS.visualstudio("C:\\w\\a.cs", 7, 0, false), ["/Edit", "C:\\w\\a.cs", "/Command", "Edit.GoTo 7"]);
});

test("on Windows only programs at absolute paths are candidates, never a command file", () => {
  for (const editor of EDITORS) {
    for (const program of candidates(editor, windows)) {
      assert.ok(path.win32.isAbsolute(program), program);
      assert.match(program, /\.exe$/i);
    }
  }
  assert.ok(candidates(byId("vscode"), windows).includes("D:\\Tools\\VS Code\\Code.exe"), "the folder above bin on PATH");
});

test("macOS bundles and Linux commands are candidates", () => {
  const mac = candidates(byId("vscode"), { platform: "darwin", env: { PATH: "/usr/bin" }, home: "/Users/me", path: path.posix });
  assert.equal(mac[0], "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code");
  const linux = candidates(byId("zed"), { platform: "linux", env: { PATH: "/usr/bin:relative" }, home: "/home/me", path: path.posix });
  assert.ok(linux.includes("/usr/bin/zeditor"));
  assert.ok(linux.every((program) => program.startsWith("/")));
});

test("the installed editors are found, the newest JetBrains version first", async () => {
  const jet = "C:\\Program Files\\JetBrains";
  const { service, started } = computer(
    [`${jet}\\PyCharm 2025.3\\bin\\pycharm64.exe`, `${jet}\\PyCharm 2026.1\\bin\\pycharm64.exe`, NPP, NOTEPAD],
    { dirs: { [jet]: ["PyCharm 2025.3", "PyCharm 2026.1"] }, target: { "C:\\w\\a.py": "file" } },
  );
  const { editors, current } = await service.list();
  assert.deepEqual(editors.map((editor) => editor.id), ["pycharm", "notepadpp", "notepad"]);
  assert.equal(current, "pycharm");
  assert.equal(await service.open("C:\\w\\a.py", { line: 4 }), true);
  assert.equal(started[0].program, `${jet}\\PyCharm 2026.1\\bin\\pycharm64.exe`);
});

test("a script opens at its line, and the editor chosen by name is remembered", async () => {
  const { service, started, prefs } = computer([CODE, NPP], { target: { "C:\\w\\run.ps1": "file", "C:\\w": "folder" } });
  assert.equal(await service.open("C:\\w\\run.ps1", { line: 3 }), true);
  assert.deepEqual([started[0].program, started[0].args], [CODE, ["--goto", "C:\\w\\run.ps1:3:1"]]);
  assert.equal(started[0].options.shell, false);
  assert.equal(prefs.text, undefined, "the default is not a choice");
  assert.equal(await service.open("C:\\w\\run.ps1", { editor: "notepadpp" }), true);
  assert.equal((await service.list()).current, "notepadpp");
  assert.equal(await service.open("C:\\w"), true);
  assert.equal(started.at(-1).program, NPP);
});

test("a folder goes to an editor that opens folders", async () => {
  const { service, started } = computer([CODE, NOTEPAD], { target: { "C:\\w": "folder" }, prefs: { text: '{"editor":"notepad"}' } });
  assert.equal((await service.list()).current, "notepad");
  assert.equal(await service.open("C:\\w", { line: 3 }), true);
  assert.deepEqual([started[0].program, started[0].args], [CODE, ["C:\\w"]]);
});

test("nothing starts for a missing or relative path, or an editor that is not there", async () => {
  const { service, started } = computer([CODE], { target: { "C:\\w\\a.py": "file" } });
  assert.equal(await service.open("C:\\w\\gone.py"), false);
  assert.equal(await service.open("a.py"), false);
  assert.equal(await service.open("C:\\w\\a.py", { editor: "C:\\evil.exe" }), false);
  assert.equal(await service.open("C:\\w\\a.py", { editor: "zed" }), false);
  assert.deepEqual(started, []);
});

test("an editor does not inherit this app's variables", () => {
  assert.deepEqual(editorEnvironment({ PATH: "x", ELECTRON_RUN_AS_NODE: "1", OPENPROGRAM_PROFILE: "dev", VSCODE_PID: "1" }), { PATH: "x" });
});

test("the default app hands a script to the editor and leaves a program alone", async () => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), "open-in-editor-"));
  const script = path.join(folder, "run.py");
  const program = path.join(folder, "tool.exe");
  fs.writeFileSync(script, "print('hi')\n");
  fs.writeFileSync(program, Buffer.from([0x4d, 0x5a, 0, 0]));
  const started = [];
  const service = createEditorService({
    fs, path, platform: process.platform, home: folder, prefsPath: path.join(folder, "prefs.json"),
    env: process.platform === "win32" ? { LOCALAPPDATA: folder } : { PATH: folder },
    spawn: (name, args) => {
      started.push(args.at(-1));
      const child = new EventEmitter();
      child.unref = () => {};
      setImmediate(() => child.emit("spawn"));
      return child;
    },
  });
  const installed = process.platform === "win32" ? path.join(folder, "Programs", "Zed", "bin", "zed.exe") : path.join(folder, "zed");
  fs.mkdirSync(path.dirname(installed), { recursive: true });
  fs.writeFileSync(installed, "");
  await service.choose("zed");

  const handlers = new Map();
  const page = {};
  const systemOpened = [];
  registerOpenFileIpc({
    ipcMain: { handle: (name, fn) => handlers.set(name, fn) },
    shell: { openPath: async (p) => { systemOpened.push(p); return ""; } },
    fs, path, platform: process.platform, contextForSender: () => ({ win: { webContents: page } }), openText: service.openText,
  });
  const open = handlers.get("files:open-default");
  assert.equal(await open({ sender: page }, script), true);
  assert.equal(await open({ sender: page }, program), false);
  assert.deepEqual(started, [script]);
  assert.deepEqual(systemOpened, []);
});

test("the handlers answer only the window's own page", async () => {
  const handlers = new Map();
  const page = {};
  const opened = [];
  registerEditorIpc({
    ipcMain: { handle: (name, fn) => handlers.set(name, fn) },
    contextForSender: () => ({ win: { webContents: page } }),
    service: { list: async () => "list", choose: async (id) => id, open: async (...args) => { opened.push(args); return true; } },
  });
  assert.equal(await handlers.get("editors:list")({ sender: page }), "list");
  assert.equal(await handlers.get("editors:open")({ sender: {} }, "/w/a.py"), false);
  assert.equal(await handlers.get("editors:open")({ sender: page }, "/w/a.py", null), true);
  assert.deepEqual(opened, [["/w/a.py", {}]]);
});
