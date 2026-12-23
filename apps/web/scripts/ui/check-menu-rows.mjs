// Rule: every action menu builds its rows from the shared MenuRow (or
// MenuOptionContent for two-line rows) and shows keys only as MenuKey badges
// (the notation itself is tested in tests/ui/popups/menu-keys.test.mjs); the
// desktop overlay rows keep the same slots in the same order; every tab-menu
// row has its icon; and browser menus are owned by a per-pane id, never by the
// URL-bearing tab id.
//
// Files are auto-discovered across apps/web/components/** and apps/web/app/**
// (excluding components/ui/** and tests) so any new DropdownMenuItem,
// ContextMenuItem, DropdownMenuSubTrigger, ContextMenuSubTrigger, or
// MENU_ITEM_STATES usage is audited automatically without maintaining a manual
// allowlist.
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../../", import.meta.url));
const read = (path, baseDir = root) => readFileSync(join(baseDir, path), "utf8");

export const MENU_SURFACE_RE =
  /<(?:Dropdown|Context)Menu(?:Item|SubTrigger)\b|\bMENU_ITEM_STATES\b|<MenuRow\b/;

/**
 * Narrow, explicitly documented exemptions for specialized composer pickers
 * whose row structure goes beyond MenuRow's standard slot contract. These
 * files are still audited against SHORTCUT and hardcoded Mac ⌘ rules.
 */
export const CUSTOM_MENU_ROW_FILES = new Map([
  [
    "components/chat/composer/controls/menu-pieces.tsx",
    "Defines PlusMenuRow (hover-driven animated icon ref cloning + green active status dot); audited by scripts/chat/check-composer-options-menu.mjs.",
  ],
  [
    "components/chat/top-bar/menus/channel-menu.tsx",
    "Composer channel picker renders inline MENU_TAG alias clusters beside account names and fit=\"fill\" icons with MenuCheck + CHECK_SLOT_PAD.",
  ],
]);

function* walkSources(baseDir, dir) {
  for (const name of readdirSync(join(baseDir, dir))) {
    if (name === "node_modules" || name.startsWith(".")) continue;
    const rel = `${dir}/${name}`;
    const full = join(baseDir, rel);
    if (statSync(full).isDirectory()) {
      if (rel === "components/ui" || rel.endsWith("/__tests__")) continue;
      yield* walkSources(baseDir, rel);
    } else if (
      (extname(name) === ".tsx" || extname(name) === ".ts") &&
      !name.endsWith(".d.ts") &&
      !name.includes(".test.")
    ) {
      yield rel;
    }
  }
}

export function discoverMenuFiles(baseDir = root) {
  const found = [];
  for (const dir of ["components", "app"]) {
    for (const rel of walkSources(baseDir, dir)) {
      const source = read(rel, baseDir);
      if (MENU_SURFACE_RE.test(source)) found.push(rel);
    }
  }
  return found.sort();
}

export function auditMenuRowSource(relPath, source, customFiles = CUSTOM_MENU_ROW_FILES) {
  const problems = [];
  if (!customFiles.has(relPath) && !/<(?:MenuRow|MenuOptionContent)\b/.test(source)) {
    problems.push(`${relPath} builds its menu rows without MenuRow (or MenuOptionContent)`);
  }
  if (/className=\{SHORTCUT\}/.test(source)) {
    problems.push(`${relPath} shows keys via className={SHORTCUT}; use MenuKey badges`);
  }
  if (/["'>]⌘[A-Z,]/.test(source)) {
    problems.push(`${relPath} writes ⌘ by hand; formatMenuKeys picks the system notation`);
  }
  return problems;
}

export function runMenuRowsCheck(baseDir = root) {
  const discovered = discoverMenuFiles(baseDir);
  assert.ok(
    discovered.length >= 35,
    `expected at least 35 auto-discovered menu files, found ${discovered.length}`,
  );

  const discoveredSet = new Set(discovered);
  for (const exempted of CUSTOM_MENU_ROW_FILES.keys()) {
    assert.ok(
      discoveredSet.has(exempted),
      `stale CUSTOM_MENU_ROW_FILES entry ${exempted} no longer renders menu items`,
    );
  }

  const problems = [];
  for (const path of discovered) {
    problems.push(...auditMenuRowSource(path, read(path, baseDir)));
  }
  assert.deepEqual(
    problems,
    [],
    `Menu row contract violations:\n${problems.join("\n")}`,
  );

  // Desktop overlay rows carry the same glyph and key fields and draw them in
  // the same order; a check is never in the icon slot.
  const bridge = read("lib/desktop/desktop-bridge-types.ts", baseDir);
  assert.match(bridge, /glyph\?: MenuGlyph;/);
  assert.match(bridge, /keys\?: MenuKeys(?:\s*\|\s*string)?;/);
  const overlay = read("app/menu-overlay/context-menu/page.tsx", baseDir);
  assert.match(overlay, /if \(isMenuGlyph\(item\.glyph\)\) return <MenuIcon glyph=\{item\.glyph\} \/>;/);
  assert.equal(overlay.match(/<ItemKeys item=\{item\} \/>\s*<ItemCheck item=\{item\} \/>/g)?.length, 2, "flat and nested rows end with key then check");

  // Every tab menu row has its icon.
  const tabMenu = read("components/center-tabs/tab-actions/use-tab-menu.ts", baseDir);
  assert.equal(tabMenu.match(/glyph: "/g)?.length, 8, "every tab menu row has its icon");

  // Browser menus are owned by a per-pane useId(), never by the tab id: a web
  // tab id carries the page URL, and overlay action ids travel to the desktop
  // shell and back.
  for (const path of ["components/center-tabs/browser/browser-home-page.tsx", "components/center-tabs/browser/web-tab-pane.tsx"]) {
    assert.match(read(path, baseDir), /const menuOwnerId = useId\(\)/, `${path} owns its menus by a per-pane id`);
  }
  for (const path of [
    "components/center-tabs/browser/browser-home-page.tsx",
    "components/center-tabs/browser/pane/desktop-web-tab-pane.tsx",
    "components/center-tabs/browser/pane/iframe-web-tab-pane.tsx",
  ]) {
    const owners = [...read(path, baseDir).matchAll(/<(?:BrowserMenu|BookmarkBar)\b[^>]*?ownerId=\{([^}]+)\}/g)].map((match) => match[1]);
    assert.deepEqual(owners, ["menuOwnerId", "menuOwnerId"], `${path} passes menuOwnerId to its BrowserMenu and BookmarkBar`);
  }

  return discovered;
}

const isDirectRun = Boolean(process.argv[1]) && resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isDirectRun) {
  const discovered = runMenuRowsCheck(root);
  console.log(`menu rows: ok (${discovered.length} files audited)`);
}
