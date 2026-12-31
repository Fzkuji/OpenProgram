"use strict";

// Convenience interception only. NODE_OPTIONS and this preload can be bypassed.
// A deletion is a rename into the run's trash and a line in its manifest.jsonl, the
// record openprogram/host/sandbox/recoverable_delete.py writes. What a rename cannot
// do (another file system, a path that is refused) goes to that module
// (OPENPROGRAM_DELETE_PYTHON); on a machine reached over SSH or in a Docker
// container, where this file is copied, to the shell shim in OPENPROGRAM_DELETE_SHIMS.
const childProcess = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const fsp = require("node:fs/promises");
const path = require("node:path");
const { fileURLToPath } = require("node:url");

const python = process.env.OPENPROGRAM_DELETE_PYTHON;
const shims = process.env.OPENPROGRAM_DELETE_SHIMS;
const trash = process.env.OPENPROGRAM_RECOVERABLE_TRASH;
const enabled = trash && (python || shims);
const { appendFileSync, lstatSync, mkdirSync, readdirSync, realpathSync, renameSync } = fs;

function asPath(target) {
  if (typeof target === "string") return target;
  if (typeof target?.href === "string") return fileURLToPath(target);
  if (ArrayBuffer.isView(target)) {
    const bytes = Buffer.from(target.buffer, target.byteOffset, target.byteLength);
    // Bytes that are no text would name another file here.
    if (Buffer.from(bytes.toString("utf8")).equals(bytes)) return bytes.toString("utf8");
  }
  const error = new TypeError("recoverable deletion only accepts paths that are text");
  error.code = "ERR_INVALID_ARG_TYPE";
  throw error;
}

function failure(message, code) {
  const error = new Error(message);
  error.code = code;
  return error;
}

function shellArgs(target, expect, missingOk) {
  if (expect === "empty_directory") return [path.join(shims, "rmdir"), ["--", target]];
  const flags = [];
  if (expect !== "file") flags.push("-r");
  if (missingOk) flags.push("-f");
  return [path.join(shims, "rm"), [...flags, "--", target]];
}

// The kind of file system entry, as the manifest names it.
function kindOf(stat) {
  if (stat.isSymbolicLink()) return "symlink";
  return stat.isDirectory() ? "directory" : "file";
}

// Whether the entry is now in the trash; false leaves it where it was.
function moveToTrash(target, kind) {
  const given = path.basename(target);
  if (!given || given === "." || given === ".." || target.endsWith("/") || target.endsWith(path.sep)) return false;
  // On Windows a junction looks like a symbolic link and is recorded as itself.
  if (process.platform === "win32" && kind === "symlink") return false;
  const source = path.resolve(target);
  try {
    mkdirSync(path.join(trash, "items"), { recursive: true });
    const root = realpathSync.native(trash) + path.sep;
    const located = path.join(realpathSync.native(path.dirname(source)), path.basename(source)) + path.sep;
    if (root.startsWith(located) || located.startsWith(root)) return false;
    const id = crypto.randomBytes(16).toString("hex");
    const name = path.basename(source).replace(/[^A-Za-z0-9_.-]+/g, "_").replace(/^[._]+|[._]+$/g, "").slice(0, 80);
    const destination = path.join(trash, "items", `${id}-${name || "item"}`);
    renameSync(source, destination);
    // Escaped to ASCII: the manifest is read by lines, and U+2028 would end one.
    const line = JSON.stringify({
      id, original_path: source, trash_path: destination, kind, deleted_at: Date.now() / 1000,
    }).replace(/[\u007f-\uffff]/g, (mark) => `\\u${mark.charCodeAt(0).toString(16).padStart(4, "0")}`);
    try {
      appendFileSync(path.join(trash, "manifest.jsonl"), `${line}\n`, { mode: 0o600 });
    } catch {
      renameSync(destination, source);
      return false;
    }
    return true;
  } catch {
    return false;
  }
}

function remove(target, expect, missingOk = false) {
  target = asPath(target);
  let stat = null;
  try { stat = lstatSync(target); } catch (caught) {
    if (caught.code !== "ENOENT") throw caught;
  }
  if (stat === null) {
    if (missingOk) return;
    throw failure(`ENOENT: no such file or directory, '${target}'`, "ENOENT");
  }
  if (expect === "tree" && !stat.isDirectory()) {
    throw failure(`ENOTDIR: not a directory, '${target}'`, "ENOTDIR");
  }
  if (expect === "file" && stat.isDirectory()) throw failure(`EISDIR: is a directory, '${target}'`, "EISDIR");
  if (expect === "empty_directory" && stat.isDirectory() && readdirSync(target).length) {
    throw failure(`ENOTEMPTY: directory not empty, '${target}'`, "ENOTEMPTY");
  }
  if ((expect !== "empty_directory" || stat.isDirectory()) && moveToTrash(target, kindOf(stat))) return;
  let command; let args; const env = { ...process.env, OPENPROGRAM_DELETE_HELPER: "1" };
  if (python) {
    command = python;
    args = ["-m", "openprogram.host.sandbox.recoverable_delete", "delete", target, expect];
    if (missingOk) args.push("missing-ok");
  } else {
    [command, args] = shellArgs(target, expect, missingOk);
  }
  const result = childProcess.spawnSync(command, args, { encoding: "utf8", env });
  if (result.status !== 0) {
    const message = (result.stderr || "recoverable deletion failed").trim();
    if (/not empty/i.test(message)) throw failure(message, "ENOTEMPTY");
    if (/is a directory/i.test(message)) throw failure(message, "EISDIR");
    throw failure(message, result.status === 2 ? "EINVAL" : "EIO");
  }
}

function callbackDelete(target, expect, missingOk, callback) {
  let error = null;
  try { remove(target, expect, missingOk); } catch (caught) { error = caught; }
  process.nextTick(callback, error);
}

if (enabled) {
  fs.unlinkSync = (target) => remove(target, "file");
  fs.unlink = (target, callback) => callbackDelete(target, "file", false, callback);
  fs.rmSync = (target, options = {}) => remove(target, options.recursive ? "any" : "file", !!options.force);
  fs.rm = (target, options, callback) => {
    if (typeof options === "function") { callback = options; options = {}; }
    options ||= {};
    callbackDelete(target, options.recursive ? "any" : "file", !!options.force, callback);
  };
  fs.rmdirSync = (target, options = {}) => remove(target, options.recursive ? "tree" : "empty_directory");
  fs.rmdir = (target, options, callback) => {
    if (typeof options === "function") { callback = options; options = {}; }
    options ||= {};
    callbackDelete(target, options.recursive ? "tree" : "empty_directory", false, callback);
  };

  const promiseMethods = {
    unlink: async (target) => remove(target, "file"),
    rm: async (target, options = {}) => remove(target, options.recursive ? "any" : "file", !!options.force),
    rmdir: async (target, options = {}) => remove(target, options.recursive ? "tree" : "empty_directory"),
  };
  Object.assign(fsp, promiseMethods);
  Object.assign(fs.promises, promiseMethods);
  // ES module imports of node:fs and node:fs/promises read these bindings.
  require("node:module").syncBuiltinESMExports();
}
