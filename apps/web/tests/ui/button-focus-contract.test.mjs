// Systemic guard: buttons, triggers, toggles, tabs, switches, checkboxes,
// radios, badges and overlay close-focus must never produce unintended outer
// focus borders, rings, or stray trigger focus.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "../..");
const read = (path) => readFileSync(join(root, path), "utf8");

const NO_FOCUS_BORDER_OR_RING_FILES = [
  "components/ui/button.tsx",
  "components/ui/toggle.tsx",
  "components/ui/select.tsx",
  "components/ui/switch.tsx",
  "components/ui/checkbox.tsx",
  "components/ui/radio-group.tsx",
  "components/ui/badge.tsx",
  "components/ui/tabs.tsx",
  "components/ui/capsule.ts",
  "components/ui/field.tsx",
  "components/chats/chats-page.tsx",
  "components/files/tree/file-tree-columns.tsx",
];

test("UI button/trigger/toggle/tab/switch/checkbox/radio/badge primitives have no focus-visible border or ring classes", () => {
  for (const file of NO_FOCUS_BORDER_OR_RING_FILES) {
    const src = read(file);
    assert.doesNotMatch(
      src,
      /\bfocus-visible:(?:border-(?!transparent\b)\S+|ring-(?!0\b)\S+|outline(?!-none|-hidden)\b)/,
      `${file} must not attach unintended focus-visible border/ring/outline classes`,
    );
  }
});

test("Radix overlay content primitives prevent stray trigger focus on close by default", () => {
  for (const file of [
    "components/ui/dropdown-menu.tsx",
    "components/ui/popover.tsx",
    "components/ui/context-menu.tsx",
    "components/ui/select.tsx",
  ]) {
    const src = read(file);
    assert.match(
      src,
      /onCloseAutoFocus=\{\(event\)\s*=>\s*\{[\s\S]*?if\s*\(onCloseAutoFocus\)[\s\S]*?event\.preventDefault\(\)/,
      `${file} must default onCloseAutoFocus to event.preventDefault() while honoring caller overrides`,
    );
  }
});

test("focus.css suppresses unintended focus rings/outlines on all button-like controls while keeping text input focus border", () => {
  const css = read("app/styles/base/focus.css");
  for (const selector of [
    'button:focus:not([role="tab"])',
    '[role="button"]:focus',
    'button[role="tab"]:not([data-tab-id]):focus',
    '[data-slot="tabs-trigger"]:focus',
    '[role="combobox"]:focus',
    '[role="switch"]:focus',
    '[role="checkbox"]:focus',
    '[role="radio"]:focus',
    'a[data-slot="button"]:focus',
    'a[data-slot="badge"]:focus',
    'a.ui-list-item:focus',
    'summary:focus',
  ]) {
    assert.ok(css.includes(selector), `focus.css must cover ${selector}`);
  }
  assert.match(css, /border-color:\s*var\(--accent-blue\);/, "text inputs keep their designed focus border");
});
