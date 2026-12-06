import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "../..");
const menuSource = readFileSync(
  join(root, "components/chat/top-bar/menus/agent-config-menu.tsx"),
  "utf8",
);

test("Agent picker pins errors and running-turn hint above the scrollable list", () => {
  assert.match(menuSource, /state\.runningTasks\?\.\[sessionId\]/);

  const errorIndex = menuSource.indexOf("{error ? (");
  const runningIndex = menuSource.indexOf(") : running ? (");
  const scrollIndex = menuSource.indexOf("overflow-y-auto");
  const chatMapIndex = menuSource.indexOf("{chatAgents.map(row)}");
  const manageIndex = menuSource.indexOf('navigate("/agents")');

  assert.notEqual(errorIndex, -1);
  assert.notEqual(runningIndex, -1);
  assert.notEqual(scrollIndex, -1);
  assert.notEqual(chatMapIndex, -1);
  assert.notEqual(manageIndex, -1);

  assert.ok(errorIndex < runningIndex && runningIndex < scrollIndex && scrollIndex < chatMapIndex);
  assert.ok(chatMapIndex < manageIndex);
  assert.match(menuSource, /disabled=\{disabled\}/);
  assert.match(menuSource, /const disabled = running && agent\.id !== currentId/);
});

test("Agent switcher chip is disabled and dimmed while a turn is running", () => {
  assert.match(menuSource, /if \(next && running\) return;/);
  assert.match(menuSource, /useEffect\(\(\) => \{\s*if \(running\) setOpen\(false\);\s*\}, \[running\]\);/);
  assert.match(menuSource, /detail=\{running\s*\?\s*text\(/);
  assert.match(menuSource, /disabled=\{running\}/);
  assert.match(menuSource, /aria-disabled=\{running \|\| undefined\}/);
  assert.match(menuSource, /running && "opacity-50 disabled:pointer-events-auto disabled:cursor-not-allowed"/);
});

test("phone composer disables OpenProgram Agent row while a turn is running", () => {
  const phoneSource = readFileSync(
    join(root, "components/chat/composer/controls/phone-composer-bar.tsx"),
    "utf8",
  );
  const blockStart = phoneSource.indexOf("{harness.harness ? null : (\n          <PickRow");
  assert.notEqual(blockStart, -1);
  assert.match(phoneSource.slice(blockStart, blockStart + 250), /disabled=\{agent\.running\}/);
});
