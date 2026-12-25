"use strict";
// "Open in default app" for a file the chat names: the system opens it as
// a double-click in Finder or Explorer would. Only a regular file is
// opened, and never one the system would run instead of open (a program,
// a script, an app bundle, a shortcut), so the menu item cannot be used
// to start something the agent wrote. Such a file opens in the code editor
// when it is text (main/files/open-in-editor.js).

const RUNNABLE = new Set([
  ".app", ".appimage", ".bat", ".bash", ".cmd", ".com", ".command", ".cpl", ".csh", ".desktop",
  ".dmg", ".exe", ".fileloc", ".hta", ".inetloc", ".jar", ".js", ".jse", ".ksh", ".lnk", ".msc",
  ".msi", ".msp", ".pif", ".pkg", ".pl", ".ps1", ".py", ".pyw", ".rb", ".reg", ".scpt", ".scr",
  ".sh", ".terminal", ".tool", ".url", ".vb", ".vbe", ".vbs", ".webloc", ".workflow", ".ws",
  ".wsf", ".zsh",
]);

// More types Windows starts a program for: installers and app packages,
// bytecode and archives an installed Python or Java runs, script hosts, help
// and console files that carry scripts, files that run or link to a command,
// Office add-ins and compiled Access files, and disk images, which open as a
// drive holding programs. Windows has no executable bit to tell such a file by.
const WINDOWS_RUNNABLE = new Set([
  ".a3x", ".accda", ".accde", ".ade", ".adp", ".ahk", ".appinstaller", ".application", ".appref-ms",
  ".appx", ".appxbundle", ".au3", ".chm", ".deskthemepack", ".diagcab", ".diagcfg", ".diagpkg",
  ".gadget", ".hlp", ".img", ".inf", ".iqy", ".iso", ".jnlp", ".library-ms", ".mda", ".mde", ".msh",
  ".msix", ".msixbundle", ".mst", ".msu", ".oqy", ".osd", ".php", ".ppa", ".ppam", ".ps1xml",
  ".psc1", ".psd1", ".psm1", ".pyc", ".pyo", ".pyz", ".pyzw", ".rdp", ".rqy", ".scf", ".sct",
  ".search-ms", ".searchconnector-ms", ".settingcontent-ms", ".shb", ".shs", ".slk", ".theme",
  ".themepack", ".vhd", ".vhdx", ".vsix", ".website", ".wll", ".wsc", ".wsh", ".xbap", ".xla",
  ".xlam", ".xll",
]);

/** Whether Windows would run a path instead of opening it. */
function windowsRuns(filePath, path) {
  // A colon after the drive names an alternate data stream: `a.exe:$DATA`.
  if (filePath.slice(path.parse(filePath).root.length).includes(":")) return true;
  // Windows drops trailing dots and spaces from a name, so `a.exe.` is `a.exe`.
  const extension = path.extname(filePath.replace(/[. ]+$/, "")).toLowerCase();
  return RUNNABLE.has(extension) || WINDOWS_RUNNABLE.has(extension);
}

function openableFile(filePath, { fs, path, platform }) {
  if (typeof filePath !== "string" || !filePath || filePath.includes("\0")) return false;
  if (!path.isAbsolute(filePath)) return false;
  if (RUNNABLE.has(path.extname(filePath).toLowerCase())) return false;
  if (platform === "win32" && windowsRuns(filePath, path)) return false;
  let stat;
  try { stat = fs.statSync(filePath); } catch { return false; }
  if (!stat.isFile()) return false;
  return platform === "win32" || (stat.mode & 0o111) === 0;
}

function registerOpenFileIpc({ ipcMain, shell, fs, path, platform, contextForSender, openText = async () => false }) {
  ipcMain.handle("files:open-default", async (event, filePath) => {
    const ctx = contextForSender(event);
    // Only a window's own page, never a website shown in a tab.
    if (!ctx || event.sender !== ctx.win.webContents) return false;
    if (!openableFile(filePath, { fs, path, platform })) return openText(filePath);
    return (await shell.openPath(filePath)) === "";
  });
}

module.exports = { openableFile, registerOpenFileIpc, RUNNABLE };
