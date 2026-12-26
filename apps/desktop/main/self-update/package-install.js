"use strict";

/**
 * Installing a newer .deb over this App, which lives in a folder only root
 * writes. PolicyKit shows the system's own password dialog; this App never
 * sees the password.
 */
const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { text } = require("../app-language");

const DISMISSED = 126;

function findProgram(name, directories) {
  return directories.map((directory) => path.join(directory, name)).find((file) => {
    try {
      fs.accessSync(file, fs.constants.X_OK);
      return true;
    } catch (_error) {
      return false;
    }
  }) || null;
}

/** `install(file)`, which resolves to what went wrong or null; null where the system cannot do it. */
function packageInstaller({
  platform = process.platform, appImage = "", start = spawn, directories = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"],
} = {}) {
  if (platform !== "linux" || appImage) return null;
  const ask = findProgram("pkexec", directories);
  const apt = findProgram("apt-get", directories);
  const dpkg = findProgram("dpkg", directories);
  if (!ask || !dpkg) return null;
  // apt brings what the new package needs besides; it takes a file only as a path with a slash.
  const command = (file) => (apt ? [apt, "install", "--yes", "--reinstall", file] : [dpkg, "--install", file]);
  return (file) => new Promise((resolve) => {
    let said = "";
    const child = start(ask, command(path.resolve(file)), { stdio: ["ignore", "ignore", "pipe"] });
    child.stderr?.on("data", (data) => { said = `${said}${data}`.slice(-2000); });
    child.on("error", (error) => resolve(error.message));
    child.on("close", (code) => {
      if (code === 0) resolve(null);
      else if (code === DISMISSED) resolve(text("The password was not given, so nothing was installed.", "没有输入密码，因此未安装任何内容。"));
      else resolve(said.trim().split("\n").at(-1) || text(`The package could not be installed (code ${code}).`, `无法安装软件包（代码 ${code}）。`));
    });
  });
}

module.exports = { packageInstaller };
