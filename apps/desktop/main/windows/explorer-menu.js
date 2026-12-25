"use strict";
// "Open with OpenProgram" in the Explorer menu of the signed-in user. The
// installer writes the entries (build/installer.nsh); an App that updated
// itself did not run it, so the App also looks at every start, and writes them
// where they are missing, start another folder's App that is gone, or are not
// in the App's language. The uninstaller removes them. Settings → General
// switches them off.

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFile } = require("node:child_process");
const { OPEN_PATH_FLAG } = require("./open-path");

const FILE_NAME = "explorer-menu.json";
const CLASSES = "HKEY_CURRENT_USER\\Software\\Classes";
/** Each kind of item, and how Explorer names the item in the command. */
const ENTRIES = [
  [`${CLASSES}\\*\\shell\\OpenProgram`, "%1"],
  [`${CLASSES}\\Directory\\shell\\OpenProgram`, "%V"],
  [`${CLASSES}\\Directory\\Background\\shell\\OpenProgram`, "%V"],
  [`${CLASSES}\\Drive\\shell\\OpenProgram`, "%V"],
];
/** The entry read to know what is there; all four are written together. */
const [SAMPLE, SAMPLE_ITEM] = ENTRIES[1];

const label = (chinese) => (chinese ? "用 OpenProgram 打开" : "Open with OpenProgram");
const commandFor = (executable, item) => `"${executable}" "${OPEN_PATH_FLAG}${item}"`;
const quoted = (value) => `"${value.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`;

/** The entries as a registry file; `null` for the executable removes them. */
function registryFile(executable, chinese) {
  const lines = ["Windows Registry Editor Version 5.00", ""];
  for (const [key, item] of ENTRIES) {
    if (!executable) { lines.push(`[-${key}]`, ""); continue; }
    lines.push(`[${key}]`, `@=${quoted(label(chinese))}`, `"Icon"=${quoted(executable)}`, '"MultiSelectModel"="Single"', "",
      `[${key}\\command]`, `@=${quoted(commandFor(executable, item))}`, "");
  }
  return lines.join("\r\n");
}

/** The label and the command in an exported registry file. */
function readEntry(text) {
  const values = [...text.matchAll(/^@="((?:[^"\\]|\\.)*)"\r?$/gm)].map((match) => match[1].replace(/\\(.)/g, "$1"));
  return values.length === 2 ? { label: values[0], command: values[1] } : null;
}

/**
 * `offered`: whether this App has the entries at all (the installed App on
 * Windows). `chinese()` is the App's language.
 */
function createExplorerMenu({ offered, executable = process.execPath, settingPath, chinese = () => false,
  env = process.env, fileSystem = fs, execFileImpl = execFile, temporary = os.tmpdir }) {
  const reg = path.win32.join(env.SystemRoot || env.SYSTEMROOT || "C:\\Windows", "System32", "reg.exe");
  let enabled = true;
  try { enabled = JSON.parse(fileSystem.readFileSync(settingPath, "utf8")).enabled !== false; } catch { /* on until switched off */ }
  let last = Promise.resolve();

  const runReg = (args) => new Promise((resolve, reject) => {
    execFileImpl(reg, args, { windowsHide: true, timeout: 10_000 }, (error) => { if (error) reject(error); else resolve(); });
  });
  /** Give `work` the path of a file that is gone afterwards. */
  async function withFile(work) {
    const folder = await fileSystem.promises.mkdtemp(path.join(temporary(), "openprogram-menu-"));
    try { return await work(path.join(folder, "entries.reg")); }
    finally { await fileSystem.promises.rm(folder, { recursive: true, force: true }).catch(() => {}); }
  }
  /** What is registered: `{ label, command }`, or null. */
  const registered = () => withFile(async (file) => {
    // `reg query` writes in the console's code page; an exported file is UTF-16.
    try { await runReg(["export", SAMPLE, file, "/y"]); } catch { return null; }
    return readEntry(await fileSystem.promises.readFile(file, "utf16le"));
  });
  const write = (program) => withFile(async (file) => {
    await fileSystem.promises.writeFile(file, `\uFEFF${registryFile(program, chinese())}`, "utf16le");
    await runReg(["import", file]);
  });
  const programOf = (command) => /^"([^"]+)"/.exec(command)?.[1] || "";
  const same = (a, b) => a.toLowerCase() === b.toLowerCase();

  /** Bring the registry to the setting. `asked`: the user turned the switch
   * now, which takes the entries over from another installed App. */
  async function sync(asked) {
    const entry = await registered();
    const owner = entry ? programOf(entry.command) : "";
    const own = same(owner, executable);
    if (!enabled) {
      if (entry && own) await write(null);
      return;
    }
    if (entry && !own && !asked && fileSystem.existsSync(owner)) return;
    if (own && entry.label === label(chinese()) && same(entry.command, commandFor(executable, SAMPLE_ITEM))) return;
    await write(executable);
  }
  /** One at a time: a changed language can follow the start at once. */
  function schedule(asked = false) {
    if (!offered) return Promise.resolve();
    const run = last.catch(() => {}).then(() => sync(asked));
    last = run;
    return run;
  }

  return {
    /** Null where the App has no entries, else whether they are switched on. */
    state: () => (offered ? enabled : null),
    refresh: () => schedule().catch(() => { /* a policy can close the registry; the next start tries again */ }),
    async set(next) {
      if (!offered) return null;
      const before = enabled;
      enabled = Boolean(next);
      try {
        await schedule(true);
        fileSystem.mkdirSync(path.dirname(settingPath), { recursive: true });
        fileSystem.writeFileSync(settingPath, `${JSON.stringify({ enabled })}\n`, "utf8");
      } catch (error) {
        enabled = before;
        throw error;
      }
      return enabled;
    },
  };
}

module.exports = { ENTRIES, FILE_NAME, createExplorerMenu, label, readEntry, registryFile };
