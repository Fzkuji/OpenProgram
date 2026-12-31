// Rule: the Settings tabs are a fixed data contract (ids, order, and each tab at
// /settings/<id>), and Settings home is General: /settings redirects there and
// no client code navigates to the bare /settings path.
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../../", import.meta.url));
const read = (path) => readFileSync(join(root, path), "utf8");

const list = read("components/settings/settings-tabs.ts");
// The tabs sit in labelled groups; their order down the rail is the order here.
const tabsBlock = list.match(/SETTINGS_TAB_GROUPS = \[([\s\S]*?)\n\]/)?.[1] ?? "";
assert.deepEqual(
  [...tabsBlock.matchAll(/id: "([^"]+)"/g)].map((match) => match[1]),
  ["general", "permissions", "features", "appearance", "keyboard", "providers", "usage", "harnesses", "hooks", "memory", "search", "voice",
    "machines", "shares", "browser", "channels", "import", "backup", "storage", "versions"],
  "Settings tab ids and order",
);
for (const user of ["components/settings/settings-tabs-layout.tsx", "components/command-palette.tsx"]) {
  assert.match(read(user), /`\/settings\/\$\{id\}`/, `${user} opens each tab at /settings/<id>`);
}

assert.match(read("app/(shell)/settings/page.tsx"), /redirect\("\/settings\/general"\)/);

// Desktop often skips the server redirect, so a client entry must name the tab.
const bare = /(?:push|replace|pushPath)\(\s*["']\/settings["']\s*\)|href=["']\/settings["']/;
function walk(dir) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) walk(path);
    else if (/\.tsx?$/.test(name)) assert.doesNotMatch(readFileSync(path, "utf8"), bare, `${relative(root, path)} navigates to bare /settings`);
  }
}
walk(join(root, "components"));
walk(join(root, "app"));
walk(join(root, "lib"));

console.log("settings tabs checks passed");
