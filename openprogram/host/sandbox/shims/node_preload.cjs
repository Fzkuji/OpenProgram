"use strict";

// Convenience interception only. NODE_OPTIONS and this preload can be bypassed.
// On this computer a deletion goes to openprogram.host.sandbox.recoverable_delete
// (OPENPROGRAM_DELETE_PYTHON); on a machine reached over SSH or in a Docker
// container, where this file is copied, to the shell shim in OPENPROGRAM_DELETE_SHIMS.
const childProcess = require("node:child_process");
const fs = require("node:fs");
const fsp = require("node:fs/promises");
const path = require("node:path");

const python = process.env.OPENPROGRAM_DELETE_PYTHON;
const shims = process.env.OPENPROGRAM_DELETE_SHIMS;
const enabled = process.env.OPENPROGRAM_RECOVERABLE_TRASH && (python || shims);

function asPath(target) {
  if (typeof target === "string") return target;
  // A Buffer may hold bytes no string names; neither it nor a URL is deleted.
  const error = new TypeError("recoverable deletion only accepts string paths");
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

function remove(target, expect, missingOk = false) {
  target = asPath(target);
  let stat = null;
  try { stat = fs.lstatSync(target); } catch (caught) {
    if (caught.code !== "ENOENT") throw caught;
  }
  if (stat === null) {
    if (missingOk) return;
    throw failure(`ENOENT: no such file or directory, '${target}'`, "ENOENT");
  }
  if (expect === "tree" && !stat.isDirectory()) {
    throw failure(`ENOTDIR: not a directory, '${target}'`, "ENOTDIR");
  }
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
