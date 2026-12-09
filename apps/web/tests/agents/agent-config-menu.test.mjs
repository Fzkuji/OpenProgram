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

test("Agent logo stays full-color during chat while menu items block switching during running turns or across modes", () => {
  assert.doesNotMatch(menuSource, /disabled=\{running\}/);
  assert.doesNotMatch(menuSource, /aria-disabled/);
  assert.doesNotMatch(menuSource, /opacity-50/);
  assert.doesNotMatch(menuSource, /if \(next && running\) return;/);

  assert.match(menuSource, /state\.runningTasks\?\.\[sessionId\]/);
  const errorIndex = menuSource.indexOf("{error ? (");
  const runningBannerIndex = menuSource.indexOf("runningHint}</div>");
  const scrollIndex = menuSource.indexOf("overflow-y-auto");
  const chatMapIndex = menuSource.indexOf("{chatAgents.map(row)}");
  const manageIndex = menuSource.indexOf('navigate("/agents")');

  assert.notEqual(errorIndex, -1);
  assert.notEqual(runningBannerIndex, -1);
  assert.notEqual(scrollIndex, -1);
  assert.notEqual(chatMapIndex, -1);
  assert.notEqual(manageIndex, -1);

  assert.ok(errorIndex < runningBannerIndex && runningBannerIndex < scrollIndex && scrollIndex < chatMapIndex);
  assert.ok(chatMapIndex < manageIndex);
  assert.match(menuSource, /disabled=\{disabled\}/);
  assert.match(menuSource, /const disabled = \(running && agent\.id !== currentId\) \|\| crossMode;/);
  assert.match(menuSource, /const isCrossMode = \(agent: Agent\) => isExisting && Boolean\(agent\.always_on\?\.enabled\) !== alwaysOn;/);
});

test("phone composer keeps Agent row enabled during chat and marks running or cross-mode options disabled", () => {
  const phoneSource = readFileSync(
    join(root, "components/chat/composer/controls/phone-composer-bar.tsx"),
    "utf8",
  );
  const blockStart = phoneSource.indexOf("{harness.harness ? null : (\n          <PickRow");
  assert.notEqual(blockStart, -1);
  const block = phoneSource.slice(blockStart, blockStart + 520);
  assert.doesNotMatch(block, /disabled=\{agent\.running\}/);
  assert.match(block, /disabled: \(agent\.running && a\.id !== agent\.currentId\) \|\| agent\.isCrossMode\(a\)/);
});
