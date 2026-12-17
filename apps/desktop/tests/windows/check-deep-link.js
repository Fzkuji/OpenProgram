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

console.log("deep-link checks passed");
