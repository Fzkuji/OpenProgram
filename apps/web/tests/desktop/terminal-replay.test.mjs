import assert from "node:assert/strict";
import { test } from "node:test";

import { replayTerminalHistory } from "../../lib/desktop/terminal-replay.ts";

function view() {
  const steps = [];
  return { steps, rows: 40,
    resize: (cols, rows) => steps.push(["resize", cols, rows]),
    write: (data, done) => { steps.push(["write", data]); setTimeout(done, 0); } };
}
const runs = [
  { text: "one", cols: 80, rows: 24, ended_at: 1 },
  { text: "two", cols: 100, rows: 30, ended_at: 2 },
];

test("each run is written at its own size, with the line that its program ended, then the view fits again", async () => {
  const terminal = view();
  await replayTerminalHistory(terminal, { platform: "darwin", runs }, () => terminal.steps.push(["fit"]), "ended");
  assert.deepEqual(terminal.steps.map(([kind, a]) => kind === "write" ? a.includes("[ended]") ? "notice" : a : kind),
    ["resize", "one", "notice", "resize", "two", "notice", "fit"]);
  const notice = terminal.steps[2][1];
  assert.ok(notice.includes("\x1b[?25h") && notice.includes("\x1b[!p"), "the old program's modes are undone");
});

test("on Windows the text moves into the scrollback, where the new pseudoconsole does not clear it", async () => {
  const terminal = view();
  await replayTerminalHistory(terminal, { platform: "win32", runs }, () => {}, "ended");
  const last = terminal.steps.at(-1)[1];
  assert.equal(last, `${"\r\n".repeat(40)}\x1b[H`);
  assert.equal(terminal.steps.filter(([, data]) => typeof data === "string" && data.startsWith("\r\n")).length, 2);
});
