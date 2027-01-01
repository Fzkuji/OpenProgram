"use strict";

// Replacing the App itself on "Restart to update".
//
// NOTE: The shell swap scripts below are intentionally self-contained from
// `apps/desktop/shell/full-update.js` because downloaded code versions live
// under `<runtime>/versions/<key>/desktop/main/` and cannot import modules
// packaged inside the thin shell's `app.asar`.
//
// The updater (openprogram upgrade --prepare) assembled a newer App from its
// shell layer in a hidden folder beside the App, on the App's own drive
// (<App>/../.<App name>.update/staged/), checked it and recorded it in
// <runtime>/shell/staged.json. On restart a detached script waits for the App
// to exit, swaps the new App in with renames (undone if one fails), and opens
// it. Only after a swap does it leave <runtime>/shell/activate, and the new App
// switches to the prepared version as it starts (update-service.js).
//
//   macOS    the .app bundle, by /bin/sh
//   Windows  the install folder, by PowerShell, which also sets the uninstall
//            entry's DisplayVersion to the new App's version
//   Linux    the AppImage file, by /bin/sh; one rename over the running file
//
// A deb under /opt replaces nothing itself, since only root writes there, and
// keeps the download that opens the installer.

const { spawn } = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

/** The .app bundle of an executable at <bundle>/Contents/MacOS/<name>. */
function macAppBundle(execPath) {
  const bundle = path.resolve(execPath, "..", "..", "..");
  return bundle.endsWith(".app") ? bundle : null;
}

function writable(target) {
  let probe = "";
  let fd;
  try {
    probe = path.join(target, `.openprogram-write-probe-${process.pid}-${crypto.randomBytes(6).toString("hex")}`);
    fd = fs.openSync(probe, "wx", 0o600);
    return true;
  } catch {
    return false;
  } finally {
    if (fd !== undefined) {
      try { fs.closeSync(fd); } catch {}
    }
    if (probe) {
      try { fs.unlinkSync(probe); } catch {}
    }
  }
}

// $1 pid, $2 running App, $3 staged App, $4 opener ("" runs the App itself),
// $5 marker file, $6 its text. The staged App is beside the running one, so
// each mv is a rename on one drive.
const POSIX_SWAP_SCRIPT = `
pid="$1"; app="$2"; new="$3"; opener="$4"; marker="$5"; key="$6"; old="$app.replaced-$$"
lsreg="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
i=0
while kill -0 "$pid" 2>/dev/null; do
  sleep 0.2; i=$((i+1))
  if [ "$i" -gt 600 ]; then exit 1; fi
done
# On macOS RENAME_SWAP exchanges the two Apps in one step, so a swap cut off
# part way (a logout, a power loss) still leaves one whole App in place.
if [ -e "$new" ]; then
  # Use only the installed helper. Old bundles and unsupported volumes use the rollback path.
  swap="$app/Contents/Resources/seed/swap-app"
  if [ -d "$app" ] && [ -d "$new" ] && [ -x "$swap" ] && "$swap" "$new" "$app"; then
    [ -x "$lsreg" ] && "$lsreg" -u "$new" >/dev/null 2>&1 || true
    rm -rf "$new"
    rmdir "$(dirname "$new")" "$(dirname "$(dirname "$new")")" 2>/dev/null
    if [ -n "$marker" ]; then
      mkdir -p "$(dirname "$marker")" && printf '%s' "$key" > "$marker.tmp-$$" && mv -f "$marker.tmp-$$" "$marker"
    fi
  elif mv "$app" "$old"; then
    [ -d "$new" ] && [ -x "$lsreg" ] && "$lsreg" -u "$new" >/dev/null 2>&1 || true
    if mv "$new" "$app"; then
      [ -d "$old" ] && [ -x "$lsreg" ] && "$lsreg" -u "$old" >/dev/null 2>&1 || true
      rm -rf "$old"
      rmdir "$(dirname "$new")" "$(dirname "$(dirname "$new")")" 2>/dev/null
      if [ -n "$marker" ]; then
        mkdir -p "$(dirname "$marker")" && printf '%s' "$key" > "$marker.tmp-$$" && mv -f "$marker.tmp-$$" "$marker"
      fi
    else
      mv "$old" "$app"
    fi
  fi
fi
if [ -n "$opener" ]; then "$opener" "$app"; else "$app" >/dev/null 2>&1 & fi
`;

// The same on Windows, where a folder can be renamed only once nothing runs
// from it: the renames are tried for a while after the App exits. The
// uninstall entry NSIS wrote (HKCU, found by its InstallLocation) then names
// the new version.
const WINDOWS_SWAP_SCRIPT = `
param(
  [int]$AppPid = $(if ($env:OPENPROGRAM_SWAP_PID) { [int]$env:OPENPROGRAM_SWAP_PID } else { 0 }),
  [string]$App = $env:OPENPROGRAM_SWAP_APP,
  [string]$New = $env:OPENPROGRAM_SWAP_NEW,
  [string]$Executable = $env:OPENPROGRAM_SWAP_EXECUTABLE,
  [string]$Marker = $env:OPENPROGRAM_SWAP_MARKER,
  [string]$Key = $env:OPENPROGRAM_SWAP_KEY,
  [string]$Version = $env:OPENPROGRAM_SWAP_VERSION
)
$ErrorActionPreference = "Stop"
if ($AppPid -le 0 -or -not $App -or -not $New) { exit 1 }
for ($i = 0; $i -lt 600 -and (Get-Process -Id $AppPid -ErrorAction SilentlyContinue); $i++) {
  Start-Sleep -Milliseconds 200
}
if (Get-Process -Id $AppPid -ErrorAction SilentlyContinue) { exit 1 }
$Old = "$App.replaced-$PID"
$Moved = $false
if (Test-Path -LiteralPath $New) {
  for ($i = 0; $i -lt 150 -and -not $Moved; $i++) {
    try { Move-Item -LiteralPath $App -Destination $Old; $Moved = $true } catch { Start-Sleep -Milliseconds 200 }
  }
}
$Swapped = $false
if ($Moved) {
  # Only the two renames are undone together; nothing after them can undo the swap.
  try {
    for ($i = 0; $i -lt 25 -and -not $Swapped; $i++) {
      try {
        Move-Item -LiteralPath $New -Destination $App
        $Swapped = $true
      } catch {
        if ($i -eq 24) { throw }
        Start-Sleep -Milliseconds 200
      }
    }
  } catch {
    for ($i = 0; $i -lt 25; $i++) {
      try {
        Move-Item -LiteralPath $Old -Destination $App
        break
      } catch {
        Start-Sleep -Milliseconds 200
      }
    }
  }
}
if ($Swapped) {
  if ($Version) {
    try {
      $Folder = $App.TrimEnd("\\", "/")
      Get-ChildItem -Path "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall" -ErrorAction SilentlyContinue |
        Where-Object { ([string]$_.GetValue("InstallLocation")).Trim().TrimEnd("\\", "/") -ieq $Folder } |
        ForEach-Object { Set-ItemProperty -LiteralPath $_.PSPath -Name DisplayVersion -Value $Version }
    } catch { }
  }
  try {
    if ($Marker) {
      $MarkerDir = Split-Path -Parent $Marker
      if ($MarkerDir -and -not (Test-Path -LiteralPath $MarkerDir)) { New-Item -ItemType Directory -Path $MarkerDir -Force | Out-Null }
      $MarkerTmp = "$Marker.tmp-$PID"
      [System.IO.File]::WriteAllText($MarkerTmp, $Key)
      Move-Item -LiteralPath $MarkerTmp -Destination $Marker -Force
    }
  } catch { }
  Remove-Item -LiteralPath (Split-Path -Parent (Split-Path -Parent $New)) -Recurse -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath $Old -Recurse -Force -ErrorAction SilentlyContinue
}
if ($Executable) {
  $Launch = Join-Path $App $Executable
  if (Test-Path -LiteralPath $Launch) { Start-Process -FilePath $Launch }
}
`;

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

function resolveAppImage(appImage) {
  if (typeof appImage !== "string" || !appImage || !path.isAbsolute(appImage)) return null;
  try {
    const resolved = fs.lstatSync(appImage).isSymbolicLink() ? fs.realpathSync(appImage) : appImage;
    return fs.statSync(resolved).isFile() ? resolved : null;
  } catch {
    return null;
  }
}

function validMacBundle(bundle) {
  if (!bundle || !bundle.endsWith(".app") || bundle === path.dirname(bundle)) return false;
  if (bundle.includes("/AppTranslocation/") || bundle.startsWith("/Volumes/")) return false;
  try {
    if (fs.lstatSync(bundle).isSymbolicLink()) return false;
    const resolved = fs.realpathSync(bundle);
    if (resolved.includes("/AppTranslocation/") || resolved.startsWith("/Volumes/")) return false;
    return true;
  } catch {
    return false;
  }
}

/** The running App's root: the .app bundle, the Windows install folder, or the AppImage file. */
function appRoot(execPath, platform, appImage) {
  if (platform === "darwin") {
    const bundle = macAppBundle(execPath);
    return validMacBundle(bundle) ? bundle : null;
  }
  if (platform === "win32") return path.dirname(execPath);
  if (platform === "linux") return resolveAppImage(appImage);
  return null;
}

/** Where the updater stages a new App: a hidden folder beside the App (official/shell.py's staging_root). */
function stagingRoot(root) {
  return path.join(path.dirname(root), `.${path.basename(root)}.update`);
}

/**
 * Swapping in an App shell the updater staged. `isNewer(version)` says whether
 * a version is newer than the running App's; `shellSwap` returns null where
 * the App cannot replace itself (a deb, a translocated or read-only App).
 */
function shellSwap({
  runtimeRoot, execPath, platform = process.platform, appImage = "", appVersion = "", isNewer, quit,
  start = spawn, pid = process.pid, scriptDirectory,
}) {
  const root = appRoot(execPath, platform, appImage);
  if (!runtimeRoot || !root || root === path.dirname(root)) return null;
  if (!writable(path.dirname(root))) return null;
  if (platform !== "linux" && !writable(root)) return null;
  const shellDirectory = path.join(runtimeRoot, "shell");
  const stagedDirectory = path.join(stagingRoot(root), "staged");
  const marker = path.join(shellDirectory, "activate");
  return {
    /** This App, as the updater's answer about swapping is kept for it. */
    id: `${root}@${appVersion}`,
    /** Whether a shell of `version` would replace this App. */
    isNewer(version) {
      try {
        return Boolean(version) && isNewer(version);
      } catch {
        return false;
      }
    },
    /** The staged App newer than this one, or null: { path, version, executable }. */
    staged() {
      const record = readJson(path.join(shellDirectory, "staged.json"));
      if (!record || typeof record.path !== "string" || typeof record.version !== "string") return null;
      if (record.app !== root || !fs.existsSync(record.path)) return null;
      if (path.basename(record.path) !== path.basename(root)) return null;
      try {
        if (path.dirname(fs.realpathSync(record.path)) !== fs.realpathSync(stagedDirectory)) return null;
      } catch {
        return null;
      }
      if (typeof record.executable !== "string" || !fs.existsSync(path.join(record.path, record.executable))) return null;
      if (!this.isNewer(record.version)) return null;
      return { path: record.path, version: record.version, executable: record.executable };
    },
    /** Quit and swap; the new App switches to the prepared version named by `key` as it starts. */
    install(staged, key = "") {
      fs.rmSync(marker, { force: true });
      let child;
      if (platform === "win32") {
        const script = path.join(scriptDirectory || shellDirectory, "swap-app.ps1");
        fs.mkdirSync(path.dirname(script), { recursive: true });
        fs.writeFileSync(script, `\uFEFF${WINDOWS_SWAP_SCRIPT}`, "utf8");
        const system = process.env.SystemRoot || "C:\\Windows";
        child = start(path.join(system, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"), [
          "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
          "& ([scriptblock]::Create([IO.File]::ReadAllText($env:OPENPROGRAM_SWAP_SCRIPT)))",
        ], {
          detached: true,
          stdio: "ignore",
          windowsHide: true,
          env: {
            ...process.env,
            OPENPROGRAM_SWAP_SCRIPT: script,
            OPENPROGRAM_SWAP_PID: String(pid),
            OPENPROGRAM_SWAP_APP: root,
            OPENPROGRAM_SWAP_NEW: staged.path,
            OPENPROGRAM_SWAP_EXECUTABLE: staged.executable || path.basename(execPath),
            OPENPROGRAM_SWAP_MARKER: key ? marker : "",
            OPENPROGRAM_SWAP_KEY: key,
            OPENPROGRAM_SWAP_VERSION: staged.version,
          },
        });
      } else {
        child = start("/bin/sh", ["-c", POSIX_SWAP_SCRIPT, "swap", String(pid), root, staged.path,
          platform === "darwin" ? "open" : "", key ? marker : "", key], { detached: true, stdio: "ignore" });
      }
      child.unref();
      quit();
      return "";
    },
    /** What the swap left for this start: the prepared version's key, once. */
    takeActivation() {
      try {
        const key = fs.readFileSync(marker, "utf8").trim();
        fs.rmSync(marker, { force: true });
        return key || null;
      } catch {
        return null;
      }
    },
  };
}

module.exports = {
  POSIX_SWAP_SCRIPT,
  WINDOWS_SWAP_SCRIPT,
  macAppBundle,
  shellSwap,
  stagingRoot,
};
