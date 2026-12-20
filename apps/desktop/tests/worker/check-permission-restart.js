const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const desktopRoot = path.resolve(__dirname, "../..");
const mainJs = fs.readFileSync(path.join(desktopRoot, "main.js"), "utf8");
const preloadJs = fs.readFileSync(path.join(desktopRoot, "main", "preload.js"), "utf8");

assert.match(mainJs, /\bsystemPreferences\b,\s*\n\s*nativeTheme\b/);
assert.match(
  mainJs,
  /\/api\/system\/access\/process-status/,
  "restartWorkerForPermission must query the authenticated /api/system/access/process-status route",
);
assert.match(
  mainJs,
  /const staleScreenCapture =\s*systemPreferences\?\.getMediaAccessStatus\?\.\("screen"\) === "granted"\s*&& status\.screen_recording_in_process === false;/,
  "restartWorkerForPermission must check both status.needs_permission_restart and staleScreenCapture",
);
assert.match(
  mainJs,
  /if \(status\.needs_permission_restart !== true && !staleScreenCapture\) return false;/,
);
assert.match(
  mainJs,
  /ipcMain\.handle\("system-access:relaunch", async \(event\) => \{\s*if \(!contextForSender\(event\)\) return false;[\s\S]{0,200}await embeddedWindows\?\.releaseAll\?\.\(\);/,
  "system-access:relaunch IPC must be gated by contextForSender(event) and release embedded windows before exit",
);
assert.match(
  mainJs,
  /ELECTRON_RUN_AS_NODE\s*=\s*"1"/,
  "spawnManagedWorker must launch through Electron desktop binary with ELECTRON_RUN_AS_NODE=1",
);
assert.match(
  mainJs,
  /OPENPROGRAM_RESPONSIBLE_APP/,
  "desktop worker spawns must propagate OPENPROGRAM_RESPONSIBLE_APP",
);
assert.match(
  preloadJs,
  /relaunchForPermissions:\s*\(\)\s*=>\s*ipcRenderer\.invoke\("system-access:relaunch"\)/,
  "preload.js must expose relaunchForPermissions",
);

console.log("permission restart checks passed");
