"use strict";
// "Open in <editor>": a file, at a line where one is known, or a folder in a
// code editor installed on this computer. The page names an editor by its id;
// the program and its arguments come only from the table below, and the
// program starts without a shell. An editor shows a script as text, so a file
// the system would run (main/files/open-default.js) still opens here.

const PREFS_FILE = "editor-prefs.json";
/** How long a search for the installed editors is reused. */
const DETECT_KEEP_MS = 30_000;
/** What is read of a file to tell text from other bytes. */
const SNIFF_BYTES = 8192;

// How each family of editors takes a position in a file.
const ARGS = {
  // `file:line:column`, read as a position only after --goto.
  vscode: (target, line, column) => (line ? ["--goto", `${target}:${line}:${column || 1}`] : [target]),
  // `file:line:column` without a flag.
  suffix: (target, line, column) => [line ? `${target}:${line}:${column || 1}` : target],
  // The column counts from 0.
  jetbrains: (target, line, column) =>
    (line ? ["--line", String(line), "--column", String(Math.max(0, (column || 1) - 1)), target] : [target]),
  notepadpp: (target, line, column, folder) => (folder
    ? ["-openFoldersAsWorkspace", target]
    : [...(line ? [`-n${line}`, `-c${column || 1}`] : []), target]),
  visualstudio: (target, line, _column, folder) => (folder
    ? [target]
    : ["/Edit", target, ...(line ? ["/Command", `Edit.GoTo ${line}`] : [])]),
  kate: (target, line) => [...(line ? ["--line", String(line)] : []), target],
  gedit: (target, line) => [...(line ? [`+${line}`] : []), target],
  plain: (target) => [target],
  textedit: (target) => ["-a", "TextEdit", target],
};

/** An editor built on VS Code: a Windows folder and program name, the bundle
 * on macOS, and the command its installer adds on every system. */
const vscodeFamily = (id, name, { win, exe, mac, command }) => ({
  id, name, args: "vscode", folders: true, commands: [command], exe,
  win: [`%LOCALAPPDATA%\\Programs\\${win}\\${exe}`, `%ProgramFiles%\\${win}\\${exe}`],
  mac: [`${mac}.app/Contents/Resources/app/bin/${command}`],
});

/** A JetBrains IDE. `installFolders` is how the folders it installs to can begin
 * ("PyCharm Community Edition 2026.1", "pycharm-2026.1"); `command` names its launcher. */
const jetbrains = (id, name, command, { mac = [name] } = {}) => ({
  id, name, args: "jetbrains", folders: true, commands: [command], exe: `${command}64.exe`,
  installFolders: [name, `JetBrains ${name}`, command].map((prefix) => prefix.toLowerCase()),
  win: [],
  mac: mac.map((bundle) => `${bundle}.app/Contents/MacOS/${command}`),
});

// In the order an editor is taken when none has been chosen.
const EDITORS = [
  vscodeFamily("vscode", "VS Code", { win: "Microsoft VS Code", exe: "Code.exe", mac: "Visual Studio Code", command: "code" }),
  vscodeFamily("cursor", "Cursor", { win: "cursor", exe: "Cursor.exe", mac: "Cursor", command: "cursor" }),
  vscodeFamily("windsurf", "Windsurf", { win: "Windsurf", exe: "Windsurf.exe", mac: "Windsurf", command: "windsurf" }),
  vscodeFamily("antigravity", "Antigravity", { win: "Antigravity", exe: "Antigravity.exe", mac: "Antigravity", command: "antigravity" }),
  vscodeFamily("kiro", "Kiro", { win: "Kiro", exe: "Kiro.exe", mac: "Kiro", command: "kiro" }),
  vscodeFamily("trae", "Trae", { win: "Trae", exe: "Trae.exe", mac: "Trae", command: "trae" }),
  vscodeFamily("vscode-insiders", "VS Code Insiders", {
    win: "Microsoft VS Code Insiders", exe: "Code - Insiders.exe", mac: "Visual Studio Code - Insiders", command: "code-insiders",
  }),
  vscodeFamily("vscodium", "VSCodium", { win: "VSCodium", exe: "VSCodium.exe", mac: "VSCodium", command: "codium" }),
  {
    id: "zed", name: "Zed", args: "suffix", folders: true, commands: ["zed", "zeditor"], exe: "zed.exe",
    win: ["%LOCALAPPDATA%\\Programs\\Zed\\bin\\zed.exe", "%ProgramFiles%\\Zed\\bin\\zed.exe"],
    mac: ["Zed.app/Contents/MacOS/cli"],
  },
  jetbrains("intellij", "IntelliJ IDEA", "idea", { mac: ["IntelliJ IDEA", "IntelliJ IDEA Ultimate", "IntelliJ IDEA CE"] }),
  jetbrains("pycharm", "PyCharm", "pycharm", { mac: ["PyCharm", "PyCharm Professional Edition", "PyCharm CE"] }),
  jetbrains("webstorm", "WebStorm", "webstorm"),
  jetbrains("goland", "GoLand", "goland"),
  jetbrains("clion", "CLion", "clion"),
  jetbrains("rider", "Rider", "rider"),
  jetbrains("rustrover", "RustRover", "rustrover"),
  jetbrains("phpstorm", "PhpStorm", "phpstorm"),
  jetbrains("rubymine", "RubyMine", "rubymine"),
  {
    id: "android-studio", name: "Android Studio", args: "jetbrains", folders: true, commands: ["studio"], exe: "studio64.exe",
    win: ["%ProgramFiles%\\Android\\Android Studio\\bin\\studio64.exe", "%LOCALAPPDATA%\\Programs\\Android Studio\\bin\\studio64.exe"],
    mac: ["Android Studio.app/Contents/MacOS/studio"],
  },
  {
    id: "visual-studio", name: "Visual Studio", args: "visualstudio", folders: true, commands: [], exe: "devenv.exe",
    win: ["2026", "18", "2022", "2019"].flatMap((year) => ["Enterprise", "Professional", "Community"].map((edition) =>
      `${year === "2019" ? "%ProgramFiles(x86)%" : "%ProgramFiles%"}\\Microsoft Visual Studio\\${year}\\${edition}\\Common7\\IDE\\devenv.exe`)),
    mac: [],
  },
  {
    id: "sublime", name: "Sublime Text", args: "suffix", folders: true, commands: ["subl"], exe: "subl.exe",
    win: ["%ProgramFiles%\\Sublime Text\\subl.exe", "%ProgramFiles%\\Sublime Text 3\\subl.exe"],
    mac: ["Sublime Text.app/Contents/SharedSupport/bin/subl"],
  },
  {
    id: "notepadpp", name: "Notepad++", args: "notepadpp", folders: true, commands: [], exe: "notepad++.exe",
    win: ["%ProgramFiles%\\Notepad++\\notepad++.exe", "%ProgramFiles(x86)%\\Notepad++\\notepad++.exe", "%LOCALAPPDATA%\\Programs\\Notepad++\\notepad++.exe"],
    mac: [],
  },
  { id: "kate", name: "Kate", args: "kate", folders: true, commands: ["kate"], exe: "kate.exe", win: ["%ProgramFiles%\\Kate\\bin\\kate.exe"], mac: ["Kate.app/Contents/MacOS/kate"] },
  { id: "gedit", name: "gedit", args: "gedit", folders: false, commands: ["gedit"], win: [], mac: [] },
  { id: "gnome-text-editor", name: "GNOME Text Editor", args: "plain", folders: false, commands: ["gnome-text-editor"], win: [], mac: [] },
  // The system's own editors, so a script can be read where nothing else is installed.
  { id: "notepad", name: "Notepad", args: "plain", folders: false, commands: [], win: ["%SystemRoot%\\System32\\notepad.exe"], mac: [] },
  { id: "textedit", name: "TextEdit", args: "textedit", folders: false, commands: [], win: [], mac: [], macOnly: "/usr/bin/open" },
];

/** A path with its %NAME% replaced, or null where the variable is not set. */
function expand(template, env) {
  let known = true;
  const wanted = (name) => Object.keys(env).find((key) => key.toLowerCase() === name.toLowerCase());
  const expanded = template.replace(/%([^%]+)%/g, (_, name) => {
    const value = env[wanted(name)];
    if (!value) known = false;
    return value || "";
  });
  return known ? expanded : null;
}

/** The programs an editor could be, the likeliest first. `jetbrainsFolders`
 * are the folders found in the places JetBrains IDEs install to. */
function candidates(editor, { platform, env, home, path, jetbrainsFolders = [] }) {
  const pathFolders = (env[Object.keys(env).find((key) => key.toLowerCase() === "path") || "PATH"] || "")
    .split(platform === "win32" ? ";" : ":").map((folder) => folder.replace(/^"|"$/g, ""))
    .filter((folder) => folder && path.isAbsolute(folder));
  const ides = jetbrainsFolders.filter((folder) =>
    editor.installFolders?.some((prefix) => path.basename(folder).toLowerCase().startsWith(prefix)));
  if (platform === "win32") {
    return [
      ...editor.win.map((template) => expand(template, env)),
      ...ides.map((folder) => path.join(folder, "bin", editor.exe)),
      // An editor installed to another folder: its installer puts that folder,
      // or `bin` below it, on PATH. Only a program is taken: the `code.cmd`
      // beside it needs a shell.
      ...(editor.exe ? pathFolders.flatMap((folder) => [
        path.join(folder, editor.exe),
        ...(path.basename(folder).toLowerCase() === "bin" ? [path.join(path.dirname(folder), editor.exe)] : []),
      ]) : []),
    ].filter(Boolean);
  }
  if (platform === "darwin") {
    if (editor.macOnly) return [editor.macOnly];
    return [
      ...["/Applications", path.join(home, "Applications")].flatMap((root) => editor.mac.map((bundle) => path.join(root, bundle))),
      ...["/usr/local/bin", "/opt/homebrew/bin", ...pathFolders].flatMap((root) => editor.commands.map((command) => path.join(root, command))),
    ];
  }
  const commandFolders = [...pathFolders, "/usr/local/bin", "/usr/bin", "/snap/bin", path.join(home, ".local", "bin"),
    path.join(home, ".local", "share", "JetBrains", "Toolbox", "scripts")];
  return [
    ...commandFolders.flatMap((root) => editor.commands.map((command) => path.join(root, command))),
    ...ides.flatMap((folder) => [editor.commands[0], `${editor.commands[0]}.sh`].map((name) => path.join(folder, "bin", name))),
  ];
}

/** Where JetBrains IDEs, each in a folder of its own, are installed. */
function jetbrainsRoots({ platform, env, home, path }) {
  if (platform === "win32") {
    return ["%ProgramFiles%\\JetBrains", "%LOCALAPPDATA%\\Programs"].map((root) => expand(root, env)).filter(Boolean);
  }
  return platform === "darwin" ? [] : ["/opt", path.join(home, ".local", "share", "JetBrains", "Toolbox", "apps")];
}

/** The environment an editor starts with: this app's own variables stay out,
 * since the terminals of the editor would inherit them. */
function editorEnvironment(env) {
  return Object.fromEntries(Object.entries(env).filter(([name]) => !/^(ELECTRON_|OPENPROGRAM_|VSCODE_|NODE_OPTIONS$)/i.test(name)));
}

const positive = (value) => (Number.isSafeInteger(value) && value > 0 ? value : 0);

function createEditorService({ fs, path, platform, env, home, prefsPath, spawn, now = Date.now }) {
  const place = { platform, env, home, path };
  let found = null;
  let foundAt = 0;

  const isFile = async (target) => {
    try { return (await fs.promises.stat(target)).isFile(); } catch { return false; }
  };

  async function detect() {
    const roots = await Promise.all(jetbrainsRoots(place).map(async (root) => {
      try {
        // Newest version first: "PyCharm 2026.1" before "PyCharm 2025.3".
        return (await fs.promises.readdir(root)).sort((a, b) => b.localeCompare(a, "en", { numeric: true }))
          .map((name) => path.join(root, name));
      } catch { return []; }
    }));
    const jetbrainsFolders = roots.flat();
    const editors = await Promise.all(EDITORS.map(async (editor) => {
      for (const program of new Set(candidates(editor, { ...place, jetbrainsFolders }))) {
        if (await isFile(program)) return { ...editor, program };
      }
      return null;
    }));
    return editors.filter(Boolean);
  }

  /** The installed editors; a search in progress is shared. */
  function installed() {
    if (!found || now() - foundAt > DETECT_KEEP_MS) {
      foundAt = now();
      found = detect();
    }
    return found;
  }

  function chosenId() {
    try {
      const { editor } = JSON.parse(fs.readFileSync(prefsPath, "utf8"));
      return typeof editor === "string" ? editor : null;
    } catch { return null; }
  }

  function remember(id) {
    if (chosenId() === id) return;
    try { fs.writeFileSync(prefsPath, JSON.stringify({ editor: id })); } catch { /* the choice lasts until the next one */ }
  }

  /** The editor asked for, else the remembered one, else the first installed
   * one; for a folder, the first of these that opens folders. */
  async function editorFor(id, folder) {
    const editors = (await installed()).filter((editor) => !folder || editor.folders);
    if (id) return editors.find((editor) => editor.id === id) || null;
    const chosen = chosenId();
    return editors.find((editor) => editor.id === chosen) || editors[0] || null;
  }

  async function list() {
    const editors = await installed();
    const current = await editorFor(null, false);
    return {
      editors: editors.map(({ id, name, folders }) => ({ id, name, folders })),
      current: current ? current.id : null,
    };
  }

  async function choose(id) {
    if ((await installed()).some((editor) => editor.id === id)) remember(id);
    return list();
  }

  function start(program, args) {
    return new Promise((resolve) => {
      let child;
      try {
        child = spawn(program, args, { cwd: home, detached: true, env: editorEnvironment(env), shell: false, stdio: "ignore" });
      } catch { resolve(false); return; }
      child.once("error", () => resolve(false));
      child.once("spawn", () => { child.unref(); resolve(true); });
    });
  }

  /** Open an absolute path. An editor named by `editor` becomes the remembered one. */
  async function open(target, { editor: id, line, column } = {}) {
    if (typeof target !== "string" || !target || target.includes("\0") || !path.isAbsolute(target)) return false;
    let stat;
    try { stat = await fs.promises.stat(target); } catch { return false; }
    const folder = stat.isDirectory();
    if (!folder && !stat.isFile()) return false;
    const editor = await editorFor(typeof id === "string" ? id : null, folder);
    if (!editor) return false;
    const args = ARGS[editor.args](path.normalize(target), folder ? 0 : positive(line), positive(column), folder);
    const started = await start(editor.program, args);
    if (started && id) remember(editor.id);
    return started;
  }

  /** Open a file the system would run, when it is text. */
  async function openText(target) {
    if (typeof target !== "string" || !target || target.includes("\0") || !path.isAbsolute(target)) return false;
    let handle;
    try {
      if (!(await fs.promises.stat(target)).isFile()) return false;
      handle = await fs.promises.open(target, "r");
      const { buffer, bytesRead } = await handle.read(Buffer.alloc(SNIFF_BYTES), 0, SNIFF_BYTES, 0);
      const head = buffer.subarray(0, bytesRead);
      // UTF-16 text (a .reg export) begins with its byte order mark.
      const utf16 = head.length > 1 && ((head[0] === 0xff && head[1] === 0xfe) || (head[0] === 0xfe && head[1] === 0xff));
      if (!utf16 && head.includes(0)) return false;
    } catch { return false; }
    finally { await handle?.close().catch(() => {}); }
    return open(target);
  }

  return { list, choose, open, openText };
}

function registerEditorIpc({ ipcMain, contextForSender, service }) {
  // Only a window's own page, never a website shown in a tab.
  const fromPage = (refused, answer) => async (event, ...args) => {
    const ctx = contextForSender(event);
    return ctx && event.sender === ctx.win.webContents ? answer(...args) : refused;
  };
  const none = { editors: [], current: null };
  ipcMain.handle("editors:list", fromPage(none, () => service.list()));
  ipcMain.handle("editors:choose", fromPage(none, (id) => service.choose(id)));
  ipcMain.handle("editors:open", fromPage(false, (target, options) => service.open(target, options && typeof options === "object" ? options : {})));
}

module.exports = { ARGS, EDITORS, PREFS_FILE, candidates, createEditorService, editorEnvironment, expand, registerEditorIpc };
