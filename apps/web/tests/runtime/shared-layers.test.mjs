/**
 * What the root layout or the app shell holds is in one file, whichever pages
 * use it too; an overlay window, which has no shell, keeps its own copy and
 * never loads the shell's (scripts/runtime/shared-layers.mjs).
 */
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, test } from "node:test";

const require = createRequire(import.meta.url);
const { webpack } = require("next/dist/compiled/webpack/webpack");
const { SHELL_CHUNK, sharedLayers } = await import("../../scripts/runtime/shared-layers.mjs");

const root = realpathSync(mkdtempSync(join(tmpdir(), "layers-")));
after(() => rmSync(root, { recursive: true, force: true }));

const sources = {
  // Each module names itself, so a file shows which modules it carries.
  "words.js": 'export const words = "MODULE-words";',
  "store.js": 'export const store = "MODULE-store";',
  // Past the pages' own floor of 8 KB, short of webpack's 60 KB.
  "form.js": `export const form = "MODULE-form"; export const fields = ${JSON.stringify("x".repeat(12 * 1024))};`,
  "runtime.js": 'console.log("MODULE-runtime");',
  "app/layout.js": 'import { words } from "../words.js"; console.log(words);',
  "app/(shell)/layout.js": `import(/* webpackChunkName: "${SHELL_CHUNK}" */ "../../shell.js");`,
  "shell.js": 'import { words } from "./words.js"; import { store } from "./store.js"; console.log(words, store);',
  "app/(shell)/a/page.js": 'import { store } from "../../../store.js"; import { form } from "../../../form.js"; console.log(store, form);',
  "app/(shell)/b/page.js": 'import { store } from "../../../store.js"; import { form } from "../../../form.js"; console.log(store, form);',
  "app/menu-overlay/menu/page.js": 'import { words } from "../../../words.js"; import { store } from "../../../store.js"; console.log(words, store);',
};
for (const [name, text] of Object.entries(sources)) {
  mkdirSync(dirname(join(root, name)), { recursive: true });
  writeFileSync(join(root, name), text);
}

/** Entered as Next enters the app router: every route after its runtime entry. */
const routes = ["app/layout", "app/(shell)/layout", "app/(shell)/a/page", "app/(shell)/b/page", "app/menu-overlay/menu/page"];
const stats = await new Promise((resolve, reject) => {
  webpack({
    mode: "production",
    context: root,
    entry: Object.fromEntries([["main-app", "./runtime.js"], ...routes.map((name) => [name, { import: `./${name}.js`, dependOn: "main-app" }])]),
    output: { path: join(root, "built"), filename: "[name].js", chunkFilename: "[name].js" },
    optimization: {
      minimize: false,
      concatenateModules: false,
      runtimeChunk: { name: "webpack" },
      // Next's own floor, which kept small shared sets of modules in every user.
      splitChunks: { chunks: "all", minSize: 60 * 1024, cacheGroups: sharedLayers(700 * 1024) },
    },
  }, (error, result) => (error || result.hasErrors() ? reject(error ?? new Error(result.toString("errors-only"))) : resolve(result)));
});
const files = Object.fromEntries(readdirSync(join(root, "built"), { recursive: true })
  .filter((name) => name.endsWith(".js"))
  .map((name) => [name, readFileSync(join(root, "built", name), "utf8")]));
const holding = (module) => Object.keys(files).filter((name) => files[name].includes(`"MODULE-${module}"`)).sort();
const loads = (route) => stats.toJson({ all: false, entrypoints: true, chunkGroupChildren: false }).entrypoints[route].assets.map((asset) => asset.name);

test("a module of the root layout is in one file that every window loads", () => {
  assert.deepEqual(holding("words"), ["everywhere.js"]);
  for (const route of ["app/layout", "app/menu-overlay/menu/page"]) assert.ok(loads(route).includes("everywhere.js"), route);
});

test("a module of the shell is in one file that the shell and its pages share", () => {
  assert.deepEqual(holding("store").filter((name) => !name.startsWith("app/menu-overlay/")), ["shell-shared.js"]);
  for (const route of ["app/(shell)/a/page", "app/(shell)/b/page"]) assert.ok(loads(route).includes("shell-shared.js"), route);
});

test("an overlay window keeps its own copy and loads nothing of the shell", () => {
  assert.deepEqual(holding("store").filter((name) => name.startsWith("app/menu-overlay/")), ["app/menu-overlay/menu/page.js"]);
  assert.ok(!loads("app/menu-overlay/menu/page").some((name) => name.startsWith("shell-shared") || name.startsWith(SHELL_CHUNK)));
});

test("what pages share without the shell is cut out once, below webpack's own floor", () => {
  assert.equal(holding("form").length, 1);
  assert.ok(!holding("form")[0].startsWith("app/"), holding("form")[0]);
});
