"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { ARGS, EDITORS, candidates, createEditorService, editorEnvironment, registerEditorIpc } = require("../main/files/open-in-editor");
const { customArguments, describeCustomEditor, splitCommand } = require("../main/files/custom-editor");
const { findBundles, parseRegistry } = require("../main/files/editor-registry");
const { registerOpenFileIpc } = require("../main/files/open-default");

const byId = (id) => EDITORS.find((editor) => editor.id === id);
const WINDOWS_ENV = {
  LOCALAPPDATA: "C:\\Users\\me\\AppData\\Local", ProgramFiles: "C:\\Program Files",
  "ProgramFiles(x86)": "C:\\Program Files (x86)", SystemRoot: "C:\\Windows", Path: "D:\\Tools\\VS Code\\bin;relative\\bin",
};
const windows = { platform: "win32", env: WINDOWS_ENV, home: "C:\\Users\\me", path: path.win32 };

/** A service on a computer that has the given files and folders. */
function computer(present, { dirs = {}, target = {}, prefs = {}, execFile = null, now } = {}) {
  const started = [];
  const service = createEditorService({
    ...windows,
    prefsPath: "prefs", execFile, ...(now ? { now } : {}),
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

const REGISTRY = [
  "", "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\App Paths\\notepad++.exe",
  "    (Default)    REG_SZ    E:\\Portable\\NPP\\notepad++.exe", "    Path    REG_SZ    E:\\Portable\\NPP", "",
  "HKEY_LOCAL_MACHINE\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{A}",
  "    DisplayName    REG_SZ    Visual Studio Code", "    InstallLocation    REG_SZ    D:\\\u8F6F\u4EF6\\Code\\",
  "    NoModify    REG_DWORD    0x1", "",
  "HKEY_LOCAL_MACHINE\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Cursor",
  '    DisplayIcon    REG_SZ    "F:\\apps\\cursor\\Cursor.exe",0', "    InstallLocation    REG_SZ    ", "",
].join("\r\n");
/** The registry's text as `reg` writes it on a computer whose language is Chinese (GBK). */
const GBK = Buffer.concat(REGISTRY.split("\u8F6F\u4EF6").flatMap((part, index) =>
  [...(index ? [Buffer.from([0xc8, 0xed, 0xbc, 0xfe])] : []), Buffer.from(part)]));

test("editors in other folders are found through the registry, which is only read", async () => {
  const chinese = "D:\\\u8F6F\u4EF6\\Code\\Code.exe";
  const seen = parseRegistry(GBK);
  assert.ok(seen.programs.includes("F:\\apps\\cursor\\Cursor.exe"));
  assert.ok(seen.folders.includes("D:\\\u8F6F\u4EF6\\Code\\"));
  const calls = [];
  let clock = 0;
  const { service } = computer([chinese, "F:\\apps\\cursor\\Cursor.exe", "E:\\Portable\\NPP\\notepad++.exe"], {
    now: () => clock,
    execFile: (program, args, options, done) => { calls.push([program, args[0], options.windowsHide]); done(calls.length === 1 ? null : new Error("no key"), calls.length === 1 ? GBK : ""); },
  });
  assert.deepEqual((await service.list()).editors.map((editor) => editor.id), ["vscode", "cursor", "notepadpp"]);
  assert.ok(calls.every((call) => call[0] === "C:\\Windows\\System32\\reg.exe" && call[1] === "query" && call[2]));
  const asked = calls.length;
  clock = 60_000;
  await service.list();
  assert.equal(calls.length, asked, "the answer is kept for some minutes");
});

test("a renamed App on a Mac is found through its bundle identifier", async () => {
  const bundles = await findBundles(["com.microsoft.VSCode", "com.microsoft.VSCodeInsiders"], {
    path: path.posix, fs: { promises: { readFile: async (file) => {
      if (file.startsWith("/Users/me/Dev/Insiders")) return Buffer.from("<string>com.microsoft.VSCodeInsiders</string>");
      if (file.startsWith("/Volumes")) return Buffer.from("bplist00 com.microsoft.VSCode\0");
      throw new Error("ENOENT");
    } } },
    execFileImpl: (program, _args, _options, done) => {
      assert.equal(program, "/usr/bin/mdfind");
      done(null, "/Volumes/Tools/Code.app\n/Users/me/Dev/Insiders.app\n/gone.app\n");
    },
  });
  assert.deepEqual(bundles, [{ bundle: "/Volumes/Tools/Code.app", id: "com.microsoft.VSCode" },
    { bundle: "/Users/me/Dev/Insiders.app", id: "com.microsoft.VSCodeInsiders" }]);
  const found = candidates(byId("vscode"), { platform: "darwin", env: {}, home: "/Users/me", path: path.posix, bundles });
  assert.equal(found.at(-1), "/Volumes/Tools/Code.app/Contents/Resources/app/bin/code");
  for (const editor of EDITORS.filter((entry) => entry.mac.length)) assert.ok(editor.bundles?.length, editor.id);
});

test("a command line is split into words, and the position goes where it says", () => {
  assert.deepEqual(splitCommand('"C:\\My Tools\\ed.exe" -l{line} "{file}"', "win32"), ["C:\\My Tools\\ed.exe", "-l{line}", "{file}"]);
  assert.deepEqual(splitCommand("'/opt/my ed' a\\ b \"c\\\"d\"", "linux"), ["/opt/my ed", "a b", 'c"d']);
  assert.equal(splitCommand('ed "open', "win32"), null);
  assert.deepEqual(customArguments(["+{line}", "{file}"], "/w/$(x) a", 7, 0), ["+7", "/w/$(x) a"]);
  assert.deepEqual(customArguments(["-n"], "/w/a", 0, 0), ["-n", "/w/a"], "the file comes last where the command does not say");
  assert.deepEqual(customArguments(["{file}:{line}:{column}"], "/w/{line}", 0, 0), ["/w/{line}:1:1"]);
});

test("the user's own editor is checked, used, kept and removed", async () => {
  const program = "D:\\ed\\helix.exe";
  const { service, started, prefs } = computer([CODE, program, "D:\\Tools\\VS Code\\bin\\micro.exe"],
    { target: { "C:\\w\\a.py": "file", "C:\\w": "folder" } });
  for (const [value, error] of [[{ name: "", command: program }, "name_missing"], [{ name: "x", command: " " }, "command_missing"],
    [{ name: "x", command: '"D:\\ed' }, "quote_open"], [{ name: "x", command: "D:\\ed\\run.cmd {file}" }, "batch_file"],
    [{ name: "x", command: "D:\\gone.exe" }, "program_not_found"], [{ name: "x", command: "bin\\micro" }, "program_not_found"]]) {
    assert.deepEqual([(await service.setCustom(value)).ok, (await service.setCustom(value)).error], [false, error]);
  }
  assert.equal(prefs.text, undefined);
  const saved = await service.setCustom({ name: " Helix ", command: `${program} {file}:{line}` });
  assert.equal(saved.ok, true); assert.equal(saved.current, "custom");
  assert.deepEqual(saved.custom, { name: "Helix", command: `${program} {file}:{line}` });
  assert.deepEqual(saved.editors.map((editor) => editor.name), ["VS Code", "Helix"]);
  assert.equal(await service.open("C:\\w\\a.py", { line: 9 }), true);
  assert.deepEqual([started[0].program, started[0].args, started[0].options.shell], [program, ["C:\\w\\a.py:9"], false]);
  assert.equal((await service.setCustom({ name: "Micro", command: "micro {file}" })).ok, true, "a name on PATH");
  assert.equal(await service.open("C:\\w"), true);
  assert.deepEqual([started[1].program, started[1].args], ["D:\\Tools\\VS Code\\bin\\micro.exe", ["C:\\w"]]);
  await service.choose("vscode");
  assert.equal((await service.list()).custom.name, "Micro", "another choice keeps it");
  const removed = await service.setCustom(null);
  assert.deepEqual([removed.custom, removed.current, removed.editors.length], [null, "vscode", 1]);
});

test("a command may name its program by a variable, the home folder, or a Mac's App", async () => {
  const on = (platform, present) => ({ platform, env: { LocalAppData: "D:\\Local" }, home: "/Users/me",
    path: platform === "win32" ? path.win32 : path.posix, isFile: async (file) => present.includes(file) });
  const ask = async (command, place) => {
    const { editor, error } = await describeCustomEditor({ name: "Mine", command }, place);
    return error || [editor.program, ...customArguments(editor.words, "/w/a b.py", 7, 0)];
  };
  assert.deepEqual(await ask("%LOCALAPPDATA%\\ed\\ed.exe +{line} {file}", on("win32", ["D:\\Local\\ed\\ed.exe"])),
    ["D:\\Local\\ed\\ed.exe", "+7", "/w/a b.py"]);
  assert.equal(await ask("%NONE%\\ed.exe", on("win32", [])), "program_not_found");
  assert.deepEqual(await ask("~/bin/ed", on("linux", ["/Users/me/bin/ed"])), ["/Users/me/bin/ed", "/w/a b.py"]);
  const mac = on("darwin", ["/Applications/My Ed.app/Contents/Info.plist"]);
  assert.deepEqual(await ask('"/Applications/My Ed.app" {file}', mac), ["/usr/bin/open", "-a", "/Applications/My Ed.app", "/w/a b.py"]);
  assert.deepEqual(await ask('"/Applications/My Ed.app" --line {line} {file}', mac),
    ["/usr/bin/open", "-n", "-a", "/Applications/My Ed.app", "--args", "--line", "7", "/w/a b.py"]);
  assert.equal(await ask("/Applications/Gone.app", mac), "program_not_found");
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
  assert.equal((await handlers.get("editors:set-custom")({ sender: {} }, { name: "x", command: "x" })).ok, false);
  assert.equal(await handlers.get("editors:pick-program")({ sender: {} }), null);
  assert.equal(await handlers.get("editors:open")({ sender: page }, "/w/a.py", null), true);
  assert.deepEqual(opened, [["/w/a.py", {}]]);
});
