// What a background call of an MCP server waits for is said in the reader's language.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const { programLastLine, programStatus, waitsForServer } = await import("../../../components/right-sidebar/running/running-format.ts");

const call = (over = {}) => ({
  id: "p", command: "docs__index {}", cwd: null, status: "running", started_at: 0, ended_at: null, pid: null, exit_code: null,
  backend_id: "mcp", truncated: false, last_line: "waiting for a sign-in to docs", ...over,
});
const zh = (_en, chinese) => chinese;

test("a call that waits for its server says so, and only such a call", () => {
  assert.deepEqual(waitsForServer(call()), { server: "docs", signIn: true });
  assert.match(programStatus(call(), null, 5, zh), /等待登录 docs/);
  assert.equal(programLastLine(call({ last_line: "waiting for a connection to docs" }), zh), "等待连接 docs");
  assert.equal(waitsForServer(call({ status: "exited", exit_code: 1 })), null);
  assert.equal(programLastLine(call({ backend_id: "local" }), zh), "waiting for a sign-in to docs", "a program's own output stays as it is");
});
