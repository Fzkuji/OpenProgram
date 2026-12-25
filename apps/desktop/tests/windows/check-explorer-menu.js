"use strict";
// The Explorer entries the App keeps for the signed-in user. A stand-in for
// reg.exe holds them: the registry of this computer is not touched.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { ENTRIES, createExplorerMenu, label, readEntry, registryFile } = require("../../main/windows/explorer-menu");
const { createAppLanguage } = require("../../main/app-language");
const { createWindowPins } = require("../../main/windows/window-shell");

const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "op-explorer-menu-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));
const EXE = path.join(scratch, "App Folder", "OpenProgram.exe");
const OTHER = path.join(scratch, "Other", "OpenProgram.exe");
const SAMPLE = ENTRIES[1][0];
const speak = (language) => createAppLanguage({ filePath: "", systemLocale: language });

function computer({ setting = "menu.json", offered = true, registry = { keys: new Map() }, broken = false, executable = EXE } = {}) {
  const calls = [];
  const menu = createExplorerMenu({
    offered, executable, settingPath: path.join(scratch, setting),
    env: { SystemRoot: "C:\\Windows" }, temporary: () => scratch,
    execFileImpl(program, args, options, done) {
      assert.equal(program, "C:\\Windows\\System32\\reg.exe");
      assert.equal(options.windowsHide, true);
      calls.push(args[0]);
      if (args[0] === "export") {
        const text = registry.keys.get(args[1]);
        if (text === undefined) { done(new Error("not found")); return; }
        fs.writeFileSync(args[2], `\uFEFF${text}`, "utf16le");
        done(null);
        return;
      }
      if (broken) { done(new Error("denied")); return; }
      const text = fs.readFileSync(args[1], "utf16le");
      assert.ok(text.startsWith("\uFEFFWindows Registry Editor Version 5.00\r\n"));
      for (const [key] of ENTRIES) {
        if (text.includes(`[-${key}]`)) registry.keys.delete(key);
        else if (text.includes(`[${key}]`)) registry.keys.set(key, text.slice(text.indexOf(`[${key}]`), text.indexOf("[", text.indexOf(`[${key}\\command]`) + 1) >>> 0));
      }
      done(null);
    },
  });
  return { menu, calls, registry };
}

function theRegistryFile() {
  speak("zh");
  const text = registryFile("C:\\Program Files\\OpenProgram\\OpenProgram.exe");
  assert.ok(text.includes('@="\\"C:\\\\Program Files\\\\OpenProgram\\\\OpenProgram.exe\\" \\"--open-path=%1\\""'));
  assert.ok(text.includes('@="用 OpenProgram 打开"'));
  assert.equal(text.match(/^\[HKEY_CURRENT_USER/gm).length, 8, "four entries, each with its command");
  assert.deepEqual(readEntry('[k]\r\n@="Open"\r\n"Icon"="x"\r\n\r\n[k\\command]\r\n@="\\"C:\\\\a b\\\\x.exe\\" \\"%V\\""\r\n'),
    { label: "Open", command: '"C:\\a b\\x.exe" "%V"' });
  const installer = fs.readFileSync(path.join(__dirname, "..", "..", "build", "installer.nsh"), "utf8");
  for (const [key, item] of ENTRIES) {
    const short = key.replace("HKEY_CURRENT_USER\\", "");
    assert.ok(installer.includes(`openProgramMenuEntry "${short}" "${item}"`), "the installer writes the same entries");
    assert.ok(installer.includes(`openProgramForgetMenuEntry "${short}"`), "and the uninstaller removes them");
  }
}

async function theAppKeepsThem() {
  speak("en");
  const first = computer();
  assert.equal(first.menu.state(), true, "on without a choice");
  await first.menu.refresh();
  assert.equal(first.registry.keys.size, 4);
  assert.equal(readEntry(first.registry.keys.get(SAMPLE)).label, label());
  await first.menu.refresh();
  assert.deepEqual(first.calls, ["export", "import", "export"], "nothing is written that is already there");
  speak("zh");
  await first.menu.refresh();
  assert.equal(readEntry(first.registry.keys.get(SAMPLE)).label, "用 OpenProgram 打开");

  assert.equal(await first.menu.set(false), false);
  assert.equal(first.registry.keys.size, 0);
  const next = computer({ registry: first.registry });
  assert.equal(next.menu.state(), false, "the next start knows the choice");
  // An installer that ran in between wrote them again.
  await computer({ setting: "none.json", registry: first.registry }).menu.refresh();
  await next.menu.refresh();
  assert.equal(first.registry.keys.size, 0);
  assert.equal(await next.menu.set(true), true);
  assert.equal(first.registry.keys.size, 4);
}

async function anotherInstallKeepsItsOwn() {
  fs.mkdirSync(path.dirname(OTHER), { recursive: true });
  fs.writeFileSync(OTHER, "");
  const registry = { keys: new Map() };
  await computer({ setting: "other.json", registry, executable: OTHER }).menu.refresh();
  const own = computer({ setting: "own.json", registry });
  await own.menu.refresh();
  assert.ok(registry.keys.get(SAMPLE).includes("Other"), "an installed App's entries stay");
  await own.menu.set(false);
  assert.equal(registry.keys.size, 4, "and are not this App's to remove");
  await own.menu.set(true);
  assert.ok(registry.keys.get(SAMPLE).includes("App Folder"), "switching them on takes them over");
  await computer({ setting: "other.json", registry, executable: OTHER }).menu.set(true);
  fs.unlinkSync(OTHER);
  await own.menu.refresh();
  assert.ok(registry.keys.get(SAMPLE).includes("App Folder"), "entries of an App that is gone are replaced");
}

async function whereThereAreNone() {
  const elsewhere = computer({ offered: false });
  assert.equal(elsewhere.menu.state(), null);
  await elsewhere.menu.refresh();
  assert.equal(await elsewhere.menu.set(true), null);
  assert.deepEqual(elsewhere.calls, []);
  const closed = computer({ setting: "closed.json", broken: true });
  await closed.menu.refresh();
  await assert.rejects(closed.menu.set(true));
  assert.equal(fs.existsSync(path.join(scratch, "closed.json")), false, "a refused change is not remembered");
}

function pinsAreKept() {
  const filePath = path.join(scratch, "pins", "window-pins.json");
  const pins = createWindowPins({ filePath });
  pins.set("main", true); pins.set("window-a", true); pins.set("window-a", false); pins.set(null, true);
  const next = createWindowPins({ filePath });
  assert.equal(next.has("main"), true);
  assert.equal(next.has("window-a"), false);
  assert.equal(next.has(null), false);
  for (let index = 0; index < 60; index += 1) next.set(`window-${index}`, true);
  assert.equal(JSON.parse(fs.readFileSync(filePath, "utf8")).windows.length, 40);
}

(async () => {
  theRegistryFile();
  await theAppKeepsThem();
  await anotherInstallKeepsItsOwn();
  await whereThereAreNone();
  pinsAreKept();
  console.log("explorer menu checks passed");
})().catch((error) => { console.error(error); process.exit(1); });
