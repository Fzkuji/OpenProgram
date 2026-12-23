// A newer .deb goes in through the system's own password dialog.
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { packageInstaller } = require("../../main/self-update/package-install");

const bin = fs.mkdtempSync(path.join(os.tmpdir(), "openprogram-package-"));
const program = (name) => fs.writeFileSync(path.join(bin, name), "", { mode: 0o755 });
const file = path.resolve("/tmp/a.deb");
const calls = [];
let ending = [0, ""];
const start = (command, args) => {
  calls.push([path.basename(command), path.basename(args[0]), ...args.slice(1)]);
  const child = new EventEmitter();
  child.stderr = new EventEmitter();
  setImmediate(() => { child.stderr.emit("data", ending[1]); child.emit("close", ending[0]); });
  return child;
};
const options = { platform: "linux", start, directories: [bin] };

async function main() {
  assert.equal(packageInstaller(options), null, "without PolicyKit the system's installer is opened instead");
  program("pkexec");
  program("dpkg");
  assert.equal(packageInstaller({ ...options, platform: "darwin" }), null);
  assert.equal(packageInstaller({ ...options, appImage: "/a.AppImage" }), null);
  assert.equal(await packageInstaller(options)(file), null);
  program("apt-get");
  assert.equal(await packageInstaller(options)(file), null);
  assert.deepEqual(calls, [
    ["pkexec", "dpkg", "--install", file],
    ["pkexec", "apt-get", "install", "--yes", "--reinstall", file],
  ]);
  ending = [126, "Error executing command: Not authorized"];
  assert.match(await packageInstaller(options)(file), /password was not given/);
  ending = [100, "Reading package lists\nE: dpkg was interrupted\n"];
  assert.equal(await packageInstaller(options)(file), "E: dpkg was interrupted");
}

main().finally(() => fs.rmSync(bin, { recursive: true, force: true })).then(
  () => console.log("package install checks passed"),
  (error) => { console.error(error); process.exitCode = 1; },
);
