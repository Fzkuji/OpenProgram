"use strict";
// Where installed programs say they are: the App Paths and Uninstall keys of
// the Windows registry, and Spotlight's index of bundle identifiers on macOS.
// Both are only read. They name the folder of an editor that is not in the
// place its installer proposes, and not on PATH either.

const APP_PATHS = "Software\\Microsoft\\Windows\\CurrentVersion\\App Paths";
const UNINSTALL = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall";
const WINDOWS_KEYS = [
  `HKCU\\${APP_PATHS}`, `HKLM\\${APP_PATHS}`,
  `HKCU\\${UNINSTALL}`, `HKLM\\${UNINSTALL}`,
  "HKLM\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall",
];
const READ_OPTIONS = { encoding: "buffer", windowsHide: true, timeout: 5_000, maxBuffer: 32 * 1024 * 1024 };
// `reg` writes in the console's code page, which it does not name. A path
// with other letters than ASCII is read in each of these; the one that names
// a file on the disk is right.
const CODE_PAGES = ["utf-8", "gbk", "big5", "shift_jis", "euc-kr", "windows-1252", "windows-1251", "windows-1250", "ibm866"];

function run(execFileImpl, program, args) {
  return new Promise((resolve) => {
    try {
      // reg answers 1 for a key that does not exist.
      execFileImpl(program, args, READ_OPTIONS, (error, stdout) => resolve(error ? Buffer.alloc(0) : Buffer.from(stdout || "")));
    } catch { resolve(Buffer.alloc(0)); }
  });
}

/** The ways to read a value of `reg`'s output, given as one character per byte. */
function readings(value) {
  // eslint-disable-next-line no-control-regex
  if (/^[\x00-\x7f]*$/.test(value)) return [value];
  const bytes = Buffer.from(value, "latin1"), found = new Set();
  for (const name of CODE_PAGES) {
    try { found.add(new TextDecoder(name, { fatal: true }).decode(bytes)); } catch { /* not in this code page */ }
  }
  return [...found];
}

/** `"C:\X\Code.exe",0` or `C:\X\Code.exe` → the program's path. */
const programOf = (value) => value.replace(/,\s*-?\d+$/, "").trim().replace(/^"([^"]*)".*$/, "$1");

/** What the registry says of installed programs: `programs`, the paths of
 * executables, and `folders`, the folders programs were installed to. */
function parseRegistry(output) {
  const programs = new Set(), folders = new Set();
  let key = "";
  for (const line of output.toString("latin1").split(/\r?\n/)) {
    if (/^HKEY_/.test(line)) { key = line.trim(); continue; }
    const value = line.match(/^ {4}(.+?) {4}REG_(?:EXPAND_)?SZ {4}(.*)$/);
    if (!value || !value[2].trim()) continue;
    if (/\\App Paths\\[^\\]+$/i.test(key)) {
      // The unnamed value, whose name `reg` writes in the system's language.
      if (value[1] !== "Path") for (const reading of readings(value[2])) programs.add(programOf(reading.trim()));
    } else if (value[1] === "DisplayIcon") {
      for (const reading of readings(value[2])) programs.add(programOf(reading.trim()));
    } else if (value[1] === "InstallLocation") {
      for (const reading of readings(value[2])) folders.add(reading.trim().replace(/^"|"$/g, ""));
    }
  }
  return { programs: [...programs], folders: [...folders] };
}

async function readWindowsRegistry({ env, execFileImpl, path }) {
  const reg = path.join(env.SystemRoot || env.SYSTEMROOT || "C:\\Windows", "System32", "reg.exe");
  const outputs = await Promise.all(WINDOWS_KEYS.map((key) => run(execFileImpl, reg, ["query", key, "/s"])));
  return parseRegistry(Buffer.concat(outputs.flatMap((output) => [output, Buffer.from("\r\n")])));
}

/** The programs of one editor among what the registry holds, by the name of its executable. */
function registeredPrograms(editor, { programs, folders }, path) {
  if (!editor.exe) return [];
  const name = editor.exe.toLowerCase();
  return [
    ...programs.filter((program) => path.isAbsolute(program) && path.basename(program).toLowerCase() === name),
    ...folders.filter((folder) => path.isAbsolute(folder))
      .flatMap((folder) => [path.join(folder, editor.exe), path.join(folder, "bin", editor.exe)]),
  ];
}

/** The App bundles on this Mac with one of the identifiers: `[{ bundle, id }]`. */
async function findBundles(ids, { execFileImpl, fs, path }) {
  if (!ids.length) return [];
  const query = ids.map((id) => `kMDItemCFBundleIdentifier == "${id}"c`).join(" || ");
  const output = await run(execFileImpl, "/usr/bin/mdfind", [query]);
  const known = ids.map((id) => ({ id, needle: id.toLowerCase() })).sort((a, b) => b.needle.length - a.needle.length);
  const found = [];
  for (const bundle of output.toString("utf8").split("\n").map((line) => line.trim())) {
    if (!bundle.startsWith("/") || !bundle.endsWith(".app")) continue;
    let about;
    // The identifier is ASCII text in the XML and in the binary form of the file.
    try { about = (await fs.promises.readFile(path.join(bundle, "Contents", "Info.plist"))).toString("latin1").toLowerCase(); }
    catch { continue; }
    const match = known.find(({ needle }) => about.includes(needle));
    if (match) found.push({ bundle, id: match.id });
  }
  return found;
}

module.exports = { findBundles, parseRegistry, readWindowsRegistry, registeredPrograms, WINDOWS_KEYS };
