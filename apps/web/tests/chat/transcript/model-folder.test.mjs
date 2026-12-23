/** The transcript model is shared with the terminal client, so it stands alone. */
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";

const folder = new URL("../../../lib/chat/transcript/model/", import.meta.url);

test("no file of the transcript model imports anything outside its folder", () => {
  const imported = readdirSync(folder).flatMap((name) =>
    [...readFileSync(new URL(name, folder), "utf8").matchAll(/^(?:import|export|\}).*?from ["'](.+?)["'];$|import\(["'](.+?)["']\)/gm)]
      .map(([, source, inline]) => `${name}: ${source ?? inline}`));
  assert.ok(imported.length > 0);
  assert.deepEqual(imported.filter((line) => !/: \.\/[^/]+\.ts$/.test(line)), []);
});
