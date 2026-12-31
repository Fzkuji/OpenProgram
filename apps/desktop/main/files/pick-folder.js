"use strict";
// Native folder chooser for the desktop shell (`files:pick-folder`).
//
// Calling Electron's in-process `dialog.showOpenDialog(win, ...)` presents a
// native sheet/dialog directly from the running App instead of round-tripping
// through `/api/pick-folder` (which spawns `osascript` + `System Events` on
// macOS or `powershell.exe` + C# compilation on Windows).

/** Resolve an optional starting directory. Leaving `start` blank omits
 *  `defaultPath` so the OS remembers the user's last browsed folder. */
function resolveStartFolder(start, { fs, path, home }) {
  if (typeof start !== "string") return undefined;
  const raw = start.trim();
  if (!raw || raw.includes("\0")) return undefined;
  let candidate = raw;
  if (candidate === "~") {
    candidate = home;
  } else if (candidate.startsWith("~/") || candidate.startsWith("~\\")) {
    candidate = path.join(home, candidate.slice(2));
  }
  if (!path.isAbsolute(candidate)) return undefined;
  try {
    if (fs.statSync(candidate).isDirectory()) return candidate;
  } catch {
    // Missing folder (e.g. locating a moved project): try its parent next.
  }
  const parent = path.dirname(candidate);
  if (parent && parent !== candidate) {
    try {
      if (fs.statSync(parent).isDirectory()) return parent;
    } catch {
      // Fall back to home below.
    }
  }
  return home || undefined;
}

function registerPickFolderIpc({
  ipcMain,
  dialog,
  fs,
  path,
  home,
  contextForSender,
  title = () => "",
}) {
  const inflight = new WeakMap();
  ipcMain.handle("files:pick-folder", async (event, start) => {
    const ctx = contextForSender(event);
    // Only a window's own page, never an embedded website shown in a tab.
    if (!ctx || !ctx.win || ctx.win.isDestroyed?.() || event.sender !== ctx.win.webContents) {
      return { path: null, unsupported: true };
    }
    const existing = inflight.get(ctx.win);
    if (existing) return existing;
    const run = (async () => {
      const prompt = typeof title === "function" ? title() : String(title || "");
      const defaultPath = resolveStartFolder(start, { fs, path, home });
      const options = {
        properties: ["openDirectory", "createDirectory"],
        ...(prompt ? { title: prompt, message: prompt } : {}),
        ...(defaultPath ? { defaultPath } : {}),
      };
      const result = await dialog.showOpenDialog(ctx.win, options);
      const chosen = !result?.canceled && Array.isArray(result?.filePaths)
        ? (result.filePaths[0] || null)
        : null;
      return { path: chosen, unsupported: false };
    })();
    inflight.set(ctx.win, run);
    try {
      return await run;
    } finally {
      if (inflight.get(ctx.win) === run) inflight.delete(ctx.win);
    }
  });
}

module.exports = { resolveStartFolder, registerPickFolderIpc };
