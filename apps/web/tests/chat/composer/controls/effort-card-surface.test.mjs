/**
 * The open thinking-effort card is the same panel as every other composer
 * menu (model, Agent, harness): it wears POPOVER_SURFACE, and its stylesheet
 * paints no surface of its own and writes no colour literal, so it follows
 * the theme instead of a fixed warm palette.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "../../../..");
const read = (path) => readFileSync(join(root, path), "utf8");

const pill = read("components/chat/composer/controls/effort/thinking-effort-pill.tsx");
const css = read("app/styles/chat/composer/effort-pill.css");

test("the effort card wears the shared menu panel", () => {
  assert.match(pill, /import \{ POPOVER_SURFACE \} from "@\/components\/ui\/menu\/menu-styles"/);
  assert.match(pill, /className=\{`effort-card [^`]*\$\{POPOVER_SURFACE\}`\}/);
});

test("the effort card's stylesheet paints no surface of its own", () => {
  const block = css.match(/\.effort-card\.effort-card\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.ok(block, "the .effort-card rule exists");
  for (const prop of ["background", "border", "box-shadow", "color:"]) {
    assert.ok(!new RegExp(`(^|[;\\s])${prop}`).test(block), `.effort-card sets no ${prop}`);
  }
});

test("the effort stylesheet writes no colour literal", () => {
  const code = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const literals = code.match(/#[0-9a-fA-F]{3,8}\b|light-dark\(\s*#/g) ?? [];
  assert.deepEqual(literals, []);
});
