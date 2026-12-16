const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");

const helperPath = path.join(__dirname, "..", "..", "main", "worker", "worker-start-url.js");
assert.ok(
  fs.existsSync(helperPath),
  "desktop worker-start URL helper is missing",
);

const {
  resolveAuthenticatedStartUrl,
  resolveDirectAuthenticatedStartUrl,
  ownerAuthTokenFromStartUrl,
} = require(helperPath);
const crypto = require("crypto");
const http = require("http");
const token = "A".repeat(43);

(async () => {
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "openprogram-desktop-auth-"));
try {
  const fakeBin = path.join(temp, "openprogram");
  const windowsAuthHelper = path.join(temp, "auth-helper.js");
  if (process.platform === "win32") {
    fs.writeFileSync(
      windowsAuthHelper,
      `const a = process.argv.slice(2);\n` +
        `if (JSON.stringify(a) !== JSON.stringify(["web", "auth-url", "--base-url", "http://127.0.0.1:18100"])) process.exit(2);\n` +
        `process.stdout.write("http://localhost:18100/#token=${token}\\n");\n`,
    );
  } else {
    fs.writeFileSync(
      fakeBin,
      `#!/bin/sh\n` +
        `test "$1" = "web" && test "$2" = "auth-url" || exit 2\n` +
        `test "$3" = "--base-url" && test "$4" = "http://127.0.0.1:18100" || exit 3\n` +
        `printf 'http://localhost:18100/#token=${token}\\n'\n`,
      { mode: 0o700 },
    );
  }

  const actual = await resolveAuthenticatedStartUrl(
    "http://127.0.0.1:18100/chat?profile=worker",
    { ...process.env, PATH: `${temp}${path.delimiter}${process.env.PATH || ""}` },
    process.platform === "win32"
      ? [{ command: process.execPath, args: [windowsAuthHelper] }]
      : undefined,
  );
  assert.equal(
    actual,
    `http://localhost:18100/chat?profile=worker#token=${token}`,
    "desktop must preserve its route while bootstrapping the active worker token",
  );

  const embeddedPython = process.platform === "win32"
    ? process.execPath
    : path.join(temp, "embedded-python");
  const embeddedPrefix = [];
  if (process.platform === "win32") {
    const helper = path.join(temp, "embedded-auth-helper.js");
    fs.writeFileSync(
      helper,
      `const a = process.argv.slice(2);\n` +
        `if (JSON.stringify(a) !== JSON.stringify(["-I", "-B", "-m", "openprogram", "web", "auth-url", "--base-url", "http://127.0.0.1:18100"])) process.exit(2);\n` +
        `process.stdout.write("http://127.0.0.1:18100/#token=${token}\\n");\n`,
    );
    embeddedPrefix.push(helper);
  } else {
    fs.writeFileSync(
      embeddedPython,
      `#!/bin/sh\n` +
        `test "$1" = "-I" && test "$2" = "-B" || exit 2\n` +
        `test "$3" = "-m" && test "$4" = "openprogram" || exit 3\n` +
        `test "$5" = "web" && test "$6" = "auth-url" || exit 4\n` +
        `test "$7" = "--base-url" && test "$8" = "http://127.0.0.1:18100" || exit 5\n` +
        `printf 'http://127.0.0.1:18100/#token=${token}\n'\n`,
      { mode: 0o700 },
    );
  }
  const packaged = await resolveAuthenticatedStartUrl(
    "http://127.0.0.1:18100/settings/general",
    { ...process.env, PATH: "/usr/bin:/bin" },
    [{
      command: embeddedPython,
      args: [...embeddedPrefix, "-I", "-B", "-m", "openprogram"],
    }],
  );
  assert.equal(
    packaged,
    `http://127.0.0.1:18100/settings/general#token=${token}`,
    "packaged desktop must bootstrap auth with its embedded Python",
  );

  // A port another program or account holds: `web auth-url` exits 3 and
  // names the holder. The App learns who it is and hands out no token; the
  // next command is not asked, since it would answer about the same port.
  const heldHelper = path.join(temp, "held-helper.js");
  fs.writeFileSync(
    heldHelper,
    `process.stderr.write("port 18100 is in use by PID 4242: other.exe\\n");\nprocess.exit(3);\n`,
  );
  const neverHelper = path.join(temp, "never-helper.js");
  fs.writeFileSync(neverHelper, `require("fs").writeFileSync(${JSON.stringify(path.join(temp, "asked"))}, "1");\n`);
  const holders = [];
  const held = await resolveAuthenticatedStartUrl(
    "http://127.0.0.1:18100/chat",
    process.env,
    [
      { command: process.execPath, args: [heldHelper] },
      { command: process.execPath, args: [neverHelper] },
    ],
    (holder) => holders.push(holder),
  );
  assert.equal(held, null, "a held port must never yield a token URL");
  assert.deepEqual(holders, ["PID 4242: other.exe"]);
  assert.equal(fs.existsSync(path.join(temp, "asked")), false);
} finally {
  fs.rmSync(temp, { recursive: true, force: true });
}

assert.equal(
  ownerAuthTokenFromStartUrl(`http://127.0.0.1:18100/chat#token=${token}`),
  token,
);
assert.equal(ownerAuthTokenFromStartUrl("http://127.0.0.1:18100/chat"), null);
assert.equal(ownerAuthTokenFromStartUrl("not a url"), null);

const preload = fs.readFileSync(path.join(__dirname, "..", "..", "main", "preload.js"), "utf8");
assert.match(preload, /refreshOwnerAuth:\s*\(\)\s*=>\s*ipcRenderer\.invoke\("owner-auth:refresh"\)/);
const main = fs.readFileSync(path.join(__dirname, "..", "..", "main.js"), "utf8");
assert.match(main, /ipcMain\.handle\("owner-auth:refresh"/);

// Asking starts Python: it must never block the main process.
const helperSource = fs.readFileSync(helperPath, "utf8");
assert.doesNotMatch(helperSource, /execFileSync|spawnSync/);
assert.match(main, /let workerStartUrlTask = null/, "callers asking at once share one run");

// Direct Node challenge resolution must verify state files + HMAC proof without Python.
{
  const directDir = fs.mkdtempSync(path.join(os.tmpdir(), "openprogram-direct-auth-"));
  const rawToken = crypto.randomBytes(32);
  const directToken = rawToken.toString("base64url");
  const fingerprint = "sha256:" + crypto.createHash("sha256").update(rawToken).digest("hex").slice(0, 12);
  let returnWrongProof = false;
  const server = http.createServer((req, res) => {
    const reqUrl = new URL(req.url, "http://127.0.0.1");
    if (reqUrl.pathname !== "/api/auth/challenge") {
      res.writeHead(404).end();
      return;
    }
    if (returnWrongProof) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ proof: "bad-proof" }));
      return;
    }
    const nonce = Buffer.from(reqUrl.searchParams.get("nonce") || "", "base64url");
    const proof = crypto
      .createHmac("sha256", rawToken)
      .update(Buffer.concat([Buffer.from("openprogram-web-challenge-v1\0", "ascii"), nonce, Buffer.from([0])]))
      .digest("base64url");
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ proof }));
  });
  try {
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = server.address().port;
    const origin = `http://127.0.0.1:${port}`;
    fs.mkdirSync(path.join(directDir, "web"), { recursive: true });
    fs.writeFileSync(path.join(directDir, "worker.port"), `${port}\n`);
    fs.writeFileSync(path.join(directDir, "web", "token"), directToken);
    fs.writeFileSync(path.join(directDir, "web", "access.json"), JSON.stringify({
      version: 1,
      bind_host: "127.0.0.1",
      port,
      effective_origins: [origin],
      token_fingerprint: fingerprint,
    }));

    const resolved = await resolveDirectAuthenticatedStartUrl(`${origin}/chat?profile=dev`, directDir);
    assert.equal(resolved, `${origin}/chat?profile=dev#token=${directToken}`);

    returnWrongProof = true;
    assert.equal(await resolveDirectAuthenticatedStartUrl(`${origin}/chat`, directDir), null);
    returnWrongProof = false;

    fs.writeFileSync(path.join(directDir, "web", "access.json"), JSON.stringify({
      version: 1,
      bind_host: "127.0.0.1",
      port,
      effective_origins: [origin],
      token_fingerprint: "sha256:000000000000",
    }));
    assert.equal(await resolveDirectAuthenticatedStartUrl(`${origin}/chat`, directDir), null);

    fs.writeFileSync(path.join(directDir, "worker.port"), `${port + 1}\n`);
    assert.equal(await resolveDirectAuthenticatedStartUrl(`${origin}/chat`, directDir), null);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(directDir, { recursive: true, force: true });
  }
}

// Direct Node challenge resolution must respect a hard deadline and reject port/token races mid-challenge.
{
  const raceDir = fs.mkdtempSync(path.join(os.tmpdir(), "openprogram-direct-race-"));
  const rawToken = crypto.randomBytes(32);
  const raceToken = rawToken.toString("base64url");
  const fingerprint = "sha256:" + crypto.createHash("sha256").update(rawToken).digest("hex").slice(0, 12);
  let mode = "stall";
  const server = http.createServer((req, res) => {
    const reqUrl = new URL(req.url, "http://127.0.0.1");
    if (reqUrl.pathname !== "/api/auth/challenge") {
      res.writeHead(404).end();
      return;
    }
    if (mode === "stall") {
      // Send headers/partial chunk and stall past timeoutMs to verify hard deadline.
      res.writeHead(200, { "Content-Type": "application/json" });
      res.write("{");
      return;
    }
    if (mode === "port-race") {
      fs.writeFileSync(path.join(raceDir, "worker.port"), "99999\n");
    }
    const nonce = Buffer.from(reqUrl.searchParams.get("nonce") || "", "base64url");
    const proof = crypto
      .createHmac("sha256", rawToken)
      .update(Buffer.concat([Buffer.from("openprogram-web-challenge-v1\0", "ascii"), nonce, Buffer.from([0])]))
      .digest("base64url");
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ proof }));
  });
  try {
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = server.address().port;
    const origin = `http://127.0.0.1:${port}`;
    fs.mkdirSync(path.join(raceDir, "web"), { recursive: true });
    fs.writeFileSync(path.join(raceDir, "worker.port"), `${port}\n`);
    fs.writeFileSync(path.join(raceDir, "web", "token"), raceToken);
    fs.writeFileSync(path.join(raceDir, "web", "access.json"), JSON.stringify({
      version: 1,
      bind_host: "127.0.0.1",
      port,
      effective_origins: [origin],
      token_fingerprint: fingerprint,
    }));

    const started = Date.now();
    const stalled = await resolveDirectAuthenticatedStartUrl(`${origin}/chat`, raceDir, { timeoutMs: 80 });
    assert.equal(stalled, null, "stalled challenge must resolve to null within hard deadline");
    assert.ok(Date.now() - started < 1000, "hard deadline must prevent hanging on partial/trickled challenge response");

    mode = "port-race";
    assert.equal(
      await resolveDirectAuthenticatedStartUrl(`${origin}/chat`, raceDir, { timeoutMs: 500 }),
      null,
      "port change during challenge must invalidate result",
    );
  } finally {
    server.closeAllConnections?.();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(raceDir, { recursive: true, force: true });
  }
}

console.log("worker start URL check passed");
})().catch((error) => { console.error(error); process.exitCode = 1; });
