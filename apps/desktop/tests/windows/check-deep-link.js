"use strict";

const assert = require("node:assert/strict");
const {
  protocolSchemeForInstance,
  parseSessionFromUrl,
  parseOpenSessionArg,
  registerProtocolClient,
} = require("../../main/windows/deep-link");

assert.equal(protocolSchemeForInstance({ development: false }), "openprogram");
assert.equal(protocolSchemeForInstance({ development: true }), "openprogram-dev");
assert.equal(protocolSchemeForInstance(null), "openprogram");

assert.equal(parseSessionFromUrl("openprogram://s/sess_123"), "sess_123");
assert.equal(parseSessionFromUrl("openprogram://session/sess_123"), "sess_123");
assert.equal(parseSessionFromUrl("openprogram:///s/sess_123"), "sess_123");
assert.equal(parseSessionFromUrl("openprogram://chat?open_session=sess_123"), "sess_123");
assert.equal(parseSessionFromUrl("openprogram-dev://s/dev_456"), "dev_456");
assert.equal(parseSessionFromUrl("openprogram-dev://session/dev_456#msg_1"), "dev_456");
assert.equal(parseSessionFromUrl("http://127.0.0.1:18100/s/local_1"), "local_1");
assert.equal(parseSessionFromUrl("http://localhost:18200/chat?open_session=local_2#token=abc"), "local_2");
assert.equal(parseSessionFromUrl("https://example.com/s/remote_1"), null);
assert.equal(parseSessionFromUrl("openprogram://s/../evil"), null);
assert.equal(parseSessionFromUrl("not-a-url"), null);

assert.equal(parseOpenSessionArg(["OpenProgram", "--open-session=cli_1"]), "cli_1");
assert.equal(parseOpenSessionArg(["OpenProgram", "--open-session", "cli_2"]), "cli_2");
assert.equal(parseOpenSessionArg(["OpenProgram", "openprogram://session/url_1"]), "url_1");
assert.equal(parseOpenSessionArg(["OpenProgram", "openprogram-dev://s/url_2"]), "url_2");
assert.equal(parseOpenSessionArg(["OpenProgram", "--flag"]), null);

{
  const calls = [];
  const fakeApp = {
    setAsDefaultProtocolClient(scheme) {
      calls.push(scheme);
      return true;
    },
  };
  assert.equal(registerProtocolClient(fakeApp, { scheme: "openprogram", isPackaged: false }), false);
  assert.deepEqual(calls, []);
  assert.equal(registerProtocolClient(fakeApp, { scheme: "openprogram", isPackaged: true }), true);
  assert.deepEqual(calls, ["openprogram"]);
  assert.equal(registerProtocolClient({ setAsDefaultProtocolClient() { throw new Error("fail"); } }, { scheme: "openprogram", isPackaged: true }), false);
}

// main.js: a session opens in an App window that has a page, otherwise with the next start URL.
{
  const source = require("node:fs").readFileSync(require("node:path").join(__dirname, "..", "..", "main.js"), "utf8");
  const code = ["fullWindows", "openSessionInMainWindow"].map((name) => {
    const start = source.indexOf(`function ${name}(`);
    assert.ok(start >= 0, name);
    return source.slice(start, source.indexOf("\n}\n", start) + 3);
  }).join("\n");
  const made = [];
  const open = (windows, helpers = [], ids = ["main"]) => new Function("windows", "BrowserWindow", "OPEN_SESSION_ID", "isErrorPageUrl",
    "isSmallWindow", "app", "ensureMainWindow",
    `let pendingOpenSessionId = null;\n${code}\nopenSessionInMainWindow("s1"); return pendingOpenSessionId;`)(
    new Map(windows.map((win, index) => [ids[index] || `w${index}`, { id: ids[index] || `w${index}`, win }])),
    { getAllWindows: () => [...helpers, ...windows] }, /^s\d$/, (url) => url === "error",
    (id) => id.startsWith("window-small-"), { isReady: () => true }, () => { made.push("main"); });
  const win = (url) => ({
    sent: [], shown: false,
    isDestroyed: () => false, isMinimized: () => false, focus() {},
    show() { this.shown = true; },
    webContents: { getURL: () => url, send(...message) { this.owner.sent.push(message); } },
  });
  const make = (url) => { const made = win(url); made.webContents.owner = made; return made; };

  const loaded = make("http://127.0.0.1:18100/chat");
  assert.equal(open([loaded]), null);
  assert.deepEqual(loaded.sent, [["attention:open-session", "s1"]]);

  const smallOne = make("http://127.0.0.1:18100/chat");
  assert.deepEqual(made, []);
  assert.equal(open([smallOne], [], ["window-small-1"]), "s1", "a small window keeps its conversation");
  assert.deepEqual([smallOne.sent, made], [[], ["main"]], "the main window opens with it");

  const starting = make("");
  assert.equal(open([starting]), "s1", "a window with no page yet takes it with its start URL");
  assert.deepEqual([starting.sent, starting.shown], [[], false]);

  const overlay = make("http://127.0.0.1:18100/menu-overlay/quick-entry");
  assert.equal(open([], [overlay]), "s1");
  assert.equal(overlay.shown, false, "a hidden helper window is never shown for it");

  assert.match(source, /\n  recoverErroredWindows,\n  appWindows,\n/, "the lifecycle is told which windows are the App's");
  assert.match(source, /nativeTheme: electron\.nativeTheme,/, "the tray follows the taskbar's mode");
}

console.log("deep-link checks passed");
