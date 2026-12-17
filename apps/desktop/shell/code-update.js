"use strict";
// A published version's code, brought in by this shell when the installed
// version's updater can't.
//
// full-update.js replaces the App, which works only for a release that has a
// newer App. Most releases change only the code. For those this file fetches
// the signed code layer with the shell's own reader (layer.js), writes the new
// version's own updater beside the versions, and runs that: the new version
// builds, tries and switches to itself. Of what is installed it uses only the
// Python and its packages, and every version kept here has those, so one that
// is damaged is passed over. When none starts, the release's own base is
// fetched again and its Python is used.
//
//   <runtime>/updater/<layer>/source/openprogram   the new version's package
//   <runtime>/updater/<layer>/from/<pointer>       the signed pointer it installs
//
// Its other half is openprogram/operations/self_update/official/rescue.py.
// full-update.js decides when this route is taken.

const childProcess = require("node:child_process");
// Bypass Electron's ASAR fs patch, as layer.js does.
const fs = process.versions.electron ? require("original-fs") : require("node:fs");
const path = require("node:path");
const layers = require("./layer");
const pointers = require("./pointer");
const store = require("./store");

const PACKAGE = "source/openprogram/";
const FRONTEND = "frontend/";
const SCRIPT = ["openprogram", "operations", "self_update", "official", "rescue.py"];
const PROGRESS_PREFIX = "OPENPROGRAM_PROGRESS ";
const MAX_ANCESTORS = 64;
// An updater that says nothing for this long has stopped; its longest silent step is a trial's migration.
const SILENCE_MS = 45 * 60_000;

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

/** The version's site-packages, or null. */
function sitePackages(root, id) {
  const venv = path.join(root, "versions", id, "venv");
  const windows = path.join(venv, "Lib", "site-packages");
  if (fs.existsSync(windows)) return windows;
  try {
    const python = fs.readdirSync(path.join(venv, "lib")).find((name) => name.startsWith("python"));
    return python ? path.join(venv, "lib", python, "site-packages") : null;
  } catch {
    return null;
  }
}

function createCodeUpdate({
  root, platform = process.platform, arch = process.arch, objects, log = () => {},
  transport, pointerName, pointerKeys, spawnImpl = childProcess.spawn, run = childProcess.spawnSync,
  environment = process.env, silenceMs = SILENCE_MS,
}) {
  const home = path.join(root, "updater");

  const manifestOf = (id) => store.readManifest(root, id);

  function current() {
    try {
      return pointers.readOrRecover(root).version;
    } catch {
      return null;
    }
  }

  /** Whether what runs here already holds the published code: its chain of versions names it or a later one. */
  function holds(pointer) {
    let id = current();
    for (let count = 0; id && count < MAX_ANCESTORS; count += 1) {
      const manifest = manifestOf(id);
      if (!manifest) return false;
      const { official } = manifest;
      if (official?.commit === pointer.commit || manifest.commit === pointer.commit) return true;
      if (Number.isSafeInteger(official?.sequence) && official.sequence >= pointer.sequence) return true;
      id = typeof manifest.parent === "string" ? manifest.parent : null;
    }
    return false;
  }

  /** The published code when this computer does not have it yet, else null. */
  function newer(pointer) {
    if (!pointer?.layers?.code || holds(pointer)) return null;
    return { version: pointer.version, ref: pointer.layers.code };
  }

  /** Why this Python can't run the updater in `directory`, as the updater itself says; null when it can. */
  function cannotRun(file, directory) {
    const done = run(file, ["-I", "-B", path.join(directory, "source", ...SCRIPT), "--can-run"], {
      encoding: "utf8", timeout: 120_000, windowsHide: true,
    });
    return done.status === 0 ? null : String(done.stderr || done.error?.message || `code ${done.status}`).trim().split("\n").at(-1);
  }

  /** A Python here that can run the updater in `directory`: the running version's first. */
  function python(directory) {
    let pointer = null;
    try {
      pointer = pointers.readOrRecover(root);
    } catch {
      // The versions themselves are looked through below.
    }
    let kept = [];
    try {
      kept = fs.readdirSync(path.join(root, "versions")).sort().reverse();
    } catch {
      // None to look through.
    }
    const ids = [...new Set([pointer?.version, pointer?.last_good, pointer?.previous_good, ...kept])]
      .filter((id) => id && pointers.validId(id));
    for (const id of ids) {
      const file = store.venvPython(root, id, platform);
      if (!fs.existsSync(file)) continue;
      const reason = cannotRun(file, directory);
      if (!reason) return file;
      log(`the Python of ${id} cannot run the new updater: ${reason}`);
    }
    return null;
  }

  /**
   * What runs the updater: a version's Python, or else that of the release's
   * base, which is fetched again when the one here is damaged.
   */
  async function interpreter(pointer, code, updaterDirectory, onProgress) {
    const found = python(updaterDirectory);
    if (found) return { command: found, extra: [] };
    const base = String(code.meta.base);
    const directory = path.join(root, "bases", base);
    const command = platform === "win32" ? path.join(directory, "python", "python.exe") : path.join(directory, "python", "bin", "python3");
    if (cannotRun(command, updaterDirectory)) {
      log(`no Python here starts; fetching the runtime ${base} again`);
      const name = `runtime-${layers.layerPlatform(platform, arch)}`;
      if (!pointer.layers[name]) throw new Error("no Python on this computer starts, and none is published for it");
      const layer = await layers.loadLayer(transport(), objects, name, pointer.layers[name]);
      if (layer.meta.base !== base) throw new Error(`the published runtime is not ${base}`);
      await bring([layer], onProgress);
      place(layer, directory);
      const repaired = python(updaterDirectory);
      if (repaired) return { command: repaired, extra: [] };
      const reason = cannotRun(command, updaterDirectory);
      if (reason) throw new Error(`no Python on this computer can run the new updater: ${reason}`);
    }
    return { command, extra: ["--root", root] };
  }

  /** Write a base whole beside the damaged one, then put it in its place. */
  function place(layer, directory) {
    const staging = path.join(root, "bases", `.staging-updater-${process.pid}`);
    fs.rmSync(staging, { recursive: true, force: true });
    for (const entry of layer.entries) {
      const into = path.join(staging, ...entry.path.split("/"));
      fs.mkdirSync(path.dirname(into), { recursive: true });
      if (entry.symlink !== null) {
        fs.symlinkSync(entry.symlink, into);
        continue;
      }
      fs.copyFileSync(objects.path(entry.sha256), into, fs.constants.COPYFILE_FICLONE);
      fs.chmodSync(into, entry.mode);
    }
    if (fs.existsSync(directory)) {
      const trash = path.join(root, "trash");
      fs.mkdirSync(trash, { recursive: true });
      fs.renameSync(directory, path.join(trash, `base-damaged-${Date.now()}`));
    }
    fs.renameSync(staging, directory);
  }

  /** Where a file of the layer may already be, as the installed version has it. */
  function localFile(name, file, site, base) {
    if (name !== "code") return base && path.join(base, ...file.split("/"));
    if (!site) return null;
    if (file.startsWith(PACKAGE)) return path.join(site, "openprogram", ...file.slice(PACKAGE.length).split("/"));
    if (file.startsWith(FRONTEND)) {
      return path.join(site, "openprogram", "interfaces", "server", "_frontend", ...file.slice(FRONTEND.length).split("/"));
    }
    return null;
  }

  /** Take what `source` has of `entry`: the whole file, or its pieces at the same places. */
  function take(entry, source) {
    let data;
    try {
      const info = fs.lstatSync(source);
      if (!info.isFile() || (!entry.chunks.length && info.size !== entry.size)) return;
      data = fs.readFileSync(source);
    } catch {
      return;
    }
    if (!entry.chunks.length) {
      if (layers.sha256(data) === entry.sha256) objects.put(entry.sha256, data);
      return;
    }
    layers.chunkSpans(entry.size).forEach(([offset, length], index) => {
      const [digest] = entry.chunks[index];
      const piece = data.subarray(offset, offset + length);
      if (!objects.has(digest) && piece.length === length && layers.sha256(piece) === digest) objects.put(digest, piece);
    });
  }

  /** Bring every object of the code, and of its base when that is new here, into the store. */
  async function gather(pointer, onProgress) {
    const trees = transport();
    const code = await layers.loadLayer(trees, objects, "code", pointer.layers.code);
    const all = [code];
    const running = manifestOf(current() || "");
    const base = String(code.meta.base || "");
    if (!pointers.validId(base)) throw new Error("the published code names no valid runtime");
    if (!fs.existsSync(path.join(root, "bases", base))) {
      const name = `runtime-${layers.layerPlatform(platform, arch)}`;
      if (!pointer.layers[name]) throw new Error(`the runtime of OpenProgram ${pointer.version} is not published for this computer yet`);
      all.push(await layers.loadLayer(trees, objects, name, pointer.layers[name]));
    }
    await bring(all, onProgress, running);
    return code;
  }

  /** Every file of these layers in the store: what is on this disk already, then what is not. */
  async function bring(all, onProgress, running = null) {
    const site = running ? sitePackages(root, running.id) : null;
    const oldBase = running ? path.join(root, "bases", String(running.base)) : null;
    const sizes = new Map();
    const wanted = new Map();
    const files = [];
    for (const layer of all) {
      for (const entry of layer.entries) {
        if (entry.symlink !== null) continue;
        files.push(entry);
        objects.dropDamaged(entry.sha256);
        for (const [digest, size] of layers.parts(entry)) sizes.set(digest, size);
        if (objects.has(entry.sha256)) continue;
        const source = localFile(layer.name, entry.path, site, oldBase);
        if (source) take(entry, source);
        for (const [digest] of layers.parts(entry)) if (!objects.has(digest)) wanted.set(digest, layer.objects.get(digest));
      }
      await null; // Hashing a base takes seconds; the window keeps answering between layers.
    }
    const total = layers.bytesToFetch(objects, wanted);
    let downloaded = 0;
    onProgress(0, total, "downloading");
    await layers.fetchObjects(transport((count) => {
      downloaded += count;
      onProgress(Math.min(downloaded, total), total, "downloading");
    }), objects, wanted, sizes);
    for (const entry of files) {
      if (entry.chunks.length && !(await objects.join(entry))) throw new Error(`${entry.path} is incomplete`);
    }
  }

  /** Write the new version's package and the pointer it installs; the folder. */
  function write(pointer, code) {
    const target = path.join(home, pointer.layers.code.manifest.slice(0, 16));
    fs.rmSync(home, { recursive: true, force: true });
    const staging = path.join(home, `.staging-${process.pid}`);
    for (const entry of code.entries) {
      if (entry.symlink !== null || !entry.path.startsWith(PACKAGE)) continue;
      const into = path.join(staging, ...entry.path.split("/"));
      fs.mkdirSync(path.dirname(into), { recursive: true });
      fs.copyFileSync(objects.path(entry.sha256), into, fs.constants.COPYFILE_FICLONE);
      fs.chmodSync(into, entry.mode);
    }
    if (!fs.existsSync(path.join(staging, "source", ...SCRIPT))) {
      throw new Error(`OpenProgram ${pointer.version} cannot install itself`);
    }
    fs.mkdirSync(path.join(staging, "from"), { recursive: true });
    fs.writeFileSync(path.join(staging, "from", pointerName()), pointer.blob);
    fs.renameSync(staging, target);
    return target;
  }

  /** Run the new version's updater; its report. */
  function updater(directory, { command, extra = [] }, action, onProgress = () => {}) {
    const env = { ...environment, OPENPROGRAM_DESKTOP_MANAGED_UPDATES: "1" };
    for (const name of Object.keys(env)) if (name.startsWith("PYTHON")) delete env[name];
    // It installs code only; the App itself is full-update.js's.
    delete env.OPENPROGRAM_APP_PATH;
    if (pointerName() === "latest.json") env.OPENPROGRAM_UPDATE_POINTER = "latest";
    else delete env.OPENPROGRAM_UPDATE_POINTER;
    const script = path.join(directory, "source", ...SCRIPT);
    const args = ["-I", "-B", script, action, "--json", "--from", path.join(directory, "from"), ...extra];
    return new Promise((resolve, reject) => {
      const child = spawnImpl(command, args, { stdio: ["ignore", "pipe", "pipe"], env, windowsHide: true });
      let output = "";
      let said = "";
      let buffer = "";
      let timer = null;
      const listen = () => {
        clearTimeout(timer);
        timer = setTimeout(() => {
          child.kill();
          reject(new Error("the update stopped answering"));
        }, silenceMs);
        timer.unref?.();
      };
      listen();
      child.stdout.on("data", (data) => { output += data; listen(); });
      child.stderr.on("data", (data) => {
        listen();
        buffer += data;
        const lines = buffer.split("\n");
        buffer = lines.pop() ?? "";
        for (const line of lines) {
          if (!line.startsWith(PROGRESS_PREFIX)) {
            if (line.trim()) said = line.trim();
            continue;
          }
          try {
            const { phase, downloaded, total } = JSON.parse(line.slice(PROGRESS_PREFIX.length));
            onProgress(downloaded || 0, total || 0, phase);
          } catch {
            // A progress line that can't be read is skipped.
          }
        }
      });
      child.on("error", (error) => { clearTimeout(timer); reject(error); });
      child.on("close", (code) => {
        clearTimeout(timer);
        let outcome = null;
        try {
          outcome = JSON.parse(output.trim().split(/\r?\n/).at(-1));
        } catch {
          // Described by its last words below.
        }
        if (!outcome || typeof outcome !== "object") {
          reject(new Error(`the new version's updater stopped: ${said.slice(0, 400) || `code ${code}`}`));
          return;
        }
        resolve(outcome);
      });
    });
  }

  /** The held update's details while the new version holds it for a restart; null when it is gone. */
  function held(updateVersion) {
    const updates = path.join(path.dirname(root), "self-updates");
    const id = readJson(path.join(updates, "active.json"))?.update_id;
    if (typeof id !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(id)) return null;
    const state = readJson(path.join(updates, id, "state.json"));
    const detail = state?.detail;
    return state?.phase === "ready" && detail?.held === true && detail.latest_version === updateVersion ? detail : null;
  }

  /** Have the new version build, try and hold itself; what `ready` and `apply` need later. */
  async function prepare(pointer, onProgress = () => {}) {
    const found = newer(pointer);
    if (!found) throw new Error("this computer already has the newest code");
    log(`OpenProgram ${pointer.version} installs itself`);
    const code = await gather(pointer, onProgress);
    const directory = write(pointer, code);
    const runner = await interpreter(pointer, code, directory, onProgress);
    const outcome = await updater(directory, runner, "--prepare", onProgress);
    if (outcome.prepared !== true) throw new Error(outcome.detail || "the new version could not prepare itself");
    log(`OpenProgram ${pointer.version} is ready to switch to`);
    const untested = held(pointer.version)?.trial?.untested;
    if (untested) log(`its trial did not pass on this computer: ${untested}`);
    return { version: pointer.version, kind: "code", directory, ...(untested ? { untested: String(untested).slice(0, 400) } : {}) };
  }

  /** The prepared code when it still waits for a restart, else null. */
  function ready(record) {
    return record?.kind === "code" && fs.existsSync(path.join(String(record.directory || ""), "source", ...SCRIPT))
      && held(record.version) ? record : null;
  }

  /** Switch to it: the new version's worker answers when this resolves. */
  async function apply(record, onProgress = () => {}) {
    // The version it prepared has a Python too, and is among those looked through.
    const command = python(record.directory);
    if (!command) throw new Error("no version on this computer has a Python that can run the new updater");
    const outcome = await updater(record.directory, { command }, "--apply", onProgress);
    if (!outcome.ok || outcome.applied === false) throw new Error(outcome.detail || "the new version was not switched to");
    log(`switched to OpenProgram ${record.version}`);
  }

  return { apply, newer, prepare, ready };
}

module.exports = { createCodeUpdate };
