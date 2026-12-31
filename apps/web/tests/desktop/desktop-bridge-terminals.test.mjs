import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader({
  stubs: { "@/lib/net/ws/ws-events": "" },
  replace: { "/lib/desktop/terminal-resources.ts": [
    "export const installTerminalResourceBridge = () => {};",
    "export const useTerminalResources = { getState: () => ({ rows: globalThis.__terminalRows ?? {} }) };",
  ].join("\n") },
});

const { workbenchTerminalId, workbenchTerminalPrefix } = await import("@/lib/workbench/live-cards");
const { desktopTerminalId, destroyStaleTerminals } = await import("@/lib/desktop/bridge/bridge-terminals");

function bridge() {
  const stopped = [];
  return { stopped, windowId: "w7", terminal: { stop: (id) => stopped.push(id) } };
}

test("a terminal id is scoped to the window and the preset", () => {
  assert.equal(desktopTerminalId({ windowId: "w7" }, "shell"), "terminal:w7:shell");
  assert.equal(desktopTerminalId({ windowId: "w7" }, "claude"), "terminal:w7:claude");
});

test("a preset whose built-in tab is open keeps its process", () => {
  const b = bridge();
  destroyStaleTerminals(b, [
    { kind: "builtin", page: "terminal" },
    { kind: "builtin", page: "claude" },
  ]);
  assert.deepEqual(b.stopped, []);
});

test("a preset whose built-in tab was closed has its process stopped", () => {
  const b = bridge();
  destroyStaleTerminals(b, [{ kind: "builtin", page: "terminal" }, { kind: "session", page: "claude" }]);
  assert.deepEqual(b.stopped, ["terminal:w7:claude"]);
  const all = bridge();
  destroyStaleTerminals(all, []);
  assert.deepEqual(all.stopped, ["terminal:w7:shell", "terminal:w7:claude"]);
});

test("closing a further shell tab ends its own terminal and drops its text", () => {
  const b = bridge(), forgotten = [];
  b.terminal.forget = (id) => forgotten.push(id);
  const first = { kind: "builtin", page: "terminal" }, claude = { kind: "builtin", page: "claude" };
  const further = { kind: "builtin", page: "terminal", terminalTab: "a1" };
  assert.equal(desktopTerminalId(b, "shell", "a1"), "terminal:w7:shell:a1");
  destroyStaleTerminals(b, [first, claude, further]);
  assert.deepEqual(b.stopped, []);
  destroyStaleTerminals(b, [first, claude]);
  destroyStaleTerminals(b, [first, claude]);
  assert.deepEqual(b.stopped, ["terminal:w7:shell:a1"]);
  assert.deepEqual(forgotten, ["terminal:w7:shell:a1"]);
  destroyStaleTerminals(b, [claude, further]);
  assert.equal(b.stopped.at(-1), "terminal:w7:shell", "a further tab does not keep the first terminal");
});

test("a board's terminals run while its tab is open or a terminal tab shows them, and end after that", () => {
  const b = bridge();
  const builtins = [{ kind: "builtin", page: "terminal" }, { kind: "builtin", page: "claude" }];
  const board = { kind: "file", projectId: "p1", path: "plan.canvas" };
  const prefix = workbenchTerminalPrefix("w7", "p1", "plan.canvas");
  const [one, two, over] = ["n1", "n2", "n3"].map((node) => workbenchTerminalId(prefix, node));
  const elsewhere = workbenchTerminalId(workbenchTerminalPrefix("w7", "p1", "other.canvas"), "n1");
  globalThis.__terminalRows = Object.fromEntries([[one, "running"], [two, "running"], [over, "exited"], [elsewhere, "running"]]
    .map(([id, status]) => [id, { terminal_id: id, status }]));
  destroyStaleTerminals(bridge(), builtins);
  destroyStaleTerminals(b, [...builtins, board]);
  destroyStaleTerminals(b, [...builtins, { kind: "web", pageHistory: { entries: [board, { kind: "web" }] } }]);
  assert.deepEqual(b.stopped, [], "drawn or not, an open board keeps its terminals");
  const shown = { kind: "builtin", page: "terminal", terminalId: two };
  destroyStaleTerminals(b, [...builtins, shown]);
  assert.deepEqual(b.stopped, [one]);
  globalThis.__terminalRows[one].status = "closed";
  destroyStaleTerminals(b, builtins);
  assert.deepEqual(b.stopped, [one, two]);
  globalThis.__terminalRows = {};
});

test("a shell without terminal support is left alone", () => {
  assert.doesNotThrow(() => destroyStaleTerminals({ windowId: "w7" }, []));
});
