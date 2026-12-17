"use strict";
// The App's own way to the newest App, run by this shell.
//
// Everything else that updates OpenProgram runs inside the version being
// replaced (its main.js and its Python updater), so a version whose updater
// is broken could never be updated past, only reinstalled by hand. This file
// ships in the App, not in a version, and reads nothing a version writes.
// It downloads nothing by itself: only Download in Settings or on the
// recovery page starts it.
//
//   when   the person clicks Download and the version's own updater can't
//          bring the release (it failed, or the release needs a newer App),
//          or clicks Download on the recovery page
//   what   the signed pointer's App layer (shell-<platform>), read with the
//          shell's own copy of the update format (layer.js): files the
//          running App already has, whole or in 256 KiB pieces, and objects
//          already in <runtime>/objects are reused; only the rest is fetched
//   where  assembled beside the App, on its own disk, checked like the
//          versions' updater checks it (codesign and team on macOS,
//          Authenticode on Windows, an ELF file for an AppImage), then
//          swapped in on restart: macOS in one step (renamex_np RENAME_SWAP),
//          Windows and AppImage with renames, the first undone if the second
//          fails. A deb has no layer, since only root writes /opt.
//
// The new App then brings in the version it carries (seed.js adopt), so the
// person runs the new code without having reinstalled anything.
//
// A release without a newer App, and an App that can't replace itself (a deb,
// a read-only folder), take the release's code instead: the new version
// installs itself (code-update.js). Either way the same few functions answer,
// so whatever asks for the update need not know which route it takes.

const childProcess = require("node:child_process");
const crypto = require("node:crypto");
// Bypass Electron's ASAR fs patch so reading/staging app.asar operates on real files.
const fs = process.versions.electron ? require("original-fs") : require("node:fs");
const path = require("node:path");
const { Readable } = require("node:stream");
const { createCodeUpdate } = require("./code-update");
const layers = require("./layer");
const store = require("./store");

const VERSION_RE = /^(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$/;
// Starts that may try one staged App before it is given up.
const START_ATTEMPTS = 2;

function versionParts(value) {
  const match = VERSION_RE.exec(String(value || ""));
  return match ? match.slice(1).map((part) => Number(part || 0)) : null;
}

/** 1, 0 or -1; a value that is no version counts as older than any version. */
function compareVersions(left, right) {
  const a = versionParts(left);
  const b = versionParts(right);
  if (!a || !b) return a ? 1 : b ? -1 : 0;
  for (let index = 0; index < 4; index += 1) {
    if (a[index] !== b[index]) return a[index] > b[index] ? 1 : -1;
  }
  return 0;
}

function writable(directory) {
  return store.writableDirectory(directory, fs);
}

/**
 * What this App is on disk, when a new one can take its place:
 * { kind: "mac" | "windows" | "appimage", target }. Null for a deb (under
 * /opt, root's), an App run from its disk image or translocated, or one whose
 * folder can't be written.
 */
function appTarget({ platform, execPath, appImage }) {
  if (platform === "darwin") {
    const bundle = path.resolve(execPath, "..", "..", "..");
    if (!bundle.endsWith(".app") || bundle === path.dirname(bundle)) return null;
    if (bundle.includes("/AppTranslocation/") || bundle.startsWith("/Volumes/")) return null;
    try {
      if (fs.lstatSync(bundle).isSymbolicLink()) return null;
      const resolved = fs.realpathSync(bundle);
      if (resolved.includes("/AppTranslocation/") || resolved.startsWith("/Volumes/")) return null;
    } catch {
      return null;
    }
    return writable(path.dirname(bundle)) && writable(bundle) ? { kind: "mac", target: bundle } : null;
  }
  if (platform === "win32") {
    const folder = path.dirname(execPath);
    if (!folder || folder === path.dirname(folder)) return null;
    return writable(path.dirname(folder)) && writable(folder) ? { kind: "windows", target: folder } : null;
  }
  if (platform === "linux" && typeof appImage === "string" && appImage && path.isAbsolute(appImage)) {
    try {
      const resolved = fs.lstatSync(appImage).isSymbolicLink() ? fs.realpathSync(appImage) : appImage;
      if (!fs.statSync(resolved).isFile()) return null;
      return writable(path.dirname(resolved)) ? { kind: "appimage", target: resolved } : null;
    } catch {
      return null;
    }
  }
  return null;
}

/** Hidden folder beside the App, on its own disk, so the swap is a rename. */
function stagingRoot(target) {
  return path.join(path.dirname(target), `.${path.basename(target)}.update`, "full");
}

// $1 pid, $2 running App, $3 staged App, $4 "1" to open it afterwards.
// RENAME_SWAP exchanges the two in one step, so an interrupted swap leaves
// one whole App in place; disks that cannot swap take two renames.
const MAC_SWAP_SCRIPT = `
pid="$1"; app="$2"; new="$3"; reopen="$4"
i=0
while kill -0 "$pid" 2>/dev/null; do
  sleep 0.2; i=$((i+1))
  if [ "$i" -gt 600 ]; then exit 1; fi
done
if [ -e "$new" ]; then
  swapped=""
  if [ -d "$app" ] && [ -d "$new" ] && [ -x /usr/bin/osascript ]; then
    swapped=$(/usr/bin/osascript -l JavaScript -e 'function run(a){ObjC.bindFunction("renamex_np",["int",["char *","char *","unsigned int"]]);return $.renamex_np(a[0],a[1],2)}' "$new" "$app" 2>/dev/null)
  fi
  if [ "$swapped" = "0" ]; then
    rm -rf "$new"
    rmdir "$(dirname "$new")" "$(dirname "$(dirname "$new")")" 2>/dev/null
  else
    old="$app.replaced-$$"
    if mv "$app" "$old"; then
      if mv "$new" "$app"; then
        rm -rf "$old"
        rmdir "$(dirname "$new")" "$(dirname "$(dirname "$new")")" 2>/dev/null
      else
        mv "$old" "$app"
      fi
    fi
  fi
fi
if [ "$reopen" = "1" ]; then /usr/bin/open "$app"; fi
`;

// $1 pid, $2 AppImage, $3 staged AppImage, $4 "1" to start it afterwards.
const APPIMAGE_SWAP_SCRIPT = `
pid="$1"; app="$2"; new="$3"; reopen="$4"
i=0
while kill -0 "$pid" 2>/dev/null; do
  sleep 0.2; i=$((i+1))
  if [ "$i" -gt 600 ]; then exit 1; fi
done
if [ -e "$new" ] && mv -f "$new" "$app"; then
  rmdir "$(dirname "$new")" "$(dirname "$(dirname "$new")")" 2>/dev/null
fi
if [ "$reopen" = "1" ]; then "$app" >/dev/null 2>&1 & fi
`;

// The install folder, renamed once nothing runs from it: the renames are
// tried for a while after the App exits and undone together if the second
// fails. The uninstall entry NSIS wrote (HKCU, by its InstallLocation) then
// names the new version.
const WINDOWS_SWAP_SCRIPT = `
param(
  [int]$AppPid = $(if ($env:OPENPROGRAM_SWAP_PID) { [int]$env:OPENPROGRAM_SWAP_PID } else { 0 }),
  [string]$App = $env:OPENPROGRAM_SWAP_APP,
  [string]$New = $env:OPENPROGRAM_SWAP_NEW,
  [string]$Executable = $env:OPENPROGRAM_SWAP_EXECUTABLE,
  [string]$Version = $env:OPENPROGRAM_SWAP_VERSION,
  [string]$Reopen = $env:OPENPROGRAM_SWAP_REOPEN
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
  Remove-Item -LiteralPath (Split-Path -Parent $New) -Recurse -Force -ErrorAction SilentlyContinue
  try { [IO.Directory]::Delete((Split-Path -Parent (Split-Path -Parent $New)), $false) } catch { }
  Remove-Item -LiteralPath $Old -Recurse -Force -ErrorAction SilentlyContinue
}
if ($Reopen -eq "1" -and $Executable) {
  $Launch = Join-Path $App $Executable
  if (Test-Path -LiteralPath $Launch) { Start-Process -FilePath $Launch }
}
`;

function electronModule() {
  try {
    const electron = require("electron");
    return typeof electron === "object" ? electron : null;
  } catch {
    return null;
  }
}

const RETRYABLE_FS_CODES = new Set(["EPERM", "EBUSY", "EACCES"]);

function sleepSync(ms) {
  if (typeof Atomics?.wait === "function" && typeof SharedArrayBuffer === "function") {
    try {
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
      return;
    } catch {
      // Fall back when SharedArrayBuffer is unavailable.
    }
  }
  const until = Date.now() + ms;
  while (Date.now() < until) { /* brief busy wait fallback */ }
}

function makeTreeWritableSync(target) {
  let info;
  try {
    info = fs.lstatSync(target);
  } catch {
    return;
  }
  if (info.isSymbolicLink()) return;
  if (info.isDirectory()) {
    try { fs.chmodSync(target, info.mode | 0o700); } catch {}
    let entries = [];
    try { entries = fs.readdirSync(target); } catch {}
    for (const entry of entries) makeTreeWritableSync(path.join(target, entry));
    return;
  }
  try { fs.chmodSync(target, info.mode | 0o200); } catch {}
}

function removeSyncWithRetry(target) {
  for (let attempt = 0; attempt < 10; attempt += 1) {
    try {
      fs.rmSync(target, { recursive: true, force: true });
      return;
    } catch (error) {
      if (!RETRYABLE_FS_CODES.has(error?.code) || attempt === 9) throw error;
      if (process.platform === "win32") makeTreeWritableSync(target);
      sleepSync(50 * (attempt + 1));
    }
  }
}

function renameSyncWithRetry(source, target) {
  for (let attempt = 0; attempt < 10; attempt += 1) {
    try {
      fs.renameSync(source, target);
      return;
    } catch (error) {
      if (!RETRYABLE_FS_CODES.has(error?.code) || attempt === 9) throw error;
      sleepSync(50 * (attempt + 1));
    }
  }
}

function chromiumFetch(net, url, { method = "GET", headers = {}, signal } = {}) {
  return new Promise((resolve, reject) => {
    const request = net.request({
      url,
      method,
      redirect: "manual",
      credentials: "omit",
      cache: "no-store",
    });
    let hasAcceptEncoding = false;
    for (const [name, value] of Object.entries(headers || {})) {
      if (name.toLowerCase() === "accept-encoding") hasAcceptEncoding = true;
      request.setHeader(name, value);
    }
    if (!hasAcceptEncoding) request.setHeader("Accept-Encoding", "identity");
    let settled = false;
    const abort = () => {
      if (settled) return;
      settled = true;
      request.abort();
      reject(new DOMException("The operation was aborted.", "AbortError"));
    };
    if (signal?.aborted) {
      abort();
      return;
    }
    const cleanup = () => {
      signal?.removeEventListener("abort", abort);
    };
    signal?.addEventListener("abort", abort, { once: true });
    request.on("redirect", (status, _method, location) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(new Response(null, { status, headers: { location } }));
      request.abort();
    });
    request.on("response", (response) => {
      if (settled) return;
      settled = true;
      cleanup();
      try {
        response.on("aborted", () => {
          response.destroy(new Error("response aborted"));
        });
        const received = new Headers();
        for (const [name, value] of Object.entries(response.headers)) {
          for (const item of Array.isArray(value) ? value : [value]) {
            if (typeof item === "string") received.append(name, item);
          }
        }
        const empty = [204, 205, 304].includes(response.statusCode) || method === "HEAD";
        resolve(new Response(empty ? null : Readable.toWeb(response), {
          status: response.statusCode,
          statusText: response.statusMessage,
          headers: received,
        }));
      } catch (error) {
        request.abort();
        reject(error);
      }
    });
    request.on("error", (error) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    });
    request.end();
  });
}

/** Chromium's network stack where there is one, so the system proxy applies. */
function defaultFetch(url, options) {
  const electron = electronModule();
  if (electron?.net?.request) return chromiumFetch(electron.net, url, options);
  if (electron?.net?.fetch) return electron.net.fetch(url, options);
  return fetch(url, options);
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

function writeJson(file, value) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const temporary = `${file}.${process.pid}.tmp`;
  try {
    fs.writeFileSync(temporary, `${JSON.stringify(value, null, 2)}\n`);
    renameSyncWithRetry(temporary, file);
  } finally {
    try { fs.rmSync(temporary, { force: true }); } catch {}
  }
}

async function hashFile(file) {
  const hash = crypto.createHash("sha256");
  for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  return hash.digest("hex");
}

/** A copy-on-write clone where the disk has them, else a copy, with `mode`. */
async function placeFile(source, target, mode) {
  await fs.promises.rm(target, { force: true });
  await fs.promises.copyFile(source, target, fs.constants.COPYFILE_FICLONE);
  await fs.promises.chmod(target, mode);
}

/** Whether `local` is worth checking for `entry`: the same size, or any earlier version of a file in pieces. */
function likely(local, entry) {
  try {
    const info = fs.lstatSync(local);
    return info.isFile() && (entry.chunks.length > 0 || info.size === entry.size);
  } catch {
    return false;
  }
}

function defaultRun(command, args, options = {}) {
  const done = childProcess.spawnSync(command, args, {
    encoding: "utf8",
    timeout: 600_000,
    ...(options.env ? { env: options.env } : {}),
  });
  return { status: done.status, stdout: done.stdout || "", stderr: done.stderr || (done.error ? done.error.message : "") };
}

/**
 * The shell's App update for one App. `shellVersion` is the App's own
 * version; the rest is injectable for the checks.
 */
function createFullUpdate({
  app, root, shellVersion,
  platform = process.platform, arch = process.arch, execPath = process.execPath,
  appImage = process.platform === "linux" ? process.env.APPIMAGE || "" : "",
  fetchImpl = defaultFetch, spawnImpl = childProcess.spawn, run = defaultRun,
  now = Date.now, pid = process.pid, keys = layers.RELEASE_PUBLIC_KEYS, baseUrl = layers.UPDATES_URL,
  stopWorker = async () => {},
  updateChannel = () => readJson(path.join(app.getPath("userData"), "update-state.json"))?.updateChannel,
  restart = null, codeUpdates = createCodeUpdate,
} = {}) {
  const directory = path.join(root, "full-update");
  const stateFile = path.join(directory, "state.json");
  const where = appTarget({ platform, execPath, appImage });
  const layerName = `shell-${layers.layerPlatform(platform, arch)}`;
  const objects = new layers.ObjectStore(path.join(root, "objects"));
  let preparing = null;
  let applying = null;

  const log = (message) => store.appendRecoveryLog(root, `app update: ${message}`);
  const load = () => {
    const state = readJson(stateFile);
    return state && typeof state === "object" ? state : {};
  };
  const save = (state) => {
    try {
      writeJson(stateFile, state);
    } catch (error) {
      log(`could not save its state: ${error.message}`);
    }
  };

  const code = codeUpdates({
    root, platform, arch, objects, log,
    transport: (onBytes) => layers.createTransport(fetchImpl, { baseUrl, ...(onBytes ? { onBytes } : {}) }),
    pointerName: () => layers.pointerName(updateChannel()),
  });

  function tool(command, args, what, options) {
    const done = run(command, args, options);
    if (done.status !== 0) {
      const detail = `${done.stderr}\n${done.stdout}`.trim().split("\n").at(-1);
      throw new Error(`${what}: ${detail || done.status}`);
    }
    return done;
  }

  /** The Developer ID team that signed a bundle, or null for an ad-hoc or local signature. */
  function macTeam(bundle) {
    const done = run("/usr/bin/codesign", ["-dv", "--verbose=2", bundle]);
    if (done.status !== 0) return null;
    const team = /^TeamIdentifier=(.+)$/m.exec(`${done.stderr}\n${done.stdout}`)?.[1]?.trim() || "";
    return team && team !== "not set" ? team : null;
  }

  function authenticode(file) {
    const script = "$s = Get-AuthenticodeSignature -LiteralPath $env:OPENPROGRAM_SIGNATURE_PATH; "
      + "[pscustomobject]@{status=[string]$s.Status; subject=[string]$s.SignerCertificate.Subject} | ConvertTo-Json -Compress";
    const system = process.env.SystemRoot || "C:\\Windows";
    const done = tool(path.join(system, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
      ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
      "the Authenticode signature could not be read",
      { env: { ...process.env, OPENPROGRAM_SIGNATURE_PATH: file } });
    try {
      const value = JSON.parse(done.stdout);
      return { status: String(value.status || ""), subject: String(value.subject || "") };
    } catch {
      throw new Error(`the Authenticode signature of ${path.basename(file)} is unreadable`);
    }
  }

  /** Check an assembled App the way the versions' updater checks one (official/shell.py verify). */
  function verify(staged, meta) {
    if (where.kind === "appimage") {
      const head = Buffer.alloc(4);
      let descriptor;
      try {
        descriptor = fs.openSync(staged, "r");
        fs.readSync(descriptor, head, 0, 4, 0);
      } catch {
        // Checked below.
      } finally {
        if (descriptor !== undefined) fs.closeSync(descriptor);
      }
      if (head.toString("latin1") !== "\x7fELF") throw new Error("the assembled AppImage is not a Linux program");
      return;
    }
    const relative = String(meta.executable || "");
    if (!relative || !fs.existsSync(path.join(staged, ...relative.split("/")))) throw new Error("the assembled App has no executable");
    if (where.kind === "mac") {
      tool("/usr/bin/xattr", ["-cr", staged], "the assembled App's attributes could not be cleared");
      tool("/usr/bin/codesign", ["--verify", "--deep", "--strict", staged], "the assembled App's signature is invalid");
      if (macTeam(staged) !== macTeam(where.target)) throw new Error("the assembled App is signed by a different developer");
      const version = tool("/usr/bin/plutil", ["-extract", "CFBundleShortVersionString", "raw", "-o", "-",
        path.join(staged, "Contents", "Info.plist")], "the assembled App's version could not be read").stdout.trim();
      if (version !== meta.version) throw new Error(`the assembled App is ${version}, not ${meta.version}`);
      return;
    }
    const built = authenticode(path.join(staged, relative));
    const running = authenticode(path.join(where.target, relative));
    if (running.status === "Valid") {
      if (built.status !== "Valid" || built.subject !== running.subject) {
        throw new Error("the assembled App is not signed by this App's publisher");
      }
    } else if (built.status !== "NotSigned" && (built.status !== "Valid" || !built.subject)) {
      throw new Error(`the assembled App's signature is ${built.status || "unreadable"}`);
    }
  }

  /** The staged App for a newer release, checked to still be there, or null. */
  function staged() {
    const record = load().staged;
    if (!record || typeof record.path !== "string" || compareVersions(record.version, shellVersion) <= 0) return null;
    if (!fs.existsSync(record.path) || record.kind !== where?.kind) return null;
    return record;
  }

  /** The signed pointer, unless it is older than one this computer has seen; null when none is published now. */
  async function published() {
    if (!layers.layerPlatform(platform, arch)) return null;
    const transport = layers.createTransport(fetchImpl, { baseUrl });
    const pointer = await layers.readPointer(transport, layers.pointerName(updateChannel()), keys);
    if (!pointer) return null;
    const pointerName = layers.pointerName(updateChannel());
    const seenFile = readJson(path.join(root, "channel-seen.json"));
    const seen = seenFile?.pointers?.[pointerName] ?? seenFile?.sequence;
    if (Number.isSafeInteger(seen) && pointer.sequence < seen) {
      throw new Error(`the published update ${pointer.sequence} is older than ${seen}, which this computer has already seen`);
    }
    return pointer;
  }

  /** The published App layer when it is newer than this App and can take its place, else null. */
  function newerApp(pointer) {
    const ref = where ? pointer?.layers[layerName] : null;
    if (!ref || compareVersions(ref.version, shellVersion) <= 0) return null;
    return { ref, version: ref.version };
  }

  /** The update that waits for a restart, by either route, or null. */
  function prepared() {
    return staged() || code.ready(load().code);
  }

  function cleanUp() {
    if (where) {
      const base = stagingRoot(where.target);
      removeSyncWithRetry(base);
      try {
        fs.rmdirSync(path.dirname(base));
      } catch {
        // The versions' updater keeps its own staged App there.
      }
    }
    const { failed } = load();
    save(failed ? { failed } : {});
  }

  /** Keep the pieces of `entry` that `source`, an earlier version of the file, has at the same place. */
  async function takePieces(entry, source) {
    let handle;
    try {
      handle = await fs.promises.open(source, "r");
      const spans = layers.chunkSpans(entry.size);
      for (let index = 0; index < entry.chunks.length; index += 1) {
        const [digest] = entry.chunks[index];
        if (objects.has(digest)) continue;
        const [offset, length] = spans[index];
        const block = Buffer.alloc(length);
        const { bytesRead } = await handle.read(block, 0, length, offset);
        if (bytesRead === length && layers.sha256(block) === digest) objects.put(digest, block);
      }
    } catch {
      // What could not be read is fetched.
    } finally {
      await handle?.close();
    }
  }

  /**
   * Make the published release ready for a restart; resolves to
   * { version, kind }. The App is replaced where a newer one is published and
   * this one can be; where not, or when that fails, the release's code
   * installs itself. `onProgress(downloaded, total)` counts only the bytes
   * fetched. `automatic` marks an update nobody clicked for: it does not try
   * an App again that starts could not put in place.
   */
  async function prepare(onProgress = () => {}, { automatic = false } = {}) {
    if (preparing) return preparing;
    preparing = (async () => {
      const pointer = await published();
      if (!pointer) throw new Error("no update is published right now");
      const found = newerApp(pointer);
      const fresh = code.newer(pointer);
      if (!found && !fresh) throw new Error("this computer already has the newest OpenProgram");
      // An App that starts could not put in place comes second: its code may still arrive the other way.
      const givenUp = found && (load().failed || []).includes(found.version);
      const routes = [];
      if (found && !(givenUp && automatic)) routes.push(() => prepareApp(found, onProgress));
      if (fresh) routes[givenUp ? "unshift" : "push"](() => prepareCode(pointer, onProgress));
      let first = new Error(`OpenProgram ${found?.version} could not be put in place on this computer`);
      for (const route of routes) {
        try {
          return await route();
        } catch (error) {
          log(error.message);
          if (route === routes[0]) first = error;
        }
      }
      throw first;
    })().catch((error) => {
      log(`no route brought the update in: ${error.message}`);
      throw error;
    }).finally(() => { preparing = null; });
    return preparing;
  }

  async function prepareCode(pointer, onProgress) {
    const kept = code.ready(load().code);
    if (kept && kept.version === pointer.version) return { version: kept.version, kind: "code" };
    const record = await code.prepare(pointer, onProgress);
    save({ ...load(), code: record });
    return { version: record.version, kind: "code", ...(record.untested ? { untested: record.untested } : {}) };
  }

  /** Assemble the newest App beside this one from what is here and what is missing. */
  async function prepareApp(found, onProgress) {
    const ready = staged();
    if (ready && ready.manifest === found.ref.manifest) return { version: ready.version, kind: ready.kind };
    const trees = layers.createTransport(fetchImpl, { baseUrl });
    const layer = await layers.loadLayer(trees, objects, layerName, found.ref);
    if (layer.meta.version !== found.version || `shell-${layer.meta.platform}` !== layerName) {
      throw new Error(`the App layer is not ${found.version} for this computer`);
    }
    const single = where.kind === "appimage";
    if (single && !(layer.entries.length === 1 && layer.entries[0].path === "OpenProgram.AppImage")) {
      throw new Error("the Linux App layer holds more than the AppImage");
    }
    if (where.kind === "mac" && !macTeam(where.target)) {
      throw new Error("this App has no developer signature, so a new one can't be checked against it");
    }
    log(`assembling OpenProgram ${found.version} from ${layerName}`);

    // What is here already: objects kept before, and the running App's files.
    const files = layer.entries.filter((entry) => entry.symlink === null);
    const local = new Map();
    const sizes = new Map();
    const wanted = new Map();
    for (const entry of files) {
      for (const [digest, size] of layers.parts(entry)) sizes.set(digest, size);
      if (objects.has(entry.sha256)) continue;
      const source = single ? where.target : path.join(where.target, ...entry.path.split("/"));
      if (likely(source, entry)) {
        if (!entry.chunks.length) {
          local.set(entry.sha256, source);
          continue;
        }
        await takePieces(entry, source);
      }
      for (const [digest] of layers.parts(entry)) if (!objects.has(digest)) wanted.set(digest, layer.objects.get(digest));
    }

    // Only the rest is fetched.
    const total = layers.bytesToFetch(objects, wanted);
    let downloaded = 0;
    onProgress(0, total, total > 0 ? "downloading" : "staging_app");
    const transport = layers.createTransport(fetchImpl, {
      baseUrl, onBytes: (count) => {
        downloaded += count;
        onProgress(Math.min(downloaded, total), total, "downloading");
      },
    });
    await layers.fetchObjects(transport, objects, wanted, sizes);
    for (const entry of files) {
      if (entry.chunks.length && !(await objects.join(entry))) throw new Error(`${entry.path} is incomplete`);
    }
    onProgress(total, total, "staging_app");

    const base = stagingRoot(where.target);
    const work = path.join(base, `.work-${pid}`);
    removeSyncWithRetry(work);
    const target = path.join(work, path.basename(where.target));
    const destination = (entry) => (single ? target : path.join(target, ...entry.path.split("/")));
    try {
      const stale = [];
      for (const entry of layer.entries) {
        const into = destination(entry);
        fs.mkdirSync(path.dirname(into), { recursive: true });
        if (entry.symlink !== null) {
          fs.symlinkSync(entry.symlink, into);
          continue;
        }
        if (objects.has(entry.sha256)) {
          await placeFile(objects.path(entry.sha256), into, entry.mode);
          continue;
        }
        try {
          await placeFile(local.get(entry.sha256), into, entry.mode);
          // A running file that changed since it was looked at is fetched instead.
          if (await hashFile(into) !== entry.sha256) stale.push(entry);
        } catch {
          if (!layer.objects.has(entry.sha256)) throw new Error(`${entry.path} could not be staged`);
          stale.push(entry);
        }
      }
      if (stale.length) {
        await layers.fetchObjects(transport, objects,
          new Map(stale.map((entry) => [entry.sha256, layer.objects.get(entry.sha256)])), sizes);
        for (const entry of stale) await placeFile(objects.path(entry.sha256), destination(entry), entry.mode);
      }
      for (const folder of layer.meta.directories || []) {
        if (typeof folder === "string" && folder && !folder.split("/").includes("..")) {
          fs.mkdirSync(path.join(target, ...folder.split("/")), { recursive: true });
        }
      }
      if (where.kind === "windows") {
        // The uninstaller is written by the installer, not the build; the App keeps its own.
        for (const name of fs.readdirSync(where.target)) {
          if (/^Uninstall .*\.exe$/i.test(name) && !fs.existsSync(path.join(target, name))) {
            fs.copyFileSync(path.join(where.target, name), path.join(target, name));
          }
        }
      }
      verify(target, layer.meta);
      const final = path.join(base, path.basename(where.target));
      removeSyncWithRetry(final);
      renameSyncWithRetry(target, final);
      save({
        ...load(),
        staged: { version: found.version, kind: where.kind, path: final, manifest: found.ref.manifest,
          executable: String(layer.meta.executable || ""), at: now() },
        starts: [],
      });
    } finally {
      try { removeSyncWithRetry(work); } catch {}
    }
    log(`OpenProgram ${found.version} is ready to put in place (${downloaded} bytes downloaded)`);
    return { version: found.version, kind: where.kind };
  }

  /** Swap in the staged App once this process exits; `reopen` starts it afterwards. */
  function spawnApply(record, reopen) {
    let child;
    if (record.kind === "windows") {
      const script = path.join(directory, "swap-app.ps1");
      fs.mkdirSync(directory, { recursive: true });
      fs.writeFileSync(script, `\uFEFF${WINDOWS_SWAP_SCRIPT}`, "utf8");
      const system = process.env.SystemRoot || "C:\\Windows";
      child = spawnImpl(path.join(system, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"), [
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
          OPENPROGRAM_SWAP_APP: where.target,
          OPENPROGRAM_SWAP_NEW: record.path,
          OPENPROGRAM_SWAP_EXECUTABLE: record.executable || path.basename(execPath),
          OPENPROGRAM_SWAP_VERSION: record.version,
          OPENPROGRAM_SWAP_REOPEN: reopen ? "1" : "0",
        },
      });
    } else {
      const script = record.kind === "mac" ? MAC_SWAP_SCRIPT : APPIMAGE_SWAP_SCRIPT;
      child = spawnImpl("/bin/sh", ["-c", script, "swap", String(pid), where.target, record.path, reopen ? "1" : "0"],
        { detached: true, stdio: "ignore" });
    }
    child.unref?.();
  }

  /**
   * At start: put a staged newer App in place and open it, instead of starting
   * this one. A staged App that two starts could not put in place is given up.
   */
  function applyAtStart() {
    const state = load();
    if (state.staged && compareVersions(state.staged.version, shellVersion) <= 0) {
      cleanUp();
      return false;
    }
    const record = staged();
    if (!record) return false;
    const starts = Array.isArray(state.starts) ? state.starts : [];
    if (starts.length >= START_ATTEMPTS) {
      log(`OpenProgram ${record.version} did not take its place after ${starts.length} tries; it is given up`);
      const failed = [...new Set([...(state.failed || []), record.version])];
      cleanUp();
      save({ failed });
      return false;
    }
    save({ ...state, starts: [...starts, now()] });
    try {
      spawnApply(record, true);
    } catch (error) {
      log(`could not start putting ${record.version} in place: ${error.message}`);
      return false;
    }
    log(`putting OpenProgram ${record.version} in place of ${shellVersion}`);
    app.releaseSingleInstanceLock?.();
    app.exit(0);
    return true;
  }

  /** Restart into the staged App now (Restart to update). */
  async function apply() {
    if (applying) return applying;
    applying = (async () => {
      const record = staged();
      if (!record) return applyCode();
      try {
        await stopWorker();
      } catch (error) {
        log(`could not stop the background process before restart: ${error.message}`);
      }
      save({ ...load(), starts: [now()] });
      spawnApply(record, true);
      log(`putting OpenProgram ${record.version} in place of ${shellVersion} on restart`);
      setTimeout(() => {
        app.releaseSingleInstanceLock?.();
        app.exit(0);
      }, 300);
      return "";
    })().finally(() => { applying = null; });
    return applying;
  }

  /** Switch to the code that waits, then start this App again on it. */
  async function applyCode() {
    const record = code.ready(load().code);
    if (!record) throw new Error("no update is ready; download it again");
    try {
      await code.apply(record);
    } finally {
      const { code: _done, ...rest } = load();
      save(rest);
    }
    setTimeout(() => {
      if (restart) return restart();
      app.releaseSingleInstanceLock?.();
      app.relaunch();
      return app.exit(0);
    }, 300);
    return "";
  }

  return {
    applyAtStart,
    /** What a version's main.js gets as `context.fullUpdate`. */
    api: {
      /** Whether this App can put a new one in its own place (not a deb, not read-only, not run from its disk image). */
      canReplace: () => Boolean(where),
      /** The published release when this App can bring it in by either route, as { version, installsInPlace }, or null. */
      async available() {
        try {
          const pointer = await published();
          const version = newerApp(pointer)?.version || code.newer(pointer)?.version;
          return version ? { version, installsInPlace: true } : null;
        } catch (error) {
          log(`could not look for an update: ${error.message}`);
          throw error;
        }
      },
      prepare,
      ready: () => {
        const record = prepared();
        return record ? { version: record.version, installsInPlace: true } : null;
      },
      apply,
    },
  };
}

module.exports = {
  APPIMAGE_SWAP_SCRIPT,
  MAC_SWAP_SCRIPT,
  WINDOWS_SWAP_SCRIPT,
  appTarget,
  compareVersions,
  createFullUpdate,
  stagingRoot,
};
