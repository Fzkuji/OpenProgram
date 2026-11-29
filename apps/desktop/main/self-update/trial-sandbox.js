"use strict";
// How this main process behaves when an update's trial runs it (OPENPROGRAM_TRIAL=1).
//
// The trial starts this code in the running App's Electron, inside the trial's
// OS sandbox, with its own home and browser data. It is a second, separate
// instance: it takes no single-instance lock and opens no remote-debugging
// port, both of which belong to the App the owner is using.
//
// On macOS Chromium registers a Mach service (``<bundle id>.MachPortRendezvousServer.<pid>``)
// as it becomes ready, to hand ports to its helper processes; a sandbox that
// refuses the registration stops it with a failed check. Older updaters'
// trials refuse it, so this code asks first, in a helper process that
// inherits the same sandbox: when the registration is refused, the trial
// judges that this code loads and starts, and no window is opened.

const { spawnSync } = require("child_process");

const PROBE = [
  "import ctypes, os, sys",
  "lib = ctypes.CDLL(None)",
  "port = ctypes.c_uint(0)",
  "bootstrap = ctypes.c_uint.in_dll(lib, 'bootstrap_port')",
  "lib.bootstrap_check_in.argtypes = [ctypes.c_uint, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint)]",
  "name = f'ai.openprogram.desktop.TrialProbe.{os.getpid()}'.encode()",
  "sys.exit(0 if lib.bootstrap_check_in(bootstrap, name, ctypes.byref(port)) == 0 else 3)",
].join("\n");

const REFUSED = 3;

function inTrial(env = process.env) {
  return env.OPENPROGRAM_TRIAL === "1";
}

/**
 * Whether Chromium can become ready in this process's sandbox. Only a refusal
 * the probe saw says no; a probe that could not run leaves the window to be tried.
 */
function chromiumCanStart({ platform = process.platform, run = spawnSync, env = process.env } = {}) {
  if (platform !== "darwin") return true;
  const done = run("python3", ["-I", "-c", PROBE], { env, stdio: "ignore", timeout: 5000 });
  return done.status !== REFUSED;
}

module.exports = { chromiumCanStart, inTrial, REFUSED };
