"use strict";

// The thin shell: its three modes, the pointer protocol, the version list, the
// first-run seed and the recovery actions, all against temporary directories
// and a stand-in Electron. Nothing here starts an App.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const zlib = require("node:zlib");
const Module = require("node:module");

const pointers = require("../shell/pointer");
const store = require("../shell/store");
const seedModule = require("../shell/seed");
const recovery = require("../shell/recovery");

// Every directory the checks make lives under one scratch directory that is
// removed when the process exits, whether the checks pass or fail.
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "thin-shell-check-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));

function temporaryDirectory(prefix) {
  return fs.mkdtempSync(path.join(scratch, prefix));
}

// Windows keeps no permission bits for a program: its name says that it is one.
const POSIX_MODES = process.platform !== "win32";
const COMPAT = { min: 1, max: 1 };
const BASE = "py3.12-0123456789abcdef";

function temporaryRoot() {
  const directory = temporaryDirectory("thin-shell-");
  return path.join(directory, "state", "runtime");
}

function writeVersion(root, id, extra = {}) {
  const directory = path.join(root, "versions", id);
  fs.mkdirSync(path.join(directory, "desktop"), { recursive: true });
  fs.mkdirSync(path.join(root, "bases", BASE), { recursive: true });
  fs.writeFileSync(path.join(directory, "desktop", "main.js"), "exports.start = () => Promise.resolve();\n");
  fs.writeFileSync(path.join(directory, "version.json"), JSON.stringify({
    id, base: BASE, shell_compat: 1, summary: `Summary of ${id}`, built_at: "2026-11-08T10:42:00Z", ...extra,
  }));
}

function writePointer(root, values = {}) {
  fs.mkdirSync(root, { recursive: true });
  fs.writeFileSync(path.join(root, "current"), pointers.render({
    generation: 5, version: "v2", base: BASE,
    last_good: "v1", last_good_base: BASE, previous_good: "", previous_good_base: "",
    probation: "", probation_deadline: "", writer: "controller", extras: [], ...values,
  }));
}

// --- pointer protocol -------------------------------------------------------
{
  const text = [
    "schema=1", "generation=17", "version=20261108T153012Z-3b08fd06e123", "base=py3.12-9f2c41aa77d04c11",
    "last_good=20261101T101500Z-aa11bb22cc33", "last_good_base=py3.12-9f2c41aa77d04c11",
    "previous_good=20261020T091100Z-77ee11aa22bb", "previous_good_base=py3.12-9f2c41aa77d04c11",
    "probation=u_7f3a9c", "probation_deadline=1794134010", "writer=controller", "",
  ].join("\n");
  const parsed = pointers.parse(text);
  assert.equal(parsed.generation, 17);
  assert.equal(pointers.render(parsed), text, "the format round-trips byte for byte");
  assert.deepEqual(pointers.fallback(parsed), { version: "20261101T101500Z-aa11bb22cc33", base: "py3.12-9f2c41aa77d04c11" });
  assert.deepEqual(pointers.fallback({ ...parsed, version: parsed.last_good }),
    { version: parsed.previous_good, base: parsed.previous_good_base });
  assert.throws(() => pointers.parse("schema=2\n"), pointers.PointerError);
  assert.throws(() => pointers.parse("schema=1\ngeneration=x\nversion=a\nbase=b\n"), pointers.PointerError);
  assert.throws(() => pointers.parse("schema=1\ngeneration=1\nversion=../a\nbase=b\n"), pointers.PointerError);

  const root = temporaryRoot();
  writePointer(root);
  const moved = pointers.compareAndSet(root, 5, "shell", { version: "v3" });
  assert.equal(moved.generation, 6);
  assert.equal(pointers.read(root).writer, "shell");
  assert.equal(pointers.parse(fs.readFileSync(path.join(root, "current.prev"), "ascii")).version, "v2");
  assert.throws(() => pointers.compareAndSet(root, 5, "shell", { version: "v9" }), pointers.PointerConflict);
  assert.equal(fs.existsSync(path.join(root, "current.lock")), false, "the lock is released");

  fs.writeFileSync(path.join(root, "current"), "garbage");
  assert.equal(pointers.readOrRecover(root).version, "v2", "a damaged pointer comes back from current.prev");

  // A new installation never moved, so it has no current.prev: the installed
  // tool rebuilds the pointer, run by the base's Python (here a stand-in).
  fs.rmSync(path.join(root, "current.prev"));
  fs.writeFileSync(path.join(root, "current"), Buffer.from([0, 0]));
  assert.throws(() => pointers.readOrRecover(root), pointers.PointerError, "nothing here can rebuild it");
  if (process.platform !== "win32") {
    const python = path.join(root, "bases", BASE, "python", "bin", "python3");
    fs.mkdirSync(path.dirname(python), { recursive: true });
    fs.mkdirSync(path.join(root, "bootstrap"), { recursive: true });
    fs.writeFileSync(path.join(root, "bootstrap", "versions.py"), "");
    fs.writeFileSync(python, `#!/bin/sh
[ "$6" = rebuild-pointer ] && printf 'schema=1\\ngeneration=0\\nversion=v1\\nbase=${BASE}\\n' > "$5/current"
`, { mode: 0o755 });
    assert.equal(pointers.readOrRecover(root).version, "v1", "the pointer is rebuilt from the versions here");
  }
}

// --- the three modes --------------------------------------------------------
{
  const root = temporaryRoot();
  const resourcesPath = temporaryDirectory("thin-resources-");
  assert.equal(store.chooseMode({ isPackaged: false, resourcesPath, root }).mode, "embedded");
  assert.equal(store.chooseMode({ isPackaged: true, resourcesPath, root }).mode, "managed");
  fs.mkdirSync(path.join(resourcesPath, "runtime"));
  assert.equal(store.chooseMode({ isPackaged: true, resourcesPath, root }).mode, "embedded");
  fs.rmSync(path.join(resourcesPath, "runtime"), { recursive: true });
  fs.writeFileSync(path.join(resourcesPath, "instance.json"), "{}");
  assert.equal(store.chooseMode({ isPackaged: true, resourcesPath, root }).mode, "embedded");

  fs.mkdirSync(root, { recursive: true });
  fs.writeFileSync(path.join(root, "developer.json"), JSON.stringify({ checkout: "/checkout", python: "/usr/bin/python3" }));
  const developer = store.chooseMode({ isPackaged: true, resourcesPath, root });
  assert.equal(developer.mode, "developer", "developer.json wins over everything");
  assert.equal(developer.developer.checkout, "/checkout");
}

// --- when to seed -----------------------------------------------------------
{
  const root = temporaryRoot();
  assert.equal(store.needsSeed(root), true, "a new root is seeded");
  fs.mkdirSync(path.join(root, "repo", "objects"), { recursive: true });
  assert.equal(store.needsSeed(root), false, "a lost pointer with code present is rebuilt, never reseeded");
  writePointer(root);
  assert.equal(store.needsSeed(root), false);
  fs.writeFileSync(path.join(root, ".seeding"), "1\n");
  assert.equal(store.needsSeed(root), true, "an interrupted seed restarts");
}

// --- `switching` ------------------------------------------------------------
{
  const root = temporaryRoot();
  fs.mkdirSync(root, { recursive: true });
  const options = { now: 1000, isAlive: (pid) => pid === 42 };
  assert.equal(store.switchingInProgress(root, options), false, "no file, no switch");
  for (const text of ['{"pid":42,"deadline":2000}', "pid=42\ndeadline=2000\n", "42 2000\n"]) {
    fs.writeFileSync(path.join(root, "switching"), text);
    assert.equal(store.switchingInProgress(root, options), true, text);
  }
  fs.writeFileSync(path.join(root, "switching"), "42 900\n");
  assert.equal(store.switchingInProgress(root, options), false, "past its deadline");
  fs.writeFileSync(path.join(root, "switching"), "41 2000\n");
  assert.equal(store.switchingInProgress(root, options), false, "the controller is dead");
  fs.writeFileSync(path.join(root, "switching"), "not a record");
  assert.equal(store.switchingInProgress(root, options), false);
}

// --- which version's main process, and the recovery list --------------------
{
  const root = temporaryRoot();
  writeVersion(root, "v1", { number: 12 });
  writeVersion(root, "v2", { number: 13 });
  writeVersion(root, "v3", { number: 14, shell_compat: 99 });
  writePointer(root);
  const pointer = pointers.read(root);
  assert.equal(store.chooseDesktop(root, pointer, COMPAT, "1.0.0").id, "v2");
  store.recordDesktopFailure(root, "v2", "1.0.0", new Error("broken"));
  assert.equal(store.chooseDesktop(root, pointer, COMPAT, "1.0.0").id, "v1", "a failed desktop falls back");
  assert.equal(store.chooseDesktop(root, pointer, COMPAT, "1.0.1").id, "v2", "a newer shell tries it again");
  store.recordDesktopFailure(root, "v1", "1.0.0", new Error("broken"));
  assert.equal(store.chooseDesktop(root, pointer, COMPAT, "1.0.0"), null, "both failed: recovery page");

  const listed = store.listVersions(root, COMPAT, "1.0.0", pointer);
  assert.deepEqual(listed.map((version) => version.id), ["v2", "v1"], "incompatible versions are not offered");
  assert.equal(listed[0].number, 13);
  assert.equal(listed[0].current, true);
  assert.equal(listed[0].failed, true);
  assert.equal(listed[0].summary, "Summary of v2");

  const attempts = temporaryRoot();
  writeVersion(attempts, "v1");
  writePointer(attempts, { version: "v1" });
  fs.mkdirSync(path.join(attempts, "boot"), { recursive: true });
  const now = Math.floor(Date.now() / 1000);
  fs.writeFileSync(path.join(attempts, "boot", "v1.attempts"), `${now}\n${now}\n`);
  assert.equal(store.listVersions(attempts, COMPAT, "1.0.0", pointers.read(attempts))[0].failed, false);
  fs.appendFileSync(path.join(attempts, "boot", "v1.attempts"), `${now}\n`);
  assert.equal(store.listVersions(attempts, COMPAT, "1.0.0", pointers.read(attempts))[0].failed, true);
  assert.equal(store.listVersions(attempts, COMPAT, "1.0.0", pointers.read(attempts))[0].number, 1,
    "a version with no stored number is numbered by age");
}

// --- the recovery list agrees with Settings ---------------------------------
{
  const root = temporaryRoot();
  writeVersion(root, "v1", { number: 7 });
  writeVersion(root, "v2", { number: 8 });
  writeVersion(root, "v3", { number: 8 });
  writeVersion(root, "v4", { number: 1 });
  writePointer(root, { version: "v3", last_good: "v2" });
  fs.writeFileSync(path.join(root, "version-numbers.json"), JSON.stringify({ next: 10, numbers: { v2: 8, v3: 9 } }));
  const numbers = Object.fromEntries(store.listVersions(root, COMPAT, "1.0.0", pointers.read(root)).map((row) => [row.id, row.number]));
  assert.deepEqual(numbers, { v1: 7, v2: 8, v3: 9, v4: 1 }, "recorded numbers win; the rest are handed out unique");

  // A candidate that never committed is not offered, as in Settings.
  const refs = path.join(root, "repo", "refs", "openprogram", "version");
  fs.mkdirSync(refs, { recursive: true });
  fs.writeFileSync(path.join(refs, "v1"), "a".repeat(40));
  fs.writeFileSync(path.join(root, "repo", "packed-refs"), `${"b".repeat(40)} refs/openprogram/version/v2\n`);
  const ids = store.listVersions(root, COMPAT, "1.0.0", pointers.read(root)).map((row) => row.id);
  assert.deepEqual(ids, ["v3", "v2", "v1"], "v4 failed its trial; v3 is named by the pointer; v2 is packed");

  // A repository that has committed nothing yet still hides a failed candidate.
  const fresh = temporaryRoot();
  writeVersion(fresh, "v1");
  writeVersion(fresh, "v2");
  writePointer(fresh, { version: "v1", last_good: "v1" });
  fs.mkdirSync(path.join(fresh, "repo"), { recursive: true });
  fs.writeFileSync(path.join(fresh, "repo", "HEAD"), "ref: refs/heads/local\n");
  assert.deepEqual(store.listVersions(fresh, COMPAT, "1.0.0", pointers.read(fresh)).map((row) => row.id), ["v1"]);
}

// --- when the recovery page takes over --------------------------------------
{
  const root = temporaryRoot();
  writePointer(root);
  assert.equal(store.recoveryDue(root, 119_000), false);
  assert.equal(store.recoveryDue(root, 120_000), true, "a hung worker never exits, so no guard will move");
  writePointer(root, { probation: "su_1", probation_deadline: "9999999999" });
  assert.equal(store.recoveryDue(root, 120_000), false, "on probation the controller or the guard still has a move");
  writePointer(root);
  fs.mkdirSync(path.join(root, "boot"), { recursive: true });
  fs.writeFileSync(path.join(root, "boot", "v2.migrating"), "");
  assert.equal(store.recoveryDue(root, 120_000), false, "a store still migrating is not a hang");
  fs.rmSync(path.join(root, "boot", "v2.migrating"));
  writePointer(root, { writer: "launcher" });
  assert.equal(store.recoveryDue(root, 120_000), true, "the fallback is failing too");
  writePointer(root, { last_good: "", last_good_base: "" });
  assert.equal(store.recoveryDue(root, 120_000), true, "there is no fallback to wait for");
  fs.writeFileSync(path.join(root, "switching"), `${process.pid} ${Math.floor(Date.now() / 1000) + 60}\n`);
  assert.equal(store.recoveryDue(root, 600_000), false, "never during a switch");
}

// --- the managed resolver ---------------------------------------------------
{
  const root = temporaryRoot();
  writeVersion(root, "v1");
  writePointer(root, { version: "v1" });
  const launch = store.resolveWorker(root, COMPAT, "darwin");
  assert.equal(launch.command, path.join(root, "identity", "OpenProgram.app", "Contents", "MacOS", "OpenProgram"));
  assert.deepEqual(launch.args, ["-u", "-m", "openprogram", "worker", "run"]);
  assert.equal(launch.authCommand, path.join(root, "versions", "v1", "venv", "bin", "python"));
  assert.equal(store.resolveWorker(root, COMPAT, "win32").authCommand,
    path.join(root, "versions", "v1", "venv", "Scripts", "python.exe"));
  assert.equal(store.resolveWorker(root, COMPAT, "win32").command, path.join(root, "identity", "openprogram-launcher.exe"));
  assert.throws(() => store.resolveWorker(root, { min: 2, max: 3 }, "darwin"), /different OpenProgram App/);
}

// --- first-run seed ---------------------------------------------------------
function tarEntry(name, type, body = Buffer.alloc(0), { link = "", mode = 0o644, mtime = 1_700_000_000 } = {}) {
  const header = Buffer.alloc(512);
  header.write(name, 0, 100, "utf8");
  header.write(mode.toString(8).padStart(7, "0"), 100);
  header.write("0".repeat(7), 108);
  header.write("0".repeat(7), 116);
  header.write(body.length.toString(8).padStart(11, "0"), 124);
  header.write(mtime.toString(8).padStart(11, "0"), 136);
  header.write(" ".repeat(8), 148);
  header.write(type, 156);
  header.write(link, 157, 100, "utf8");
  header.write("ustar\0" + "00", 257, "latin1");
  let sum = 0;
  for (const byte of header) sum += byte;
  header.write(`${sum.toString(8).padStart(6, "0")}\0 `, 148, "latin1");
  const padding = Buffer.alloc((512 - (body.length % 512)) % 512);
  return Buffer.concat([header, body, padding]);
}

function archive(file, entries) {
  fs.writeFileSync(file, zlib.zstdCompressSync(Buffer.concat([...entries, Buffer.alloc(1024)])));
}

function paxEntry(name, value) {
  const record = (key, text) => {
    const body = ` ${key}=${text}\n`;
    let length = body.length + 2;
    while (String(length).length + body.length !== length) length = String(length).length + body.length;
    return `${length}${body}`;
  };
  return tarEntry("PaxHeader", "x", Buffer.from(record(name, value)));
}

async function checkExtraction() {
  const directory = temporaryDirectory("thin-archive-");
  const file = path.join(directory, "a.tar.zst");
  const long = `${"long/".repeat(30)}name.txt`;
  archive(file, [
    tarEntry("top/", "5"),
    tarEntry("top/hello.txt", "0", Buffer.from("hello"), { mode: 0o755 }),
    tarEntry("top/empty", "0"),
    tarEntry("top/link", "2", Buffer.alloc(0), { link: "hello.txt" }),
    tarEntry("top/venv-python", "2", Buffer.alloc(0), { link: "/build/root/bases/x/python" }),
    tarEntry("top/hard", "1", Buffer.alloc(0), { link: "top/hello.txt" }),
    paxEntry("path", long),
    tarEntry("ignored", "0", Buffer.from("long body")),
  ]);
  const destination = path.join(directory, "out");
  let bytes = 0;
  await seedModule.extractArchive(file, destination, { builtRoot: "/build/root", onBytes: (count) => { bytes += count; } });
  assert.equal(fs.readFileSync(path.join(destination, "top", "hello.txt"), "utf8"), "hello");
  if (POSIX_MODES) assert.equal(fs.statSync(path.join(destination, "top", "hello.txt")).mode & 0o777, 0o755);
  assert.equal(Math.floor(fs.statSync(path.join(destination, "top", "hello.txt")).mtimeMs / 1000), 1_700_000_000);
  assert.equal(fs.statSync(path.join(destination, "top", "empty")).size, 0);
  if (process.platform !== "win32") { // There they are made last: checkWindowsLinks.
    assert.equal(fs.readlinkSync(path.join(destination, "top", "link")), "hello.txt");
    assert.equal(fs.readlinkSync(path.join(destination, "top", "venv-python")), "/build/root/bases/x/python");
  }
  assert.equal(fs.readFileSync(path.join(destination, "top", "hard"), "utf8"), "hello");
  assert.equal(fs.readFileSync(path.join(destination, long), "utf8"), "long body", "pax long names work");
  assert.equal(bytes, fs.statSync(file).size);

  for (const entries of [
    [tarEntry("../escape", "0", Buffer.from("x"))],
    [tarEntry("/absolute", "0", Buffer.from("x"))],
    [tarEntry("a/link", "2", Buffer.alloc(0), { link: "../../outside" })],
    [tarEntry("a/link", "2", Buffer.alloc(0), { link: "/etc/passwd" })],
  ]) {
    archive(file, entries);
    await assert.rejects(seedModule.extractArchive(file, path.join(directory, "bad"), { builtRoot: "/build/root" }),
      seedModule.SeedError);
  }
}

// Windows' tar writes a link under the build's root as `C:/…` while the seed
// records that root as `C:\…`; a symbolic link there needs a privilege most
// accounts lack, so a directory becomes a junction and a file a second name.
async function checkWindowsLinks() {
  const windows = (target, member = "C:\\Users\\u\\rt\\versions\\v1\\venv\\Scripts\\python.exe") => seedModule.resolveLink({
    root: "C:\\Users\\u\\rt", member, target, builtRoot: "D:\\a\\seed\\store\\runtime", paths: path.win32,
  });
  assert.equal(windows("D:/a/seed/store/runtime/bases/x/python.exe"), "C:\\Users\\u\\rt\\bases\\x\\python.exe");
  assert.equal(windows("d:\\A\\seed\\store\\runtime\\bases\\x"), "C:\\Users\\u\\rt\\bases\\x");
  assert.equal(windows("..\\..\\..\\..\\bases\\x"), "C:\\Users\\u\\rt\\bases\\x");
  assert.equal(windows("../../../../../outside"), null);
  assert.equal(windows("D:/a/seed/store/runtime-other/x"), null);
  assert.equal(windows("D:/a/seed/store/runtime/../x"), null);
  assert.equal(windows("C:/Windows/System32/cmd.exe"), null);
  assert.equal(windows("\\\\server\\share\\x"), null);

  const directory = temporaryDirectory("thin-links-");
  const seedDirectory = path.join(directory, "seed");
  fs.mkdirSync(path.join(seedDirectory, "bootstrap"), { recursive: true });
  fs.writeFileSync(path.join(seedDirectory, "bootstrap", "install_seed.py"), "");
  fs.writeFileSync(path.join(seedDirectory, "seed.json"), JSON.stringify({
    schema: 1, version: "v1", base: BASE, commit: "a".repeat(40), built_root: "D:\\a\\seed\\store\\runtime",
  }));
  archive(path.join(seedDirectory, "base.tar.zst"), [
    tarEntry(`bases/${BASE}/python/python.exe`, "0", Buffer.from("MZ")),
    tarEntry(`bases/${BASE}/python/again.exe`, "2", Buffer.alloc(0), { link: "alias.exe" }),
    tarEntry(`bases/${BASE}/python/alias.exe`, "2", Buffer.alloc(0), { link: "python.exe" }),
    tarEntry(`bases/${BASE}/tools`, "2", Buffer.alloc(0), { link: "python" }),
  ]);
  archive(path.join(seedDirectory, "version.tar.zst"), [
    tarEntry("versions/v1/version.json", "0", Buffer.from("{}")),
    tarEntry("versions/v1/python.exe", "2", Buffer.alloc(0), {
      link: `D:/a/seed/store/runtime/bases/${BASE}/python/python.exe`,
    }),
  ]);
  const root = path.join(directory, "state", "runtime");
  const calls = [];
  await seedModule.seed({ root, seedDirectory, platform: "win32", spawnProcess: fakeInstaller(root, calls) });
  assert.equal(calls[0].command, path.join(root, "bases", BASE, "python", "python.exe"));
  assert.deepEqual(calls[0].args.slice(0, 5),
    ["-I", "-B", "-X", "utf8", path.join(seedDirectory, "bootstrap", "install_seed.py")],
    "Windows runs the installer in UTF-8 mode, as the launcher runs everything else");
  const base = path.join(root, "bases", BASE);
  for (const file of [path.join(base, "python", "alias.exe"), path.join(base, "python", "again.exe"),
    path.join(root, "versions", "v1", "python.exe")]) {
    assert.equal(fs.lstatSync(file).isSymbolicLink(), false, "a file link is a second name, not a symbolic link");
    assert.equal(fs.readFileSync(file, "utf8"), "MZ");
  }
  assert.equal(fs.statSync(path.join(base, "python", "python.exe")).nlink, 4);
  // Off Windows a junction is made as a plain link; either way it holds the final place.
  assert.equal(fs.realpathSync(path.join(base, "tools")), fs.realpathSync(path.join(base, "python")));
  assert.equal(fs.existsSync(path.join(root, ".seed-links")), false);

  // Interrupted after the move into place: the next run still makes the links.
  const interrupted = path.join(directory, "interrupted", "runtime");
  let stopped = false;
  await assert.rejects(seedModule.seed({
    root: interrupted, seedDirectory, platform: "win32", spawnProcess: fakeInstaller(interrupted, []),
    onProgress(percent) {
      // Everything is unpacked at 92; a file where the versions go stops the move after the base.
      if (percent >= 92 && !stopped) {
        stopped = true;
        fs.writeFileSync(path.join(interrupted, "versions"), "in the way");
      }
    },
  }));
  assert.ok(fs.existsSync(path.join(interrupted, "bases", BASE, "python", "python.exe")), "the base was moved");
  assert.equal(fs.existsSync(path.join(interrupted, "bases", BASE, "tools")), false);
  fs.rmSync(path.join(interrupted, "versions"));
  await seedModule.seed({
    root: interrupted, seedDirectory, platform: "win32", spawnProcess: fakeInstaller(interrupted, []),
  });
  assert.equal(fs.realpathSync(path.join(interrupted, "bases", BASE, "tools")),
    fs.realpathSync(path.join(interrupted, "bases", BASE, "python")));
  assert.equal(fs.readFileSync(path.join(interrupted, "bases", BASE, "python", "again.exe"), "utf8"), "MZ");

  // A link whose target is not in the seed stops the install by name.
  archive(path.join(seedDirectory, "version.tar.zst"), [
    tarEntry("versions/v1/version.json", "0", Buffer.from("{}")),
    tarEntry("versions/v1/dangling", "2", Buffer.alloc(0), { link: "nothing-here" }),
  ]);
  const dangling = path.join(directory, "dangling", "runtime");
  await assert.rejects(
    seedModule.seed({ root: dangling, seedDirectory, platform: "win32", spawnProcess: fakeInstaller(dangling, []) }),
    (error) => error instanceof seedModule.SeedError && /points at nothing: versions\/v1\/dangling/.test(error.message),
  );
}

function fakeSeed() {
  const directory = temporaryDirectory("thin-seed-");
  fs.mkdirSync(path.join(directory, "bootstrap"));
  fs.writeFileSync(path.join(directory, "bootstrap", "install_seed.py"), "");
  fs.writeFileSync(path.join(directory, "seed.json"), JSON.stringify({
    schema: 1, version: "v1", base: BASE, commit: "a".repeat(40), built_root: "/build/root",
  }));
  archive(path.join(directory, "base.tar.zst"), [
    tarEntry(`bases/${BASE}/python/bin/python3`, "0", Buffer.from("#!/bin/sh\n"), { mode: 0o755 }),
  ]);
  archive(path.join(directory, "version.tar.zst"), [
    tarEntry("versions/v1/version.json", "0", Buffer.from("{}")),
  ]);
  return directory;
}

function fakeInstaller(root, calls, exitCode = 0) {
  return (command, args) => {
    calls.push({ command, args });
    const { EventEmitter } = require("node:events");
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    setImmediate(() => {
      if (exitCode === 0) fs.rmSync(path.join(root, ".seeding"), { force: true });
      else child.stderr.emit("data", "disk full");
      child.emit("close", exitCode);
    });
    return child;
  };
}

async function checkSeed() {
  const seedDirectory = fakeSeed();
  const root = temporaryRoot();
  const calls = [];
  const progress = [];
  const manifest = await seedModule.seed({
    root, seedDirectory, platform: "darwin", onProgress: (value) => progress.push(value),
    spawnProcess: fakeInstaller(root, calls),
  });
  assert.equal(manifest.version, "v1");
  assert.ok(fs.existsSync(path.join(root, "bases", BASE, "python", "bin", "python3")));
  assert.ok(fs.existsSync(path.join(root, "versions", "v1", "version.json")));
  // The sealed copies are not in a seed: the installer makes them from the unpacked files.
  assert.equal(fs.existsSync(path.join(root, "pristine-frontend")), false);
  assert.equal(fs.existsSync(path.join(root, ".seed-work")), false);
  assert.equal(calls[0].command, path.join(root, "bases", BASE, "python", "bin", "python3"));
  assert.deepEqual(calls[0].args.slice(0, 3), ["-I", "-B", path.join(seedDirectory, "bootstrap", "install_seed.py")]);
  assert.deepEqual([...progress].sort((a, b) => a - b), progress, "progress only moves forward");
  assert.equal(progress.at(-1), 100);

  // A flat runtime or anything else already there is left alone.
  const occupied = temporaryRoot();
  fs.mkdirSync(path.join(occupied, "bin"), { recursive: true });
  await assert.rejects(seedModule.seed({ root: occupied, seedDirectory, spawnProcess: fakeInstaller(occupied, []) }),
    /not a version store \(bin\)\. Move them somewhere else, then try again\./);
  // An older command-line install under cli/ is not in the way.
  const withCli = temporaryRoot();
  fs.mkdirSync(path.join(withCli, "cli"), { recursive: true });
  await seedModule.seed({ root: withCli, seedDirectory, platform: "darwin", spawnProcess: fakeInstaller(withCli, []) });

  // An interrupted seed starts over, including its half-finished work.
  const interrupted = temporaryRoot();
  fs.mkdirSync(path.join(interrupted, ".seed-work", "bases", "partial"), { recursive: true });
  fs.writeFileSync(path.join(interrupted, ".seeding"), "1\n");
  await seedModule.seed({ root: interrupted, seedDirectory, platform: "darwin", spawnProcess: fakeInstaller(interrupted, []) });
  assert.equal(fs.existsSync(path.join(interrupted, "bases", "partial")), false);
  assert.equal(fs.existsSync(path.join(interrupted, ".seeding")), false);

  // A failed installer says why, and leaves .seeding so the next start retries.
  const failing = temporaryRoot();
  await assert.rejects(
    seedModule.seed({ root: failing, seedDirectory, platform: "darwin", spawnProcess: fakeInstaller(failing, [], 1) }),
    /disk full/,
  );
  assert.equal(fs.existsSync(path.join(failing, ".seeding")), true);

  // Restore never overwrites code that is there.
  const kept = temporaryRoot();
  fs.mkdirSync(path.join(kept, "repo", "objects"), { recursive: true });
  const refused = await seedModule.restoreBuiltIn({ root: kept, seedDirectory, spawnProcess: fakeInstaller(kept, []) });
  assert.equal(refused.restored, false);
  assert.equal(fs.existsSync(path.join(kept, "versions")), false);
  const empty = temporaryRoot();
  fs.mkdirSync(path.join(empty, "repo"), { recursive: true });
  const installerCalls = [];
  const restored = await seedModule.restoreBuiltIn({
    root: empty, seedDirectory, platform: "darwin", spawnProcess: fakeInstaller(empty, installerCalls),
  });
  assert.equal(restored.restored, true);
  assert.ok(installerCalls[0].args.includes("--point-at-seed"));
}

// --- using a version from the recovery page ---------------------------------
async function checkSeedSafeguards() {
  // Another program holding a file: retried, and a real failure is still one.
  let tries = 0;
  await seedModule.whenUnlocked(() => {
    tries += 1;
    if (tries < 3) throw Object.assign(new Error("locked"), { code: tries === 1 ? "EBUSY" : "EPERM" });
  }, { delayMs: 1 });
  assert.equal(tries, 3);
  tries = 0;
  await assert.rejects(seedModule.whenUnlocked(() => {
    tries += 1;
    throw Object.assign(new Error("locked"), { code: "EACCES" });
  }, { attempts: 2, delayMs: 1 }), /locked/);
  assert.equal(tries, 2);
  tries = 0;
  await assert.rejects(seedModule.whenUnlocked(() => {
    tries += 1;
    throw Object.assign(new Error("gone"), { code: "ENOENT" });
  }, { delayMs: 1 }), /gone/);
  assert.equal(tries, 1, "only a held file is worth waiting for");

  // The real seed path: a rename that is refused twice still finishes.
  {
    const seedDirectory = fakeSeed();
    const root = temporaryRoot();
    const originalRename = fs.renameSync;
    let refused = 0;
    fs.renameSync = (source, target) => {
      if (String(target).includes(path.join("bases", BASE)) && refused < 2) {
        refused += 1;
        throw Object.assign(new Error("held by a scanner"), { code: "EBUSY" });
      }
      return originalRename(source, target);
    };
    try {
      await seedModule.seed({
        root, seedDirectory, spawnProcess: fakeInstaller(root, []), retry: { delayMs: 1 },
      });
    } finally {
      fs.renameSync = originalRename;
    }
    assert.equal(refused, 2);
    assert.ok(fs.existsSync(path.join(root, "bases", BASE)));
  }

  // A full disk stops before anything is written, and says what to do.
  {
    const seedDirectory = fakeSeed();
    const root = temporaryRoot();
    await assert.rejects(
      seedModule.seed({
        root, seedDirectory, spawnProcess: fakeInstaller(root, []),
        statfs: () => ({ bavail: 1024, bsize: 4096 }),
      }),
      (error) => {
        assert.ok(error instanceof seedModule.SeedError);
        assert.match(error.message, /needs about .* GB of free disk space/);
        assert.match(error.message, / free, (\d+ MB|[\d.]+ GB|less than 1 MB) short\./);
        assert.match(error.message, /Free up some space, then try again\./);
        return true;
      },
    );
    assert.equal(fs.existsSync(root), false, "nothing was started");

    // The setup window logs that failure into the root (recovery.js runSetup),
    // and Try again, or the next launch, still gets through once there is room.
    store.appendRecoveryLog(root, "first-run setup failed: needs about 3.3 GB of free disk space");
    assert.equal(store.needsSeed(root), true);
    await seedModule.seed({
      root, seedDirectory, platform: "darwin", spawnProcess: fakeInstaller(root, []),
      statfs: () => ({ bavail: 2 ** 30, bsize: 4096 }),
    });
    assert.ok(fs.existsSync(path.join(root, "versions", "v1", "version.json")), "the retry unpacked the seed");
    assert.ok(fs.existsSync(path.join(root, "recovery.log")), "the log of the failed attempt is kept");

    const sized = JSON.parse(fs.readFileSync(path.join(seedDirectory, "seed.json"), "utf8"));
    sized.unpacked_bytes = 100;
    const roomy = { statfs: () => ({ bavail: 2 ** 20, bsize: 4096 }) };
    seedModule.assertDiskSpace(root, sized, [path.join(seedDirectory, "seed.json")], roomy);
    assert.equal(seedModule.freeBytes(path.join(root, "not", "yet"), () => { throw new Error("no statfs"); }), null,
      "not being able to tell does not stop the install");
  }
}

function checkIdentityRefresh() {
  const seedDirectory = temporaryDirectory("thin-new-shell-");
  const helper = path.join(seedDirectory, "helper", "OpenProgram.app", "Contents", "MacOS");
  fs.mkdirSync(helper, { recursive: true });
  fs.writeFileSync(path.join(helper, "OpenProgram"), "new helper");
  fs.writeFileSync(path.join(seedDirectory, "seed.json"), JSON.stringify({ base: "py3.13-0123456789abcdef" }));
  fs.writeFileSync(path.join(seedDirectory, "shell-compat.json"), '{"min":1,"max":2}\n');
  fs.writeFileSync(path.join(seedDirectory, "openprogram-launcher"), "new launcher");
  fs.chmodSync(path.join(seedDirectory, "openprogram-launcher"), 0o755);

  const root = temporaryRoot();
  const identity = path.join(root, "identity");
  const installedHelper = path.join(identity, "OpenProgram.app", "Contents", "MacOS", "OpenProgram");
  fs.mkdirSync(path.dirname(installedHelper), { recursive: true });
  fs.writeFileSync(installedHelper, "old helper");
  fs.writeFileSync(path.join(identity, "shell-compat.json"), '{"min":1,"max":1}\n');
  fs.writeFileSync(path.join(identity, "python-minor"), "3.12");
  fs.writeFileSync(path.join(identity, "openprogram-launcher"), "old launcher");
  store.writeShellRecord(root, "1.0.0", "v1", "/old/shell");

  assert.equal(store.refreshIdentity(root, seedDirectory, "1.0.0"), false, "the same shell changes nothing");
  assert.equal(fs.readFileSync(path.join(identity, "shell-compat.json"), "utf8"), '{"min":1,"max":1}\n');

  assert.equal(store.refreshIdentity(root, seedDirectory, "1.1.0"), true);
  assert.equal(fs.readFileSync(path.join(identity, "shell-compat.json"), "utf8"), '{"min":1,"max":2}\n');
  assert.equal(fs.readFileSync(path.join(identity, "python-minor"), "ascii"), "3.13");
  assert.equal(fs.readFileSync(path.join(identity, "openprogram-launcher"), "utf8"), "new launcher");
  if (POSIX_MODES) assert.equal(fs.statSync(path.join(identity, "openprogram-launcher")).mode & 0o111, 0o111, "still runnable");
  assert.equal(fs.readFileSync(installedHelper, "utf8"), "new helper", "the helper keeps its path");
  assert.deepEqual(fs.readdirSync(identity).filter((name) => /\.(new|old)$/.test(name)), [], "nothing left behind");

  // Unchanged code leaves the helper's files alone, so its grants stay.
  store.writeShellRecord(root, "1.1.0", "v1", "/old/shell");
  const before = fs.statSync(installedHelper).ino;
  assert.equal(store.refreshIdentity(root, seedDirectory, "1.2.0"), true);
  assert.equal(fs.statSync(installedHelper).ino, before);

  // A failure is logged and left for the next start.
  const messages = [];
  const brokenRoot = temporaryRoot();
  fs.mkdirSync(brokenRoot, { recursive: true });
  fs.writeFileSync(path.join(brokenRoot, "identity"), "not a directory");
  assert.equal(store.refreshIdentity(brokenRoot, seedDirectory, "1.2.0", {
    log: (_root, message) => messages.push(message),
  }), false);
  assert.match(messages[0], /could not refresh/);
  assert.equal(store.refreshIdentity(temporaryRoot(), path.join(seedDirectory, "absent"), "1.2.0"), false,
    "an App without a built-in copy has nothing to refresh from");
}

function checkRelaunchPaths() {
  assert.equal(store.shellExecutable({ APPIMAGE: "/home/a/OpenProgram.AppImage" }, "/tmp/.mount_x/openprogram-desktop"),
    "/home/a/OpenProgram.AppImage", "an AppImage is recorded by its own path, not its mount");
  assert.equal(store.shellExecutable({}, "/opt/OpenProgram/openprogram-desktop"), "/opt/OpenProgram/openprogram-desktop");
  const root = temporaryRoot();
  store.writeShellRecord(root, "1.0.0", "v1", store.shellExecutable({ APPIMAGE: "/home/a/OpenProgram.AppImage" }, "/tmp/.mount_x/app"));
  assert.equal(JSON.parse(fs.readFileSync(path.join(root, "shell.json"), "utf8")).executable, "/home/a/OpenProgram.AppImage");

  assert.deepEqual(store.relaunchOptions({ APPIMAGE: "/home/a/App.AppImage" }, ["/tmp/.mount_x/app", "--flag"]),
    { execPath: "/home/a/App.AppImage", args: ["--flag"] });
  assert.equal(store.relaunchOptions({}, ["/opt/app", "--flag"]), undefined, "elsewhere the default relaunch is right");
  assert.deepEqual(store.relaunchOptions({}, ["/opt/app", "--recovery", "--flag"]), { args: ["--flag"] },
    "a restart from the recovery page does not open it again");
  assert.deepEqual(store.relaunchOptions({}, ["/opt/app", "--open-path=/work", "--flag"]), { args: ["--flag"] },
    "a folder opened from the Explorer menu is opened once");
  assert.deepEqual(store.relaunchOptions({ APPIMAGE: "/a.AppImage" }, ["/x", "--recovery"]), { execPath: "/a.AppImage", args: [] });
  assert.deepEqual(
    store.relaunchOptions({}, ["/opt/app", "--openprogram-relaunch-pid=123", "--flag"], { relaunchPid: 456 }),
    { args: ["--flag", "--openprogram-relaunch-pid=456"] },
    "relaunchOptions replaces stale relaunch pid with the current pid",
  );
}

function checkRunningRelease() {
  const root = temporaryRoot();
  writeVersion(root, "v2");
  writePointer(root);
  fs.writeFileSync(path.join(root, "versions", "v2", "desktop", "package.json"), JSON.stringify({ version: "1.2.3" }));
  assert.equal(store.runningRelease(root), "1.2.3", "the version store's running release, not the shell's");
  fs.rmSync(path.join(root, "versions", "v2", "desktop", "package.json"));
  const manifestPath = path.join(root, "versions", "v2", "version.json");
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  fs.writeFileSync(manifestPath, JSON.stringify({ ...manifest, release: "1.2.4" }));
  assert.equal(store.runningRelease(root), "1.2.4", "falls back to version.json release when package.json is absent");
  assert.equal(store.runningRelease(temporaryRoot()), null);
}

async function checkUseVersion() {
  const root = temporaryRoot();
  writeVersion(root, "v1");
  writeVersion(root, "v2");
  writeVersion(root, "old", { shell_compat: 0 });
  writePointer(root, { version: "v2", probation: "u1", probation_deadline: "9" });
  fs.mkdirSync(path.join(root, "boot"), { recursive: true });
  fs.writeFileSync(path.join(root, "boot", "v1.attempts"), "1\n");
  store.recordDesktopFailure(root, "v1", "1.0.0", new Error("x"));

  await recovery.useVersion({ root, compat: COMPAT, id: "v1", shellVersion: "1.0.0", platform: "darwin" });
  const pointer = pointers.read(root);
  assert.equal(pointer.version, "v1");
  assert.equal(pointer.writer, "shell");
  assert.equal(pointer.probation, "");
  assert.equal(fs.existsSync(path.join(root, "boot", "v1.attempts")), false, "the guard starts counting afresh");
  assert.equal(store.desktopFailed(root, "v1", "1.0.0"), false);
  assert.match(fs.readFileSync(path.join(root, "recovery.log"), "utf8"), /moved to v1/);

  await assert.rejects(recovery.useVersion({ root, compat: COMPAT, id: "old", shellVersion: "1.0.0" }), /can't be started/);
  await assert.rejects(recovery.useVersion({ root, compat: COMPAT, id: "../x", shellVersion: "1.0.0" }), /isn't a version/);

  fs.writeFileSync(path.join(root, "switching"), `${process.pid} ${Math.floor(Date.now() / 1000) + 60}\n`);
  await assert.rejects(recovery.useVersion({ root, compat: COMPAT, id: "v2", shellVersion: "1.0.0" }), /switching versions/);
  fs.rmSync(path.join(root, "switching"));

  // A lost pointer can still be replaced from the list.
  fs.rmSync(path.join(root, "current"));
  fs.rmSync(path.join(root, "current.prev"));
  await recovery.useVersion({ root, compat: COMPAT, id: "v2", shellVersion: "1.0.0", platform: "darwin" });
  assert.equal(pointers.read(root).version, "v2");
}

// --- the loader, against a stand-in Electron --------------------------------
function fakeElectron({ isPackaged = true, windowsLoaded = false, single = true } = {}) {
  const events = { relaunched: 0, exited: [], quit: 0 };
  const windows = [];
  class BrowserWindow {
    constructor(options) {
      this.options = options;
      this.webContents = { isLoading: () => !windowsLoaded, send() {} };
      windows.push(this);
    }
    loadFile(file, options) { this.file = file; this.query = options?.query; return Promise.resolve(); }
    on() {}
    show() {}
    focus() {}
    isDestroyed() { return false; }
    static getAllWindows() { return windows; }
  }
  const app = {
    isPackaged,
    getVersion: () => "1.0.0",
    getAppPath: () => "/app.asar",
    getPath: () => scratch,
    requestSingleInstanceLock: () => single,
    whenReady: () => Promise.resolve(),
    on() {},
    quit() { events.quit += 1; },
    relaunch() { events.relaunched += 1; },
    exit(code) { events.exited.push(code); },
  };
  return {
    electron: {
      app, BrowserWindow, clipboard: { writeText() {} },
      ipcMain: { handle() {}, on() {} },
      Menu: { setApplicationMenu() {}, buildFromTemplate: (value) => value },
    },
    events,
    windows,
  };
}

async function checkMoveToApplications(moveOfferNeeded, offerMoveToApplications) {
  const userData = temporaryDirectory("thin-move-");
  const executable = path.join(userData, "Downloads", "OpenProgram.app", "Contents", "MacOS", "OpenProgram");
  const standIn = (inApplications = false) => ({
    isPackaged: true,
    getPath: () => userData,
    isInApplicationsFolder: () => inApplications,
  });
  const dialog = (response, shown = []) => ({
    showMessageBox: async (options) => { shown.push(options); return { response }; },
  });
  assert.equal(moveOfferNeeded(standIn(), dialog(0), "darwin", executable), true);
  assert.equal(moveOfferNeeded(standIn(true), dialog(0), "darwin", executable), false,
    "/Applications and ~/Applications both count as installed");
  assert.equal(moveOfferNeeded(standIn(), dialog(0), "linux", executable), false);
  assert.equal(moveOfferNeeded({ ...standIn(), isPackaged: false }, dialog(0), "darwin", executable), false);
  assert.equal(moveOfferNeeded({ isPackaged: true }, dialog(0), "darwin", executable), false, "an older Electron API");

  // "Not Now" is remembered for this copy only, and starting goes on.
  const shown = [];
  assert.equal(await offerMoveToApplications({ app: standIn(), dialog: dialog(1, shown) }, { executable }), "declined");
  assert.equal(shown[0].buttons[1], "Not Now");
  assert.equal(moveOfferNeeded(standIn(), dialog(0), "darwin", executable), false);
  assert.equal(moveOfferNeeded(standIn(), dialog(0), "darwin", executable.replace("Downloads", "Desktop")), true);

  // Someone who can write /Applications gets Electron's own move.
  let moved = 0;
  const moving = { ...standIn(), moveToApplicationsFolder: () => { moved += 1; return false; } };
  assert.equal(await offerMoveToApplications({ app: moving, dialog: dialog(0) }, {
    executable, sharedFolderWritable: true,
    copyBundle: () => { throw new Error("not used"); },
  }), "cancelled");
  assert.equal(moved, 1);

  // Someone who can't gets their own Applications folder, and no password prompt.
  const home = path.join(userData, "home");
  const copies = [];
  const relaunched = [];
  const exited = [];
  const personal = {
    ...standIn(),
    moveToApplicationsFolder: () => { throw new Error("would ask for an administrator"); },
    relaunch: (options) => relaunched.push(options),
    exit: (code) => exited.push(code),
  };
  void offerMoveToApplications({ app: personal, dialog: dialog(0) }, {
    executable, home, sharedFolderWritable: false, copyBundle: (source, target) => copies.push([source, target]),
  });
  await new Promise((resolve) => setTimeout(resolve, 10));
  const target = path.join(home, "Applications", "OpenProgram.app");
  assert.deepEqual(copies, [[path.join(userData, "Downloads", "OpenProgram.app"), target]]);
  assert.equal(relaunched[0].execPath, path.join(target, "Contents", "MacOS", "OpenProgram"));
  assert.deepEqual(exited, [0]);

  // A failed move is explained and the App keeps running where it is.
  const warned = [];
  assert.equal(await offerMoveToApplications({
    app: { ...standIn(), moveToApplicationsFolder: () => { throw new Error("no room"); } },
    dialog: { showMessageBox: async (options) => { warned.push(options); return { response: 0 }; } },
  }, { executable, sharedFolderWritable: true }), "failed");
  assert.match(warned[1].message, /couldn't be moved/);
  assert.match(warned[1].detail, /keep running from here/);
}

async function checkLoader() {
  globalThis.__OPENPROGRAM_SHELL_TEST__ = true;
  const load = Module._load;
  const standIn = fakeElectron();
  Module._load = function (request, ...rest) {
    if (request === "electron") return standIn.electron;
    return load.call(this, request, ...rest);
  };
  const fullUpdateModule = require("../shell/full-update");
  const realCreateFullUpdate = fullUpdateModule.createFullUpdate;
  fullUpdateModule.createFullUpdate = () => ({ applyAtStart: () => false, api: { stand: "in" } });
  const {
    acquireSingleInstanceLock, addArchiveModules, moveOfferNeeded, offerMoveToApplications, restartShell, runShell,
    shiftHeld,
  } = require("../shell/loader");
  fullUpdateModule.createFullUpdate = realCreateFullUpdate;
  Module._load = load;
  await checkMoveToApplications(moveOfferNeeded, offerMoveToApplications);

  let released = 0;
  let relaunchedWith = null;
  let exitedCode = null;
  restartShell({
    releaseSingleInstanceLock: () => { released += 1; },
    relaunch: (opts) => { relaunchedWith = opts; },
    exit: (code) => { exitedCode = code; },
  }, {}, ["/opt/app", "--flag"]);
  assert.equal(released, 1);
  assert.equal(exitedCode, 0);
  assert.deepEqual(relaunchedWith, { args: ["--flag", `--openprogram-relaunch-pid=${process.pid}`] });

  let lockCalls = 0;
  const acquired = acquireSingleInstanceLock(
    { requestSingleInstanceLock: () => (++lockCalls >= 3) },
    ["/opt/app", `--openprogram-relaunch-pid=${process.pid}`],
    { waitMs: 500, pollMs: 1, isAlive: () => true, wait: () => {} },
  );
  assert.equal(acquired, true);
  assert.equal(lockCalls, 3);

  const home = temporaryDirectory("thin-home-");
  const homeVariable = process.platform === "win32" ? "USERPROFILE" : "HOME"; // What os.homedir() reads.
  const previousHome = process.env[homeVariable];
  process.env[homeVariable] = home;
  const root = path.join(home, ".openprogram", "runtime");
  const resources = temporaryDirectory("thin-resources-");
  const previousResources = process.resourcesPath;
  process.resourcesPath = resources;
  const noShift = () => false;
  const settle = () => new Promise((resolve) => setTimeout(resolve, 20));
  try {
    // Embedded: today's main.js, which starts itself, and <root> is not read.
    const embedded = fakeElectron({ isPackaged: false });
    const loads = [];
    const realLoad = Module._load;
    Module._load = function (request, ...rest) {
      if (request.endsWith(`${path.sep}main.js`)) {
        loads.push({ request, startsItself: !globalThis.__OPENPROGRAM_SHELL_LOADER__ });
        return {};
      }
      return realLoad.call(this, request, ...rest);
    };
    assert.equal(runShell(embedded.electron, { shiftHeld: () => { throw new Error("not asked"); } }).mode, "embedded");
    Module._load = realLoad;
    assert.deepEqual(loads, [{ request: path.join(__dirname, "..", "main.js"), startsItself: true }]);
    assert.equal(embedded.windows.length, 0);
    assert.equal(fs.existsSync(root), false, "an embedded App never creates the version store");

    // A new root opens the setup page and does not load any version.
    const first = fakeElectron();
    await settle();
    assert.equal(runShell(first.electron, { shiftHeld: noShift }).phase, "setup");
    await settle();
    assert.match(first.windows[0].file, /setup\.html$/);

    // On Windows every window of the App, the setup page included, carries the
    // installer's application id, or toasts are dropped and a pin doubles.
    const identities = [];
    const onWindows = fakeElectron();
    onWindows.electron.app.setAppUserModelId = (id) => identities.push(id);
    assert.equal(runShell(onWindows.electron, { shiftHeld: noShift, platform: "win32" }).phase, "setup");
    await settle();
    const appId = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "package.json"), "utf8")).build.appId;
    assert.deepEqual(identities, [appId], "the id is the one the NSIS shortcut is written with");
    for (const other of ["darwin", "linux"]) {
      const elsewhere = fakeElectron();
      elsewhere.electron.app.setAppUserModelId = (id) => identities.push(`${other}:${id}`);
      runShell(elsewhere.electron, { shiftHeld: noShift, platform: other });
      await settle();
    }
    assert.equal(identities.length, 1, "macOS and Linux have no application id to set");

    // A second instance leaves.
    writeVersion(root, "v2");
    writeVersion(root, "v1");
    writePointer(root);
    const second = fakeElectron({ single: false });
    runShell(second.electron, { shiftHeld: noShift });
    assert.equal(second.events.quit, 1);

    // Holding Shift stops at the recovery page before any version loads.
    fs.writeFileSync(store.desktopEntry(root, "v2"), 'throw new Error("must not load");\n');
    const shifted = fakeElectron();
    assert.equal(runShell(shifted.electron, { shiftHeld: () => true }).phase, "shift");
    await settle();
    assert.match(shifted.windows[0].file, /recovery\.html$/);

    // A version that throws while loading is marked, and the App starts over.
    const broken = fakeElectron();
    assert.equal(runShell(broken.electron, { shiftHeld: noShift }).phase, "failed");
    assert.equal(broken.events.relaunched, 1);
    assert.equal(store.desktopFailed(root, "v2", "1.0.0"), true);

    // The next start loads the fallback, with the contract, and reports it.
    fs.writeFileSync(store.desktopEntry(root, "v1"), `
      exports.start = (context) => { globalThis.__startedWith = context; return Promise.resolve(); };
    `);
    const fallback = fakeElectron();
    const outcome = runShell(fallback.electron, { shiftHeld: noShift });
    assert.equal(outcome.version, "v1");
    await settle();
    const context = globalThis.__startedWith;
    assert.equal(context.runtimeRoot, root);
    assert.equal(context.versionId, "v1");
    assert.equal(context.shellVersion, "1.0.0");
    assert.equal(typeof context.openRecovery, "function");
    assert.equal(typeof context.resolveWorker, "function");
    assert.deepEqual(context.fullUpdate, { stand: "in" }, "a version gets the shell's full update");
    const handshake = JSON.parse(fs.readFileSync(path.join(root, "boot", "v1.desktop-ready"), "utf8"));
    assert.equal(handshake.main_ready, true);
    assert.equal(handshake.window_loaded, true);

    // The shell says where it is, and a controller's request is taken once.
    const record = JSON.parse(fs.readFileSync(path.join(root, "shell.json"), "utf8"));
    assert.equal(record.pid, process.pid);
    assert.equal(record.executable, process.execPath);
    fs.writeFileSync(path.join(root, "shell-relaunch"), "v2\n");
    assert.equal(store.takeRelaunchRequest(root), true);
    assert.equal(store.takeRelaunchRequest(root), false);

    // A trial's desktop check loads the candidate's main process and reports.
    const candidate = path.join(root, "candidate-main.js");
    fs.writeFileSync(candidate, "exports.start = async (context) => { globalThis.__TRIAL__ = context.versionId; };\n");
    process.env.OPENPROGRAM_TRIAL = "1";
    process.env.OPENPROGRAM_TRIAL_DESKTOP_MAIN = candidate;
    const trial = fakeElectron();
    trial.electron.app.setPath = () => {};
    assert.equal(runShell(trial.electron, { shiftHeld: noShift }).mode, "desktop-trial");
    await settle();
    assert.deepEqual(trial.events.exited, [0]);
    assert.equal(globalThis.__TRIAL__, "trial");
    delete process.env.OPENPROGRAM_TRIAL;
    delete process.env.OPENPROGRAM_TRIAL_DESKTOP_MAIN;

    // `--recovery` opens the page the same way Shift does, where Shift can't be read.
    process.argv.push("--recovery");
    const asked = fakeElectron();
    assert.equal(runShell(asked.electron, { shiftHeld: () => assert.fail("explicit recovery needs no probe") }).phase, "shift");
    process.argv.pop();
    await settle();
    assert.match(asked.windows[0].file, /recovery\.html$/);

    // Nothing can be loaded: the recovery page, with no relaunch loop.
    store.recordDesktopFailure(root, "v1", "1.0.0", new Error("x"));
    const nothing = fakeElectron();
    assert.equal(runShell(nothing.electron, { shiftHeld: noShift }).phase, "failed");
    assert.equal(nothing.events.relaunched, 0);
    await settle();
    assert.match(nothing.windows[0].file, /recovery\.html$/);

    // A newer App over this store brings its own version in, behind the progress page.
    const seedDirectory = path.join(resources, "seed");
    fs.mkdirSync(seedDirectory, { recursive: true });
    fs.writeFileSync(path.join(seedDirectory, "seed.json"), JSON.stringify({
      schema: 1, version: "v9", base: BASE, commit: "c".repeat(40), built_root: "/build/root",
    }));
    fs.mkdirSync(path.join(root, "versions", "v1", "desktop"), { recursive: true });
    fs.writeFileSync(path.join(root, "versions", "v1", "desktop", "package.json"), JSON.stringify({ version: "0.9.0" }));
    writePointer(root, { version: "v1" });
    const newer = fakeElectron();
    const adopting = runShell(newer.electron, { shiftHeld: noShift });
    assert.equal(adopting.phase, "adopt");
    assert.equal(adopting.version, "v9");
    await settle();
    assert.match(newer.windows[0].file, /setup\.html$/);
    assert.equal(newer.windows[0].query.mode, "update");
    // This seed has no archives, so bringing it in fails: counted, and the App starts on what it ran.
    for (let waited = 0; waited < 50 && !newer.events.exited.length; waited += 1) await settle();
    assert.deepEqual(newer.events.exited, [0]);
    assert.equal(pointers.read(root).version, "v1");
    assert.equal(seedModule.adoptableSeed(root, seedDirectory, "1.0.0"), null, "not tried again within hours");
    fs.rmSync(seedDirectory, { recursive: true, force: true });
  } finally {
    process.env[homeVariable] = previousHome;
    process.resourcesPath = previousResources;
  }

  {
    const seedDirectory = path.join(path.sep, "openprogram-mac-seed");
    const noProcess = () => assert.fail("Mac startup must not wait for a child process to read Shift");
    const checked = [];
    const read = (value) => (file) => { checked.push(file); return () => value; };
    assert.equal(shiftHeld("darwin", noProcess, { seedDirectory, load: read(true) }), true);
    assert.equal(shiftHeld("darwin", noProcess, { seedDirectory, load: read(false) }), false);
    assert.deepEqual(checked, Array(2).fill(path.join(seedDirectory, "shift-held.node")));
    const missing = () => { throw new Error("old or unavailable module"); };
    assert.equal(shiftHeld("darwin", noProcess, { seedDirectory, load: missing }), false);
    assert.equal(shiftHeld("darwin", noProcess, { seedDirectory, load: read("error") }), false);
    assert.equal(shiftHeld("darwin", noProcess, { load: read(true) }), false);
  }
  {
    const seedDirectory = path.join(path.sep, "openprogram-win-seed");
    const winCalls = [];
    const runner = (command, args, opts) => {
      winCalls.push({ command, args, opts });
      return { status: 7 };
    };
    assert.equal(shiftHeld("win32", runner, { seedDirectory, existsSync: () => true }), true);
    assert.equal(winCalls.length, 1);
    assert.equal(winCalls[0].command, path.join(seedDirectory, "openprogram-launcher.exe"));
    assert.deepEqual(winCalls[0].args, ["--shift-held"]);
    assert.equal(winCalls[0].opts.windowsHide, true);
    assert.ok(winCalls[0].opts.timeout <= 300, "native Windows Shift check uses a tight timeout");
    assert.equal(shiftHeld("win32", () => ({ status: 0 }), { seedDirectory, existsSync: () => true }), false);
    assert.equal(shiftHeld("win32", () => { throw new Error("missing launcher must not run"); }, {
      seedDirectory, existsSync: () => false,
    }), false);
    assert.equal(shiftHeld("win32", () => { throw new Error("missing seedDirectory must not run"); }), false);
    const loaderSource = fs.readFileSync(require.resolve("../shell/loader"), "utf8");
    assert.doesNotMatch(loaderSource, /powershell\.exe|System\.Windows\.Forms/i,
      "Windows cold start must never spawn PowerShell + WinForms to check Shift");
  }
  assert.equal(shiftHeld("linux", () => { throw new Error("unused"); }), false);

  const moduleRoot = temporaryDirectory("thin-asar-");
  fs.mkdirSync(path.join(moduleRoot, "node_modules", "thin-shell-probe"), { recursive: true });
  fs.writeFileSync(path.join(moduleRoot, "node_modules", "thin-shell-probe", "index.js"), "module.exports = 7;\n");
  const before = process.env.NODE_PATH;
  addArchiveModules(moduleRoot);
  assert.equal(process.env.NODE_PATH, before, "the worker's environment is not changed");
  assert.equal(require("thin-shell-probe"), 7, "a version finds the modules in the archive");
}

// --- what the pages and the menu say ----------------------------------------
{
  const shell = path.join(__dirname, "..", "shell");
  const page = fs.readFileSync(path.join(shell, "recovery-page.js"), "utf8");
  const html = fs.readFileSync(path.join(shell, "recovery.html"), "utf8");
  const setup = fs.readFileSync(path.join(shell, "setup.html"), "utf8");
  for (const text of ["OpenProgram can't start right now", "Go back to a previous version", "Didn't start", "Use this version"]) {
    assert.ok(page.includes(text), text);
  }
  assert.ok(html.indexOf("page.js") < html.indexOf("recovery-page.js"), "the language is known before the page's texts");
  for (const text of ["Pick a version to start with", "If none of these work", "Restore the built-in copy", "Copy path"]) {
    assert.ok(html.includes(text), text);
  }
  assert.ok(setup.includes("Setting up OpenProgram..."));
  assert.ok(setup.includes('role="progressbar"'));
  assert.ok(!/<script>/.test(html) && html.includes("script-src 'self'"), "no inline script");

  const main = fs.readFileSync(path.join(__dirname, "..", "main.js"), "utf8");
  const about = main.indexOf('{ role: "about", label:');
  const item = main.indexOf("goBackMenuItem()", about);
  assert.ok(about > 0 && item > about && item - about < 160, "the item sits directly under About");
  assert.match(main, /!isMac && shellContext\?\.openRecovery \? \[\{ type: "separator" \}, goBackMenuItem\(\)\]/,
    "Windows and Linux have it too, with no application menu to put it in");
  assert.match(main, /\.\.\.\(shellContext\?\.openRecovery \? \[goBackMenuItem\(\)\] : \[\]\)/,
    "embedded Apps have nothing to go back to");

  const packageJson = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "package.json"), "utf8"));
  assert.equal(packageJson.main, "shell/loader.js");
  const recovery = packageJson.build.deb.desktop.desktopActions.Recovery;
  assert.match(recovery.Exec, /--recovery$/);
  assert.equal(packageJson.build.deb.desktop.entry.Actions, "Recovery;");
  assert.ok(packageJson.build.files.includes("shell/**"));
  const compat = require("../shell/compat.json");
  assert.ok(Number.isInteger(compat.shell_compat) && compat.min <= compat.shell_compat && compat.shell_compat <= compat.max);
}

/** A sealed version carries main.js and main/ only, so its code may load nothing else. */
function checkVersionCarriesItsOwnCode() {
  const desktop = path.join(__dirname, "..");
  const files = [path.join(desktop, "main.js")];
  const walk = (directory) => {
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      const full = path.join(directory, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name.endsWith(".js")) files.push(full);
    }
  };
  walk(path.join(desktop, "main"));
  for (const file of files) {
    for (const match of fs.readFileSync(file, "utf8").matchAll(/require\(\s*["'](\.{1,2}\/[^"']+)["']\s*\)/g)) {
      const target = path.relative(desktop, path.resolve(path.dirname(file), match[1]));
      assert.ok(target === "main" || target.startsWith(`main${path.sep}`),
        `${path.relative(desktop, file)} loads ${match[1]}, which a sealed version does not carry`);
    }
  }
}

/** The thin shell ships in app.asar and must never depend on apps/desktop/main/. */
function checkThinShellIsSelfContained() {
  const desktop = path.join(__dirname, "..");
  const shellDir = path.join(desktop, "shell");
  for (const entry of fs.readdirSync(shellDir, { withFileTypes: true })) {
    if (!entry.isFile() || !entry.name.endsWith(".js")) continue;
    const file = path.join(shellDir, entry.name);
    for (const match of fs.readFileSync(file, "utf8").matchAll(/require\(\s*["'](\.{1,2}\/[^"']+)["']\s*\)/g)) {
      const target = path.relative(desktop, path.resolve(path.dirname(file), match[1]));
      assert.ok(target.startsWith(`shell${path.sep}`),
        `${path.relative(desktop, file)} loads ${match[1]}, violating thin-shell isolation`);
    }
  }
}

// --- a newer App over an existing store -------------------------------------------
function newerSeed(version = "v9") {
  const directory = temporaryDirectory("thin-newer-seed-");
  fs.mkdirSync(path.join(directory, "bootstrap"));
  fs.writeFileSync(path.join(directory, "bootstrap", "install_seed.py"), "");
  fs.writeFileSync(path.join(directory, "seed.json"), JSON.stringify({
    schema: 1, version, base: BASE, commit: "b".repeat(40), built_root: "/build/root",
  }));
  archive(path.join(directory, "base.tar.zst"), [
    tarEntry(`bases/${BASE}/python/bin/python3`, "0", Buffer.from("#!/bin/sh\n"), { mode: 0o755 }),
  ]);
  archive(path.join(directory, "version.tar.zst"), [
    tarEntry(`versions/${version}/version.json`, "0", Buffer.from(JSON.stringify({ id: version, base: BASE, shell_compat: 1 }))),
    tarEntry(`versions/${version}/desktop/main.js`, "0", Buffer.from("exports.start = () => Promise.resolve();\n")),
  ]);
  return directory;
}

function storeRunning(release) {
  const root = temporaryRoot();
  writeVersion(root, "v1");
  fs.writeFileSync(path.join(root, "versions", "v1", "desktop", "package.json"), JSON.stringify({ version: release }));
  writePointer(root, { version: "v1", last_good: "v1" });
  fs.mkdirSync(path.join(root, "repo"), { recursive: true });
  fs.writeFileSync(path.join(root, "repo", "HEAD"), "ref: refs/heads/local\n");
  return root;
}

async function checkAdopt() {
  const seedDirectory = newerSeed();
  const root = storeRunning("1.0.0");
  assert.equal(seedModule.adoptableSeed(root, seedDirectory, "1.0.0"), null, "an App no newer than the code changes nothing");
  assert.equal(seedModule.adoptableSeed(root, seedDirectory, "0.9.0"), null);
  assert.equal(seedModule.adoptableSeed(root, seedDirectory, "1.1.0").version, "v9");
  assert.equal(seedModule.adoptableSeed(root, seedDirectory, "1.0.0.1").version, "v9", "a four-part release is newer too");
  fs.mkdirSync(path.join(root, "shell"), { recursive: true });
  fs.writeFileSync(path.join(root, "shell", "activate"), "1.1.0#42");
  assert.equal(seedModule.adoptableSeed(root, seedDirectory, "1.1.0"), null,
    "an update that swapped this App in switches to its own prepared version");
  fs.rmSync(path.join(root, "shell", "activate"));

  // Brought in: unpacked beside the kept versions, the new code's own script runs, `current` moves.
  const calls = [];
  let stopped = 0;
  const done = await seedModule.adopt({
    root, seedDirectory, manifest: seedModule.adoptableSeed(root, seedDirectory, "1.1.0"), shellVersion: "1.1.0",
    platform: "darwin", spawnProcess: fakeInstaller(root, calls), stopWorker: async () => { stopped += 1; },
  });
  assert.deepEqual(done, { adopted: true, from: "v1" });
  assert.equal(stopped, 1, "the old version's worker stops before the move");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].command, path.join(root, "bases", BASE, "python", "bin", "python3"));
  assert.ok(calls[0].args.includes(path.join(seedDirectory, "bootstrap", "install_seed.py")), "the newer seed's own script");
  assert.deepEqual(calls[0].args.slice(-1), ["--adopt"]);
  assert.ok(fs.existsSync(path.join(root, "versions", "v9", "desktop", "main.js")));
  assert.ok(fs.existsSync(path.join(root, "versions", "v1", "version.json")), "the old version is kept");
  const moved = pointers.read(root);
  assert.equal(moved.version, "v9");
  assert.equal(moved.writer, "shell");
  assert.deepEqual(pointers.fallback(moved), { version: "v1", base: BASE }, "a new version that fails falls back to the old");
  assert.equal(seedModule.adoptableSeed(root, seedDirectory, "1.1.0"), null, "brought in once");
  // Going back to the old version afterwards is respected.
  pointers.compareAndSet(root, moved.generation, "shell", { version: "v1" });
  assert.equal(seedModule.adoptableSeed(root, seedDirectory, "1.1.0"), null);

  // A failure changes nothing that runs, is counted, and is tried again later, three times at most.
  const failing = storeRunning("1.0.0");
  let clock = 1_000_000;
  const tryOnce = () => seedModule.adopt({
    root: failing, seedDirectory, manifest: seedModule.readSeedManifest(seedDirectory), shellVersion: "1.1.0",
    platform: "darwin", spawnProcess: fakeInstaller(failing, [], 1), stopWorker: async () => { throw new Error("unused"); },
    now: () => clock,
  });
  const first = await tryOnce();
  assert.equal(first.adopted, false);
  assert.match(first.error, /disk full/);
  assert.equal(pointers.read(failing).version, "v1");
  const later = (hours) => seedModule.adoptableSeed(failing, seedDirectory, "1.1.0", { now: clock + hours * 3600_000 });
  assert.equal(later(1), null, "not again within six hours");
  assert.equal(later(7).version, "v9");
  clock += 7 * 3600_000;
  await tryOnce();
  clock += 7 * 3600_000;
  await tryOnce();
  assert.equal(later(7), null, "three failures: left to the updater");
  assert.match(fs.readFileSync(path.join(failing, "recovery.log"), "utf8"), /could not bring in v9/);
}

// --- the shell's own full update ------------------------------------------------
const fullUpdateModule = require("../shell/full-update");
const layerModule = require("../shell/layer");

function checkFullUpdatePieces() {
  const { compareVersions, appTarget } = fullUpdateModule;
  assert.equal(compareVersions("1.8.0", "1.7.0.3"), 1);
  assert.equal(compareVersions("1.7.0", "1.7.0.0"), 0);
  assert.equal(compareVersions("junk", "1.0.0"), -1);
  assert.equal(appTarget({ platform: "darwin", execPath: "/Volumes/OpenProgram/OpenProgram.app/Contents/MacOS/OpenProgram" }), null,
    "an App run from its disk image can't replace itself");
  assert.equal(appTarget({ platform: "linux", execPath: "/opt/OpenProgram/openprogram-desktop", appImage: "" }), null,
    "a deb under /opt is root's");
  assert.equal(layerModule.layerPlatform("darwin", "arm64"), "macos-arm64");
  assert.equal(layerModule.layerPlatform("win32", "x64"), "windows-x86_64");
  assert.equal(layerModule.pointerName("preview", {}), "latest.json");
  assert.equal(layerModule.pointerName("stable", {}), "channel.json");
  const spans = layerModule.mergeRanges([["a", 0, 10], ["b", 20, 10], ["c", 1_000_000, 10]]);
  assert.deepEqual(spans.map((span) => [span.start, span.end]), [[0, 30], [1_000_000, 1_000_010]], "near objects share a request");
  assert.equal(layerModule.mergeRanges(Array.from({ length: 50 }, (_, index) => [`d${index}`, index * 1_000_000, 10])).length, 32);
  const capped = layerModule.mergeRanges(
    [["a", 0, 200], ["b", 200, 200], ["c", 400, 200], ["big", 600, 900]],
    { gap: 1000, limit: 2, maxSpanBytes: 500 },
  );
  assert.deepEqual(capped.map((span) => [span.start, span.end]), [[0, 400], [400, 600], [600, 1500]]);

  // Exclusive write probe respects real ACLs/openSync failures and cleans up.
  const probeDir = temporaryDirectory("thin-probe-");
  assert.equal(store.writableDirectory(probeDir), true);
  assert.deepEqual(fs.readdirSync(probeDir), [], "write probe cleans up its file");
  assert.equal(store.writableDirectory(path.join(probeDir, "missing")), false);
  assert.equal(store.writableDirectory(probeDir, {
    openSync() { throw Object.assign(new Error("EACCES"), { code: "EACCES" }); },
    closeSync() {},
    unlinkSync() {},
  }), false);

  // Windows volume root and non-writable folders return null cleanly from appTarget.
  assert.equal(appTarget({ platform: "win32", execPath: "C:\\OpenProgram.exe" }), null);
  assert.equal(appTarget({ platform: "win32", execPath: path.join(probeDir, "missing", "OpenProgram.exe") }), null);

  // Linux APPIMAGE symlink resolves to the real AppImage file; macOS symlinked .app is refused.
  const realImageDir = path.join(probeDir, "real-apps");
  const realImage = path.join(realImageDir, "OpenProgram.AppImage");
  const linkImage = path.join(probeDir, "OpenProgram-link.AppImage");
  fs.mkdirSync(realImageDir, { recursive: true });
  if (process.platform !== "win32") { // Not every Windows account may link a file, and no AppImage runs there.
    fs.writeFileSync(realImage, "elf");
    fs.symlinkSync(realImage, linkImage);
    assert.deepEqual(appTarget({ platform: "linux", execPath: "/tmp/.mount/app", appImage: linkImage }), {
      kind: "appimage",
      target: fs.realpathSync(realImage),
    });
  }
  const realMacBundle = path.join(probeDir, "RealOpenProgram.app");
  const linkMacBundle = path.join(probeDir, "LinkOpenProgram.app");
  fs.mkdirSync(path.join(realMacBundle, "Contents", "MacOS"), { recursive: true });
  fs.writeFileSync(path.join(realMacBundle, "Contents", "MacOS", "OpenProgram"), "bin");
  fs.symlinkSync(realMacBundle, linkMacBundle, "junction"); // On Windows a junction, which any account may make.
  assert.equal(appTarget({ platform: "darwin", execPath: path.join(linkMacBundle, "Contents", "MacOS", "OpenProgram") }), null);
  assert.deepEqual(appTarget({ platform: "darwin", execPath: path.join(realMacBundle, "Contents", "MacOS", "OpenProgram") }), {
    kind: "mac",
    target: realMacBundle,
  });

  // Windows swap script invariants & BOM + env-var invocation.
  const winScript = fullUpdateModule.WINDOWS_SWAP_SCRIPT;
  assert.match(winScript, /if \(Get-Process -Id \$AppPid -ErrorAction SilentlyContinue\) \{ exit 1 \}/);
  assert.match(winScript, /Test-Path -LiteralPath \$New/);
  assert.match(winScript, /DisplayVersion/);
  assert.match(winScript, /\$App\.TrimEnd\("\\", "\/"\)/);
}

async function checkLayerTransportHardening() {
  const payload = Buffer.from("0123456789abcdef");
  const pack = "pack-0123456789ab.pack";
  let rev = 1;
  let redirectHits = 0;
  let cancelledErrorBody = false;
  const transport = layerModule.createTransport(async (requestUrl, options = {}) => {
    assert.equal(options.redirect, "manual", "layer transport validates redirects hop-by-hop");
    if (requestUrl.endsWith("/evil.json")) {
      return new Response(null, { status: 302, headers: { location: "https://evil.example/payload" } });
    }
    if (requestUrl.endsWith("/404.json")) {
      return new Response(new ReadableStream({
        start(controller) { controller.enqueue(Buffer.from("missing")); },
        cancel() { cancelledErrorBody = true; },
      }), { status: 404 });
    }
    if (requestUrl === `https://github.com/Fzkuji/OpenProgram/releases/download/updates/${pack}`) {
      redirectHits += 1;
      return new Response(null, {
        status: 302,
        headers: { location: `https://release-assets.githubusercontent.com/r${rev}/${pack}` },
      });
    }
    const match = /^https:\/\/release-assets\.githubusercontent\.com\/r(\d+)\//.exec(requestUrl);
    if (match) {
      if (Number(match[1]) !== rev) return new Response("gone", { status: 410 });
      const range = /^bytes=(\d+)-(\d+)$/.exec(options.headers?.Range || "");
      const start = Number(range[1]);
      const end = Number(range[2]);
      return new Response(payload.subarray(start, end + 1), { status: 206 });
    }
    return new Response("bad", { status: 404 });
  });

  await assert.rejects(transport.small("evil.json"), /not GitHub/);
  assert.equal(await transport.small("404.json"), null);
  assert.equal(cancelledErrorBody, true, "error responses cancel their body stream");

  assert.deepEqual(await transport.range(pack, 0, 8), payload.subarray(0, 8));
  assert.deepEqual(await transport.range(pack, 8, 12), payload.subarray(8, 12));
  assert.equal(redirectHits, 1, "layer transport reuses resolved CDN URL across ranges");
  rev = 2;
  assert.deepEqual(await transport.range(pack, 12, 16), payload.subarray(12, 16));
  assert.equal(redirectHits, 2, "410 invalidates cached CDN URL and resolves fresh");

  // Windows Authenticode in full-update.js passes path via environment variable, not $args.
  const fullUpdateSource = fs.readFileSync(require.resolve("../shell/full-update"), "utf8");
  assert.match(fullUpdateSource, /OPENPROGRAM_SIGNATURE_PATH/);
  assert.doesNotMatch(fullUpdateSource, /\$args\[0\]/);
}

async function checkShellRangeResume() {
  const payload = Buffer.from("0123456789abcdef");
  const pack = "pack-0123456789ab.pack";
  const seenRanges = [];
  const bytesEvents = [];
  const fakeFetch = async (_url, options = {}) => {
    const range = options.headers?.Range || "";
    seenRanges.push(range);
    const match = /^bytes=(\d+)-(\d+)$/.exec(range);
    const start = Number(match[1]);
    const end = Number(match[2]);
    assert.equal(end, payload.length - 1);
    const slice = payload.subarray(start, Math.min(start + 4, payload.length));
    let emitted = false;
    const stream = new ReadableStream({
      pull(controller) {
        if (!emitted) {
          emitted = true;
          controller.enqueue(slice);
          if (start + slice.length === payload.length) controller.close();
          return;
        }
        controller.error(new Error("mid-stream reset"));
      },
    });
    return new Response(stream, { status: 206 });
  };
  const transport = layerModule.createTransport(fakeFetch, {
    baseUrl: "http://127.0.0.1:9999",
    onBytes: (n) => bytesEvents.push(n),
  });
  const got = await transport.range(pack, 0, payload.length);
  assert.deepEqual(got, payload);
  assert.deepEqual(seenRanges, ["bytes=0-15", "bytes=4-15", "bytes=8-15", "bytes=12-15"]);
  assert.deepEqual(bytesEvents, [4, 4, 4, 4]);
}

function sortedJson(value) {
  if (Array.isArray(value)) return `[${value.map(sortedJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${sortedJson(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

/**
 * A layer in the published format (official/objects.py write_layer): the
 * objects as zstd frames, then the trees, root last, in one pack.
 */
function packLayer(name, meta, files) {
  const zlib = require("node:zlib");
  const crypto = require("node:crypto");
  const hash = (data) => crypto.createHash("sha256").update(data).digest("hex");
  const frames = [];
  let offset = 0;
  const at = new Map();
  const add = (data) => {
    const digest = hash(data);
    if (!at.has(digest)) {
      const frame = zlib.zstdCompressSync(data);
      at.set(digest, ["", offset, frame.length]);
      frames.push(frame);
      offset += frame.length;
    }
    return { digest, where: at.get(digest) };
  };
  const nested = {};
  for (const file of [...files].sort((a, b) => (a.path < b.path ? -1 : 1))) {
    const parts = file.path.split("/");
    let node = nested;
    for (const part of parts.slice(0, -1)) node = node[part] ||= {};
    node[parts.at(-1)] = file;
  }
  for (const file of files) {
    if (file.symlink) continue;
    const pieces = layerModule.chunkSpans(file.data.length);
    if (pieces.length) file.chunks = pieces.map(([start, length]) => {
      const { digest, where } = add(file.data.subarray(start, start + length));
      return [digest, length, where];
    });
    else file.at = add(file.data).where;
  }
  const visit = (node, top) => {
    const entries = Object.keys(node).sort().map((key) => {
      const value = node[key];
      if (!value.path) {
        const child = visit(value, false);
        return { name: key, tree: child.digest, at: child.where };
      }
      if (value.symlink) return { name: key, symlink: value.symlink };
      const item = { name: key, mode: value.mode || 0o644, size: value.data.length, sha256: hash(value.data) };
      if (value.chunks) item.chunks = value.chunks;
      else item.at = value.at;
      return item;
    });
    const tree = top ? { entries, schema: 3, layer: name, meta } : { entries };
    return add(Buffer.from(sortedJson(tree)));
  };
  const fileFrames = [...at.values()];
  const root = visit(nested, true);
  const bytes = Buffer.concat(frames);
  const pack = `pack-${hash(bytes).slice(0, 12)}.pack`;
  return { pack, bytes, fileFrames, manifest: root.digest, offset: root.where[1], length: root.where[2] };
}

/** A stand-in for the `updates` release: a signed channel.json naming one App layer, and its pack served by range. */
function layerStandIn(version, files, {
  platform = "linux-x86_64", sequence = 7, tamper = false, meta = {}, code = null, runtime = null, commit = "a".repeat(40),
} = {}) {
  const crypto = require("node:crypto");
  const { publicKey, privateKey } = crypto.generateKeyPairSync("ed25519");
  const key = publicKey.export({ format: "der", type: "spki" }).subarray(-32).toString("hex");
  const name = `shell-${platform}`;
  const layer = !files ? null : packLayer(name, { platform, version, executable: "OpenProgram.AppImage", directories: [], ...meta }, files);
  // Every file object altered, as a corrupted or forged pack would be; the trees stay readable.
  if (tamper) for (const [, offset, length] of layer.fileFrames) layer.bytes[offset + length - 2] ^= 0xff;
  const published = { ...(files ? { [name]: layer } : {}) };
  if (code) published.code = packLayer("code", { base: code.base }, code.files);
  if (runtime) published[`runtime-${platform}`] = packLayer(`runtime-${platform}`, { base: runtime.base, platform }, runtime.files);
  const signed = `${JSON.stringify({
    schema: 2, pointer: "channel", announce: true, sequence, version, build: "a".repeat(12), commit,
    published_at: "2026-12-01T00:00:00Z", notes: "", shell_compat: 1,
    layers: Object.fromEntries(Object.entries(published).map(([key, item]) => [key, {
      manifest: item.manifest, pack: item.pack, offset: item.offset, length: item.length, ...(key === name ? { version } : {}),
    }])),
    packs: Object.fromEntries(Object.values(published).map((item) => [item.pack, {
      bytes: item.bytes.length, sha256: crypto.createHash("sha256").update(item.bytes).digest("hex"),
    }])),
  })}\n`;
  const channel = JSON.stringify({ signed, signature: crypto.sign(null, Buffer.from(signed), privateKey).toString("hex") });
  const baseUrl = "http://127.0.0.1:9/updates";
  const asked = [];
  const fetchImpl = async (url, options = {}) => {
    const range = /^bytes=(\d+)-(\d+)$/.exec(options.headers?.Range || "");
    asked.push({ url, range: range ? [Number(range[1]), Number(range[2]) + 1] : null });
    if (url === `${baseUrl}/channel.json`) return new Response(channel);
    const pack = range && Object.values(published).find((item) => url === `${baseUrl}/${item.pack}`);
    if (pack) return new Response(pack.bytes.subarray(Number(range[1]), Number(range[2]) + 1), { status: 206 });
    return new Response("Not Found", { status: 404 });
  };
  const fetched = () => asked.filter((item) => item.range).reduce((sum, item) => sum + item.range[1] - item.range[0], 0);
  return { fetchImpl, asked, fetched, keys: [key], baseUrl, layer, code: published.code };
}

async function checkFullUpdate() {
  const crypto = require("node:crypto");
  const home = temporaryDirectory("thin-full-");
  const appImage = path.join(home, "Apps", "OpenProgram.AppImage");
  fs.mkdirSync(path.dirname(appImage), { recursive: true });
  // 3 MiB in 12 pieces; the new App differs in one of them.
  const old = Buffer.concat([Buffer.from("\x7fELF", "latin1"), crypto.randomBytes(3 * 1024 * 1024 - 4)]);
  const next = Buffer.from(old);
  crypto.randomBytes(1000).copy(next, 5 * 256 * 1024 + 10);
  fs.writeFileSync(appImage, old, { mode: 0o755 });
  const root = path.join(home, "runtime");
  fs.mkdirSync(root, { recursive: true });
  const exits = [];
  const spawned = [];
  let clock = 1_000_000;
  const app = { isPackaged: true, whenReady: () => Promise.resolve(), getPath: () => home, exit: (code) => exits.push(code) };
  const make = (shellVersion, standIn, extra = {}) => fullUpdateModule.createFullUpdate({
    app, root, shellVersion, platform: "linux", arch: "x64", execPath: appImage, appImage,
    fetchImpl: standIn.fetchImpl, keys: standIn.keys, baseUrl: standIn.baseUrl, now: () => clock, pid: 999999,
    updateChannel: () => "stable",
    spawnImpl: (command, args, options) => {
      spawned.push({ command, args, options });
      return { unref() {} };
    },
    ...extra,
  });
  const files = () => [{ path: "OpenProgram.AppImage", data: next, mode: 0o755 }];

  const github = layerStandIn("1.8.0", files());
  const update = make("1.7.0", github);
  assert.deepEqual(await update.api.available(), { version: "1.8.0", installsInPlace: true });
  assert.equal(await make("1.8.0", github).api.available(), null, "an App on the latest release has nothing to take");
  assert.equal(github.fetched(), 0, "looking for it downloads nothing");
  assert.equal(update.api.ready(), null);

  // Download: only the piece that changed, not the App.
  const seen = [];
  assert.deepEqual(await update.api.prepare((downloaded, total, phase) => seen.push([downloaded, total, phase])), { version: "1.8.0", kind: "appimage" });
  const piece = github.fetched() - github.layer.length;
  assert.ok(piece > 0 && piece < 300 * 1024, `one 256 KiB piece is fetched, not ${next.length} bytes (fetched ${github.fetched()})`);
  assert.equal(seen.at(-1)[0], seen.at(-1)[1], "the progress reaches its total");
  assert.equal(seen.at(-1)[2], "staging_app", "full-update transitions to staging_app once assembly starts");
  assert.match(fs.readFileSync(path.join(__dirname, "..", "shell", "full-update.js"), "utf8"), /require\("original-fs"\)/);
  assert.match(fs.readFileSync(path.join(__dirname, "..", "shell", "layer.js"), "utf8"), /require\("original-fs"\)/);
  assert.deepEqual(update.api.ready(), { version: "1.8.0", installsInPlace: true });
  const placed = path.join(fullUpdateModule.stagingRoot(appImage), "OpenProgram.AppImage");
  assert.deepEqual(fs.readFileSync(placed), next, "assembled beside the App, byte for byte");
  if (POSIX_MODES) assert.equal(fs.statSync(placed).mode & 0o111, 0o111);
  assert.deepEqual(fs.readFileSync(appImage), old, "nothing replaced while this App runs");

  // The next start puts it in place and opens it instead of starting this App.
  assert.equal(make("1.7.0", github).applyAtStart(), true);
  assert.deepEqual(exits, [0]);
  assert.equal(spawned.at(-1).command, "/bin/sh");
  assert.deepEqual(spawned.at(-1).args.slice(-5), ["swap", "999999", appImage, placed, "1"]);
  assert.equal(spawned.at(-1).options.detached, true);
  // Twice it did not take its place (still 1.7.0): given up, and not assembled again.
  assert.equal(make("1.7.0", github).applyAtStart(), true);
  assert.equal(make("1.7.0", github).applyAtStart(), false);
  assert.equal(fs.existsSync(placed), false);
  await assert.rejects(make("1.7.0", github).api.prepare(() => {}, { automatic: true }), /could not be put in place/);
  // A click tries it again: what was in the way may be gone.
  assert.deepEqual(await make("1.7.0", github).api.prepare(), { version: "1.8.0", kind: "appimage" });
  assert.match(fs.readFileSync(path.join(root, "recovery.log"), "utf8"), /did not take its place/);

  // Assembled again from what is kept: nothing more is fetched. Once the new App runs, what is left goes.
  fs.rmSync(path.join(root, "full-update"), { recursive: true, force: true });
  const kept = layerStandIn("1.8.0", files());
  await make("1.7.0", kept).api.prepare();
  assert.equal(kept.fetched(), 0, "the objects are kept in <runtime>/objects");
  assert.ok(fs.existsSync(placed));
  assert.equal(make("1.8.0", kept).applyAtStart(), false);
  assert.equal(fs.existsSync(placed), false);
  assert.equal(fs.existsSync(path.dirname(path.dirname(placed))), false, "the hidden folder goes with it");

  // Anything that does not check out is never staged.
  fs.rmSync(path.join(root, "full-update"), { recursive: true, force: true });
  fs.rmSync(path.join(root, "objects"), { recursive: true, force: true });
  const tampered = layerStandIn("1.8.0", files(), { tamper: true });
  await assert.rejects(make("1.7.0", tampered).api.prepare(), /does not match|decompress/);
  assert.equal(make("1.7.0", tampered).api.ready(), null);
  const forged = layerStandIn("1.8.0", files());
  forged.keys = layerStandIn("1.8.0", files()).keys;
  await assert.rejects(make("1.7.0", forged).api.prepare(), /signature/);
  fs.writeFileSync(path.join(root, "channel-seen.json"), JSON.stringify({ sequence: 9 }));
  await assert.rejects(make("1.7.0", layerStandIn("1.8.0", files(), { sequence: 8 })).api.prepare(), /older than 9/);
  fs.rmSync(path.join(root, "channel-seen.json"));

  // Restart to update from a version: stop the running worker first, then open the new App now.
  exits.length = 0;
  clock += 1;
  const order = [];
  const restart = make("1.7.0", layerStandIn("1.8.0", files()), {
    stopWorker: async () => { order.push("stopWorker"); },
    spawnImpl: (command, args, options) => {
      order.push("spawnApply");
      spawned.push({ command, args, options });
      return { unref() {} };
    },
  });
  await restart.api.prepare();
  assert.equal(await restart.api.apply(), "");
  await new Promise((resolve) => setTimeout(resolve, 350));
  assert.deepEqual(order, ["stopWorker", "spawnApply"], "the running worker stops before the swap script starts");
  assert.deepEqual(exits, [0]);
  assert.equal(spawned.at(-1).args.at(-1), "1");
}

/** A macOS App: a tree with links and empty folders, its unchanged files and pieces taken from the running App. */
async function checkMacAssembly() {
  if (process.platform === "win32") return; // A macOS App holds symbolic links with "/" in them.
  const crypto = require("node:crypto");
  const home = temporaryDirectory("thin-mac-");
  const bundle = path.join(home, "Applications", "OpenProgram.app");
  const program = crypto.randomBytes(2 * 1024 * 1024);
  const write = (relative, data, mode = 0o644) => {
    fs.mkdirSync(path.dirname(path.join(bundle, relative)), { recursive: true });
    fs.writeFileSync(path.join(bundle, relative), data, { mode });
  };
  write("Contents/MacOS/OpenProgram", program, 0o755);
  write("Contents/Resources/same.txt", "unchanged");
  write("Contents/Resources/notes.txt", "old notes");
  const nextProgram = Buffer.from(program);
  crypto.randomBytes(100).copy(nextProgram, 7 * 256 * 1024);
  const big = crypto.randomBytes(400_000);
  const files = [
    { path: "Contents/MacOS/OpenProgram", data: nextProgram, mode: 0o755 },
    { path: "Contents/Resources/same.txt", data: Buffer.from("unchanged") },
    { path: "Contents/Resources/notes.txt", data: Buffer.from("new notes") },
    { path: "Contents/Resources/added.bin", data: big },
    { path: "Contents/Frameworks/Current", symlink: "../Resources" },
  ];
  const github = layerStandIn("1.8.0", files, { platform: "macos-arm64",
    meta: { executable: "Contents/MacOS/OpenProgram", directories: ["Contents/Resources/empty"] } });
  const ran = [];
  const update = fullUpdateModule.createFullUpdate({
    app: { exit() {}, getPath: () => home }, root: path.join(home, "runtime"), shellVersion: "1.7.0",
    platform: "darwin", arch: "arm64", execPath: path.join(bundle, "Contents", "MacOS", "OpenProgram"),
    fetchImpl: github.fetchImpl, keys: github.keys, baseUrl: github.baseUrl, updateChannel: () => "stable",
    run: (command, args) => {
      ran.push([path.basename(command), args[0]]);
      if (command.endsWith("codesign") && args[0] === "-dv") return { status: 0, stdout: "", stderr: "TeamIdentifier=TEAM123\n" };
      if (command.endsWith("plutil")) return { status: 0, stdout: "1.8.0\n", stderr: "" };
      return { status: 0, stdout: "", stderr: "" };
    },
  });
  await update.api.prepare();
  const staged = path.join(fullUpdateModule.stagingRoot(bundle), "OpenProgram.app");
  for (const file of files) {
    const at = path.join(staged, ...file.path.split("/"));
    if (file.symlink) assert.equal(fs.readlinkSync(at), file.symlink);
    else assert.deepEqual(fs.readFileSync(at), file.data, file.path);
  }
  assert.equal(fs.statSync(path.join(staged, "Contents/MacOS/OpenProgram")).mode & 0o777, 0o755);
  assert.ok(fs.statSync(path.join(staged, "Contents/Resources/empty")).isDirectory(), "empty folders are kept");
  const fetched = github.fetched() - github.layer.length;
  assert.ok(fetched < big.length + 300 * 1024, `only the new file, the changed one and one piece are fetched (${fetched})`);
  assert.ok(ran.some(([tool, first]) => tool === "codesign" && first === "--verify"), "the signature is checked");
  assert.deepEqual(fs.readFileSync(path.join(bundle, "Contents/Resources/notes.txt"), "utf8"), "old notes", "the running App is untouched");

  // macTeam rejects codesign non-zero exit even if TeamIdentifier appears in output.
  const failingCodesign = fullUpdateModule.createFullUpdate({
    app: { exit() {}, getPath: () => home }, root: path.join(home, "runtime-fail-team"), shellVersion: "1.7.0",
    platform: "darwin", arch: "arm64", execPath: path.join(bundle, "Contents", "MacOS", "OpenProgram"),
    fetchImpl: github.fetchImpl, keys: github.keys, baseUrl: github.baseUrl, updateChannel: () => "stable",
    run: () => ({ status: 1, stdout: "", stderr: "TeamIdentifier=TEAM123\n" }),
  });
  await assert.rejects(failingCodesign.api.prepare(), /no developer signature/);
}

/** The layer reader reads what the publisher writes (official/publish.py), where its Python is here. */
async function checkLayerMatchesPublisher() {
  const { spawnSync } = require("node:child_process");
  const repository = path.resolve(__dirname, "..", "..", "..");
  const python = process.env.OPENPROGRAM_PYTHON || "python3";
  const probe = spawnSync(python, ["-c", "import zstandard, openprogram.operations.self_update.official.publish"],
    { cwd: repository, encoding: "utf8" });
  if (probe.status !== 0) return;
  const directory = temporaryDirectory("thin-publisher-");
  const bundle = path.join(directory, "app", "OpenProgram.app");
  fs.mkdirSync(path.join(bundle, "Contents", "MacOS"), { recursive: true });
  fs.writeFileSync(path.join(bundle, "Contents", "MacOS", "OpenProgram"), require("node:crypto").randomBytes(1_500_000), { mode: 0o755 });
  fs.writeFileSync(path.join(bundle, "Contents", "Info.txt"), "hi");
  fs.symlinkSync("../Info.txt", path.join(bundle, "Contents", "MacOS", "link"));
  const done = spawnSync(python, ["-c", `
import json, sys
from pathlib import Path
from openprogram.operations.self_update.official import objects, publish
root = Path(sys.argv[1])
entries, readers = objects.scan_tree(root / "app" / "OpenProgram.app")
ref, layer, pack = publish.write_layer(root / "packs", "shell-macos-arm64", {"version": "9.0.0"}, entries, readers,
                                       publish.Live(), level=3)
print(json.dumps({"manifest": ref.manifest, "pack": ref.where.pack, "offset": ref.where.offset, "length": ref.where.length}))
`, directory], { cwd: repository, encoding: "utf8" });
  assert.equal(done.status, 0, done.stderr);
  const ref = JSON.parse(done.stdout);
  const transport = { range: async (pack, start, end) => fs.readFileSync(path.join(directory, "packs", pack)).subarray(start, end) };
  const objects = new layerModule.ObjectStore(path.join(directory, "objects"));
  const layer = await layerModule.loadLayer(transport, objects, "shell-macos-arm64",
    { manifest: ref.manifest, where: { pack: ref.pack, offset: ref.offset, length: ref.length } });
  assert.deepEqual(layer.entries.map((entry) => [entry.path, entry.symlink, entry.chunks.length]),
    [["Contents/Info.txt", null, 0], ["Contents/MacOS/OpenProgram", null, 6], ["Contents/MacOS/link", "../Info.txt", 0]]);
  const program = layer.entries[1];
  const wanted = new Map(program.chunks.map(([digest]) => [digest, layer.objects.get(digest)]));
  await layerModule.fetchObjects(transport, objects, wanted, new Map(program.chunks));
  assert.equal(await objects.join(program), true);
  assert.deepEqual(fs.readFileSync(objects.path(program.sha256)), fs.readFileSync(path.join(bundle, "Contents", "MacOS", "OpenProgram")));
}

/** The recovery page's Download: offered when there is a newer App, downloaded only on the click. */
async function checkRecoveryDownload() {
  const { createShellWindows } = require("../shell/recovery");
  const root = temporaryDirectory("thin-recovery-download-");
  const handlers = {};
  const sent = [];
  const windows = [];
  class BrowserWindow {
    constructor() { this.webContents = { send: (channel, value) => sent.push([channel, value]) }; windows.push(this); }
    loadFile() { return Promise.resolve(); }
    on() {}
    isDestroyed() { return false; }
  }
  const calls = [];
  const fullUpdate = {
    ready: () => null,
    available: async () => ({ version: "1.8.0", installsInPlace: true }),
    prepare: async (onProgress) => { calls.push("prepare"); onProgress(5, 10); onProgress(10, 10); return { version: "1.8.0" }; },
    apply: async () => { calls.push("apply"); return ""; },
  };
  const shellWindows = createShellWindows({
    app: { whenReady: () => Promise.resolve(), getPath: () => root },
    BrowserWindow, ipcMain: { handle: (name, fn) => { handlers[name] = fn; }, on() {} },
    clipboard: { writeText() {} }, root, compat: { min: 1, max: 1 }, shellVersion: "1.7.0", seedDirectory: root,
    fullUpdate,
  });
  await shellWindows.openRecovery("failed");
  const event = { sender: windows[0].webContents };
  assert.deepEqual(await handlers["shell:recovery-app-update"](event), { version: "1.8.0" });
  assert.deepEqual(calls, [], "offering it downloads nothing");
  assert.deepEqual(await handlers["shell:recovery-download-app"](event), { ok: true });
  assert.deepEqual(calls, ["prepare", "apply"], "the click downloads, then restarts into it");
  assert.deepEqual(sent.at(-1), ["shell:download", { downloaded: 10, total: 10 }]);
  fullUpdate.prepare = async () => { throw new Error("the download stalled"); };
  assert.deepEqual(await handlers["shell:recovery-download-app"](event), { ok: false, message: "the download stalled" });
  fullUpdate.available = async () => null;
  assert.equal(await handlers["shell:recovery-app-update"](event), null, "nothing newer: no row");
  await assert.rejects(async () => handlers["shell:recovery-app-update"]({ sender: {} }), /not a shell window/);
}

/**
 * A release that changes only the code, on an installation whose own updater
 * is broken: the new version's package is written here and installs itself.
 */
async function checkCodeUpdate() {
  if (process.platform === "win32") return; // The stand-in for Python is a shell script.
  const { spawn, spawnSync } = require("node:child_process");
  const home = temporaryDirectory("thin-code-");
  const root = path.join(home, "runtime");
  const base = `py3.12-${"a".repeat(16)}`;
  const version = (id, python, extra = {}) => {
    const venv = path.join(root, "versions", id, "venv");
    fs.mkdirSync(path.join(venv, "bin"), { recursive: true });
    fs.mkdirSync(path.join(venv, "lib", "python3.12", "site-packages", "openprogram"), { recursive: true });
    fs.writeFileSync(path.join(venv, "lib", "python3.12", "site-packages", "openprogram", "same.py"), "SAME = 1\n");
    fs.writeFileSync(path.join(venv, "bin", "python"), python, { mode: 0o755 });
    fs.writeFileSync(path.join(root, "versions", id, "version.json"), JSON.stringify({
      id, base, commit: "b".repeat(40), parent: null, ...extra,
    }));
  };
  // The running version's Python does not start at all; the one before it does, and stands in for the new updater.
  const held = path.join(home, "self-updates");
  version("20260102-new", "#!/bin/sh\nexit 1\n", { official: { commit: "c".repeat(40), sequence: 5 } });
  version("20260101-old", `#!/bin/sh
case "$*" in *--can-run) exit 0;; esac
echo "$@" >> "${home}/ran"
echo "\${PYTHONPATH:-none} \${OPENPROGRAM_APP_PATH:-none}" >> "${home}/env"
echo 'OPENPROGRAM_PROGRESS {"phase":"building","downloaded":0,"total":0}' >&2
case "$*" in
  *--prepare*) mkdir -p "${held}/su_1"
    echo '{"update_id":"su_1"}' > "${held}/active.json"
    echo '{"phase":"ready","detail":{"held":true,"latest_version":"1.8.0"}}' > "${held}/su_1/state.json"
    echo '{"ok":true,"prepared":true}';;
  *) rm "${held}/active.json"; echo '{"ok":true,"applied":true}';;
esac
`);
  fs.mkdirSync(path.join(root, "bases", base), { recursive: true });
  fs.writeFileSync(path.join(root, "current"), `schema=1\ngeneration=1\nversion=20260102-new\nbase=${base}\nlast_good=20260101-old\nlast_good_base=${base}\n`);
  const rescue = "source/openprogram/operations/self_update/official/rescue.py";
  const files = () => [
    { path: rescue, data: Buffer.from("print('new')\n") },
    { path: "source/openprogram/same.py", data: Buffer.from("SAME = 1\n") },
    { path: "source/docs/page.html", data: Buffer.from("<p>") },
    { path: "frontend/index.html", data: Buffer.from("<html>") },
  ];
  const restarts = [];
  const app = { getPath: () => home, exit() {} };
  const make = (standIn) => fullUpdateModule.createFullUpdate({
    app, root, shellVersion: "1.8.0", platform: "linux", arch: "x64", execPath: "/opt/OpenProgram/openprogram", appImage: "",
    fetchImpl: standIn.fetchImpl, keys: standIn.keys, baseUrl: standIn.baseUrl, updateChannel: () => "stable",
    restart: () => restarts.push(1),
    codeUpdates: (options) => require("../shell/code-update").createCodeUpdate({
      ...options, spawnImpl: spawn, run: spawnSync,
      environment: { ...process.env, PYTHONPATH: "/old", OPENPROGRAM_APP_PATH: "/opt/OpenProgram" },
    }),
  });
  const standIn = layerStandIn("1.8.0", null, { sequence: 6, code: { base, files: files() } });
  const update = make(standIn);
  assert.equal(update.api.canReplace(), false, "a deb: the App itself can't be replaced");
  assert.deepEqual(await update.api.available(), { version: "1.8.0", installsInPlace: true });
  assert.equal(await make(layerStandIn("1.8.0", null, { sequence: 5, code: { base, files: files() } })).api.available(), null,
    "code this computer already has is no update");
  const phases = [];
  assert.deepEqual(await update.api.prepare((_done, _total, phase) => phases.push(phase)), { version: "1.8.0", kind: "code" });
  assert.ok(phases.includes("downloading") && phases.includes("building"), "its progress is the new updater's");
  const script = path.join(root, "updater", standIn.code.manifest.slice(0, 16), rescue);
  assert.equal(fs.readFileSync(script, "utf8"), "print('new')\n");
  assert.match(fs.readFileSync(path.join(home, "ran"), "utf8"), /^-I -B .*rescue\.py --prepare --json --from .*from\n$/);
  assert.equal(fs.readFileSync(path.join(home, "env"), "utf8"), "none none\n", "nothing of the installed version or App reaches it");
  assert.ok(fs.existsSync(path.join(path.dirname(script), "..", "..", "..", "..", "..", "from", "channel.json")));
  assert.equal(fs.existsSync(path.join(root, "updater", standIn.code.manifest.slice(0, 16), "source", "docs")), false);
  // It waits for a restart, also for the App started next.
  assert.deepEqual(make(standIn).api.ready(), { version: "1.8.0", installsInPlace: true });
  assert.deepEqual(await make(standIn).api.prepare(), { version: "1.8.0", kind: "code" }, "prepared once");
  assert.equal(fs.readFileSync(path.join(home, "ran"), "utf8").trim().split("\n").length, 1);
  assert.equal(await make(standIn).api.apply(), "");
  assert.match(fs.readFileSync(path.join(home, "ran"), "utf8"), /--apply --json/);
  await new Promise((resolve) => { setTimeout(resolve, 350); });
  assert.deepEqual(restarts, [1], "the App starts again on it");
  assert.equal(make(standIn).api.ready(), null);

  // An object that lost its bytes is fetched again instead of failing every time.
  const digest = layerModule.sha256(Buffer.from("print('new')\n"));
  const object = path.join(root, "objects", digest.slice(0, 2), digest.slice(2));
  fs.chmodSync(object, 0o644);
  fs.writeFileSync(object, "");
  await make(standIn).api.prepare();
  assert.equal(fs.readFileSync(script, "utf8"), "print('new')\n");
  // With no Python that starts, the reason is said and kept.
  fs.writeFileSync(path.join(root, "versions", "20260101-old", "venv", "bin", "python"), "#!/bin/sh\nexit 1\n");
  fs.rmSync(path.join(held, "active.json"));
  await assert.rejects(make(standIn).api.prepare(), /no Python on this computer starts, and none is published for it/);
  assert.match(fs.readFileSync(path.join(root, "recovery.log"), "utf8"), /no route brought the update in/);
  // Where it is published, the runtime is fetched again and put in place of the damaged one.
  const working = fs.readFileSync(path.join(home, "ran"), "utf8").trim().split("\n").length;
  const python = Buffer.from(`#!/bin/sh
case "$*" in *--can-run) exit 0;; esac
echo "$@" >> "${home}/ran"
echo '{"ok":true,"prepared":true}'
`);
  const damaged = path.join(root, "bases", base, "python", "bin", "python3");
  fs.mkdirSync(path.dirname(damaged), { recursive: true });
  fs.writeFileSync(damaged, "damaged", { mode: 0o755 });
  const withRuntime = layerStandIn("1.8.0", null, {
    sequence: 6, code: { base, files: files() },
    runtime: { base, files: [{ path: "python/bin/python3", data: python, mode: 0o755 }] },
  });
  assert.deepEqual(await make(withRuntime).api.prepare(), { version: "1.8.0", kind: "code" });
  assert.deepEqual(fs.readFileSync(damaged), python);
  const ran = fs.readFileSync(path.join(home, "ran"), "utf8").trim().split("\n");
  assert.equal(ran.length, working + 1);
  assert.ok(ran.at(-1).endsWith(`--root ${root}`), "with no version's Python to run it, it is told which installation it is for");
  assert.ok(fs.readdirSync(path.join(root, "trash")).some((name) => name.startsWith("base-damaged-")));
}

/** The swap scripts, for real, on this computer's shell. */
function checkSwapScripts() {
  if (process.platform === "win32") return;
  const { spawnSync } = require("node:child_process");
  const directory = temporaryDirectory("thin-swap-");
  // An AppImage: one rename over the file.
  const image = path.join(directory, "OpenProgram.AppImage");
  fs.writeFileSync(image, "old");
  const stagedImage = path.join(fullUpdateModule.stagingRoot(image), "OpenProgram.AppImage");
  fs.mkdirSync(path.dirname(stagedImage), { recursive: true });
  fs.writeFileSync(stagedImage, "new");
  let result = spawnSync("/bin/sh", ["-c", fullUpdateModule.APPIMAGE_SWAP_SCRIPT, "swap", "999999", image, stagedImage, "0"]);
  assert.equal(result.status, 0, String(result.stderr));
  assert.equal(fs.readFileSync(image, "utf8"), "new");
  assert.equal(fs.existsSync(path.dirname(path.dirname(stagedImage))), false, "the hidden folder goes");
  // A macOS App bundle: swapped whole (atomically where the disk can), the old one removed.
  const bundle = path.join(directory, "OpenProgram.app");
  fs.mkdirSync(path.join(bundle, "Contents"), { recursive: true });
  fs.writeFileSync(path.join(bundle, "Contents", "version"), "old");
  const stagedBundle = path.join(fullUpdateModule.stagingRoot(bundle), "OpenProgram.app");
  fs.mkdirSync(path.join(stagedBundle, "Contents"), { recursive: true });
  fs.writeFileSync(path.join(stagedBundle, "Contents", "version"), "new");
  result = spawnSync("/bin/sh", ["-c", fullUpdateModule.MAC_SWAP_SCRIPT, "swap", "999999", bundle, stagedBundle, "0"]);
  assert.equal(result.status, 0, String(result.stderr));
  assert.equal(fs.readFileSync(path.join(bundle, "Contents", "version"), "utf8"), "new");
  assert.equal(fs.existsSync(stagedBundle), false);
  assert.deepEqual(fs.readdirSync(directory).sort(), ["OpenProgram.AppImage", "OpenProgram.app"], "nothing left beside the App");
  // Missing staged App leaves the existing App untouched.
  result = spawnSync("/bin/sh", ["-c", fullUpdateModule.MAC_SWAP_SCRIPT, "swap", "999999", bundle, path.join(directory, "missing.app"), "0"]);
  assert.equal(result.status, 0, String(result.stderr));
  assert.equal(fs.readFileSync(path.join(bundle, "Contents", "version"), "utf8"), "new");
}

(async () => {
  checkVersionCarriesItsOwnCode();
  checkThinShellIsSelfContained();
  checkFullUpdatePieces();
  await checkLayerTransportHardening();
  await checkShellRangeResume();
  checkSwapScripts();
  await checkAdopt();
  await checkFullUpdate();
  await checkCodeUpdate();
  await checkLayerMatchesPublisher();
  await checkMacAssembly();
  await checkRecoveryDownload();
  await checkExtraction();
  await checkSeed();
  await checkWindowsLinks();
  await checkSeedSafeguards();
  checkIdentityRefresh();
  checkRelaunchPaths();
  checkRunningRelease();
  await checkUseVersion();
  await checkLoader();
  console.log("thin shell checks passed");
  process.exit(0);
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
