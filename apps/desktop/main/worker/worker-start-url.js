const { execFile } = require("child_process");

const DEFAULT_COMMANDS = [
  { command: "openprogram", args: [] },
  { command: "/opt/miniconda3/bin/openprogram", args: [] },
];

function ownerAuthTokenFromStartUrl(startUrl) {
  try {
    const match = /^#token=([A-Za-z0-9_-]{43})$/.exec(new URL(startUrl).hash);
    return match ? match[1] : null;
  } catch (_error) {
    return null;
  }
}

// `web auth-url` exits with this when this account has no worker but
// something else listens on the port (openprogram/interfaces/cli/commands/background_processes/web.py).
const EXIT_PORT_HELD = 3;

// One `web auth-url` run, without blocking the main process (it starts
// Python, which takes from a few hundred milliseconds to seconds).
function runAuthCommand(command, args, env) {
  return new Promise((resolve) => {
    const child = execFile(command, args, {
      encoding: "utf8",
      env,
      timeout: 5000,
      windowsHide: process.platform === "win32",
    }, (error, stdout, stderr) => resolve({ error, stdout: String(stdout || ""), stderr: String(stderr || "") }));
    child.stdin?.end(); // nothing to read, as before
  });
}

/**
 * The start URL with this account's sign-in token, or null. `onPortHeld`
 * receives the holder `web auth-url` names when the port belongs to another
 * program or another account; such a listener is never given a token.
 */
async function resolveAuthenticatedStartUrl(
  startUrl,
  env = process.env,
  commands = DEFAULT_COMMANDS,
  onPortHeld = () => {},
) {
  const baseUrl = new URL(startUrl).origin;
  for (const candidate of commands) {
    const { error, stdout, stderr } = await runAuthCommand(
      candidate.command,
      [...candidate.args, "web", "auth-url", "--base-url", baseUrl],
      env,
    );
    if (error) {
      if (error.code === EXIT_PORT_HELD) {
        const line = stderr.trim().split(/\r?\n/).pop() || "";
        onPortHeld(line.replace(/^port \d+ is in use by /, ""));
        return null;
      }
      continue; // Try the next explicitly allowed command.
    }
    try {
      const bootstrap = new URL(stdout.trim());
      if (!/^#token=[A-Za-z0-9_-]{43}$/.test(bootstrap.hash)) continue;
      const requested = new URL(startUrl);
      bootstrap.pathname = requested.pathname;
      bootstrap.search = requested.search;
      return bootstrap.toString();
    } catch (_error) {
      // Not a URL: try the next command.
    }
  }
  return null;
}

module.exports = { EXIT_PORT_HELD, resolveAuthenticatedStartUrl, ownerAuthTokenFromStartUrl };
