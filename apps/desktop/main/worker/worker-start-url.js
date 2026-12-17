const { execFile } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const https = require("https");
const path = require("path");

const DEFAULT_COMMANDS = [
  { command: "openprogram", args: [] },
  { command: "/opt/miniconda3/bin/openprogram", args: [] },
];

const OWNER_TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;
const CHALLENGE_DOMAIN = Buffer.from("openprogram-web-challenge-v1\0", "ascii");
const TRANSIENT_FS_ERROR_CODES = new Set(["EBUSY", "EPERM", "EACCES"]);

async function readFileWithRetry(filePath, retries = 5, delayMs = 40) {
  for (let attempt = 0; attempt < retries; attempt += 1) {
    try {
      return await fs.promises.readFile(filePath, "utf8");
    } catch (error) {
      if (!TRANSIENT_FS_ERROR_CODES.has(error?.code) || attempt === retries - 1) throw error;
      await new Promise((resolve) => setTimeout(resolve, delayMs));
    }
  }
  return "";
}

function stringsEqualConstantTime(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const bufA = Buffer.from(a, "utf8");
  const bufB = Buffer.from(b, "utf8");
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}

function fetchChallengeJson(urlString, timeoutMs) {
  return new Promise((resolve) => {
    let settled = false;
    let req = null;
    const done = (val) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      resolve(val);
    };
    // Node http.get({ timeout }) only guards socket inactivity; enforce a hard
    // total deadline so a stalled/trickling listener cannot block startup.
    const deadline = setTimeout(() => {
      try {
        req?.destroy?.();
      } catch {
        /* ignore */
      }
      done(null);
    }, timeoutMs);
    deadline.unref?.();

    const transport = urlString.startsWith("https:") ? https : http;
    try {
      req = transport.get(urlString, { timeout: timeoutMs }, (res) => {
        if (res.statusCode !== 200) {
          res.resume();
          done(null);
          return;
        }
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => {
          body += chunk;
          if (body.length > 65536) {
            req.destroy();
            done(null);
          }
        });
        res.on("end", () => {
          try {
            done(JSON.parse(body));
          } catch {
            done(null);
          }
        });
      });
    } catch {
      done(null);
      return;
    }
    req.on("timeout", () => {
      req.destroy();
      done(null);
    });
    req.on("error", () => done(null));
  });
}

function parseValidatedAccess(accessRaw, tokenRaw, requestedPort, requestedOrigin) {
  if (!OWNER_TOKEN_RE.test(tokenRaw)) return null;
  const rawToken = Buffer.from(tokenRaw, "base64url");
  if (rawToken.length !== 32) return null;
  let access;
  try {
    access = JSON.parse(accessRaw);
  } catch {
    return null;
  }
  if (
    !access ||
    typeof access !== "object" ||
    access.version !== 1 ||
    access.port !== requestedPort ||
    !Array.isArray(access.effective_origins) ||
    !access.effective_origins.includes(requestedOrigin) ||
    typeof access.token_fingerprint !== "string"
  ) {
    return null;
  }
  const expectedFingerprint =
    "sha256:" + crypto.createHash("sha256").update(rawToken).digest("hex").slice(0, 12);
  if (!stringsEqualConstantTime(access.token_fingerprint, expectedFingerprint)) return null;
  return { access, rawToken };
}

/**
 * Resolve an authenticated start URL directly in Node using the worker's
 * state files and `/api/auth/challenge` HMAC proof (avoids spawning Python on
 * every desktop launch). Returns null on any mismatch or error so callers can
 * fall back to `resolveAuthenticatedStartUrl`.
 */
async function resolveDirectAuthenticatedStartUrl(startUrl, stateDir, options = {}) {
  try {
    if (typeof stateDir !== "string" || !stateDir.trim()) return null;
    const requested = new URL(startUrl);
    if (requested.protocol !== "http:" && requested.protocol !== "https:") return null;
    const requestedOrigin = requested.origin;
    const requestedPort = Number(requested.port || (requested.protocol === "https:" ? 443 : 80));
    if (!Number.isInteger(requestedPort) || requestedPort <= 0) return null;

    const timeoutMs = Number.isFinite(options.timeoutMs) ? options.timeoutMs : 1000;
    const [portRaw, accessRaw, tokenRaw] = await Promise.all([
      readFileWithRetry(path.join(stateDir, "worker.port")),
      readFileWithRetry(path.join(stateDir, "web", "access.json")),
      readFileWithRetry(path.join(stateDir, "web", "token")),
    ]);
    if (Number.parseInt(portRaw.trim(), 10) !== requestedPort) return null;
    const parsed = parseValidatedAccess(accessRaw, tokenRaw, requestedPort, requestedOrigin);
    if (!parsed) return null;

    const nonceBytes = crypto.randomBytes(32);
    const nonce = nonceBytes.toString("base64url");
    const challengeUrl = `${requestedOrigin}/api/auth/challenge?nonce=${encodeURIComponent(nonce)}`;
    const payload = await fetchChallengeJson(challengeUrl, timeoutMs);
    const proof = payload && typeof payload === "object" ? payload.proof : null;
    const expectedProof = crypto
      .createHmac("sha256", parsed.rawToken)
      .update(Buffer.concat([CHALLENGE_DOMAIN, nonceBytes, Buffer.from([0])]))
      .digest("base64url");
    if (!stringsEqualConstantTime(proof, expectedProof)) return null;

    const [portAfterRaw, accessAfterRaw, tokenAfterRaw] = await Promise.all([
      readFileWithRetry(path.join(stateDir, "worker.port")),
      readFileWithRetry(path.join(stateDir, "web", "access.json")),
      readFileWithRetry(path.join(stateDir, "web", "token")),
    ]);
    if (Number.parseInt(portAfterRaw.trim(), 10) !== requestedPort) return null;
    const parsedAfter = parseValidatedAccess(accessAfterRaw, tokenAfterRaw, requestedPort, requestedOrigin);
    if (
      !parsedAfter ||
      tokenAfterRaw !== tokenRaw ||
      !stringsEqualConstantTime(parsedAfter.access.token_fingerprint, parsed.access.token_fingerprint)
    ) {
      return null;
    }

    const bootstrap = new URL(requestedOrigin);
    bootstrap.pathname = requested.pathname;
    bootstrap.search = requested.search;
    bootstrap.hash = `#token=${tokenRaw}`;
    return bootstrap.toString();
  } catch {
    return null;
  }
}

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

module.exports = {
  EXIT_PORT_HELD,
  resolveAuthenticatedStartUrl,
  resolveDirectAuthenticatedStartUrl,
  ownerAuthTokenFromStartUrl,
};
