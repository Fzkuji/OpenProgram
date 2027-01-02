import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { categoryShortcutKeys } from "../../../components/command-palette/shortcut-hints.ts";
import { computeFileColumnLayout, fileColumnWidths } from "../../../components/files/explorer/file-column-layout.ts";

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const read = (rel) => readFileSync(join(web, rel), "utf8");

test("SHELL-03: AppShell mounts CommandPalette unconditionally without startupSettled gate", () => {
  const shell = read("components/app-shell.tsx");
  assert.match(shell, /from "\.\/command-palette\/command-palette-shell"/);
  assert.doesNotMatch(shell, /startupSettled\s*\?\s*<CommandPalette\s*\/>\s*:\s*null/);
  assert.match(shell, /<CommandPalette\s*\/>/);

  const paletteShell = read("components/command-palette/command-palette-shell.tsx");
  assert.match(paletteShell, /registerShortcut\("app\.commandPalette"/);
  assert.match(paletteShell, /COMMAND_PALETTE_OPEN_EVENT/);
  assert.match(paletteShell, /dynamic\(/);
});

test("SHELL-11: CommandPalette category hint switches dynamically to Option/Alt + arrows while searching", () => {
  assert.deepEqual(categoryShortcutKeys(false, "mac"), ["←", "→"]);
  assert.deepEqual(categoryShortcutKeys(false, "linux"), ["←", "→"]);
  assert.deepEqual(categoryShortcutKeys(true, "mac"), ["⌥", "←", "→"]);
  assert.deepEqual(categoryShortcutKeys(true, "win"), ["Alt", "←", "→"]);

  const palette = read("components/command-palette.tsx");
  assert.match(palette, /categoryShortcutKeys\(search\.length > 0,\s*resolved\.platform\)/);
});

test("SHELL-04 & SHL2-06: UserMenuFooter uses Radix DropdownMenu with capped width, Docs localization, Escape focus return & rail tooltip", () => {
  const tsx = read("components/user-menu-footer.tsx");
  assert.match(tsx, /from "@\/components\/ui\/dropdown-menu"/);
  assert.match(tsx, /MENU_PANEL/);
  assert.match(tsx, /MENU_ITEM_STATES/);
  assert.match(tsx, /min-w-\[272px\] w-max max-w-\[min\(320px,calc\(100vw-16px\)\)\]/);
  assert.match(tsx, /onEscapeKeyDown/);
  assert.match(tsx, /data-rail-tip=/);
  assert.match(tsx, /text\("Docs",\s*"文档"\)/);
  assert.match(tsx, /<Radio size=\{16\}/);
});

test("SHELL-05 & SHELL-15: RightSidebar auto-collapses on narrow viewports, supports shortcut/collapse, and keeps Resources mounted", () => {
  const store = read("lib/session-store/index.ts");
  assert.match(store, /NARROW_QUERY\s*=\s*"\(max-width:\s*900px\)"/);
  assert.match(store, /!isPhoneViewport\(\)\s*&&\s*!isNarrowViewport\(\)/);

  const right = read("components/right-sidebar/right-sidebar.tsx");
  assert.match(right, /NARROW_QUERY\s*=\s*"\(max-width:\s*900px\)"/);
  assert.match(right, /onCollapse:\s*\(\)\s*=>\s*setRightDockOpen\(false\)/);
  assert.match(right, /data-tip-keys=/);
  assert.match(right, /data-rail-tip=\{text\("Resources",\s*"资源"\)\}/);
  assert.match(right, /<ActivePill layoutId="right-sidebar-nav-active"/);
  assert.match(right, /<SessionResourcesPanel sessionId=\{activitySessionId\} active=\{open && visible && view === VIEW_RESOURCES\} \/>/);

  const layout = read("app/styles/base/layout.css");
  assert.match(layout, /@media \(min-width:\s*761px\) and \(max-width:\s*900px\)\s*\{[\s\S]*?\.app \.sidebar\[data-rail-closed\]\s*\{\s*position:\s*relative;/);
});

test("SHELL-08, SHELL-09, SHELL-10, SHELL-14: concentric geometry, no wide-rail jumps, single highlight, and narrow detail hiding", () => {
  const layout = read("app/styles/base/layout.css");
  assert.match(layout, /\.app \.center-col\s*\{[\s\S]*?margin:\s*8px 0;[\s\S]*?border-radius:\s*var\(--radius-lg\);/);

  const css = read("components/sidebar/sidebar.module.css");
  assert.doesNotMatch(css, /\.wideRail/);
  assert.doesNotMatch(css, /\.detail\[data-wide-list="true"\] \.detailHead/);
  assert.doesNotMatch(css, /\.detail\[data-wide-list="true"\] \.detailBody\s*\{\s*padding-inline:/);
  assert.doesNotMatch(css, /\.toolbar:hover::before/);
  assert.match(css, /\.frame\s*\{[^}]*border-radius:\s*calc\(var\(--ui-card-radius\) \+ var\(--lane-gap\)\);/);
  assert.match(css, /--ui-card-radius:\s*calc\(var\(--radius-lg\) \+ var\(--card-pad\)\);/);
  assert.match(css, /@media \(hover: none\),\s*\(max-width:\s*760px\)/);
});

test("SHELL-16 & HIST-10: sibling refresh button, /history default nav route, 2D squares keyboard nav, overflow-only detail tip", () => {
  const nav = read("components/sidebar/sidebar-primary-nav.tsx");
  assert.match(nav, /href:\s*"\/history",\s*id:\s*"navHistory"/);
  assert.match(nav, /trailingButton\?:\s*ReactNode/);
  assert.match(nav, /<button[\s\S]*?sidebar-nav-action/);

  const squares = read("components/sidebar/sessions/project-squares.tsx");
  assert.match(squares, /ArrowDown/);
  assert.match(squares, /ArrowUp/);
  assert.match(squares, /button\[data-square\]/);

  const detail = read("components/sidebar/sessions/session-detail.tsx");
  assert.match(detail, /decodeHtmlEntities/);
  assert.match(detail, /stripPreviewMarkdown/);
  assert.match(detail, /scrollWidth > el\.clientWidth/);
});

test("SHELL-12: DetailPanel, ContextCommitTimeline localized, Refresh visible, and SessionResourcesPanel uses MotionDrawer + DelayedLoading", () => {
  const detail = read("components/right-sidebar/detail-panel.tsx");
  assert.match(detail, /text\("Status",\s*"状态"\)/);
  assert.match(detail, /text\("Parameters",\s*"参数"\)/);

  const timeline = read("components/right-sidebar/context-commit-timeline/index.tsx");
  assert.match(timeline, /useTranslation/);
  assert.match(timeline, /text\("Refresh",\s*"刷新"\)/);

  const headerCss = read("app/styles/right-dock/section-header.css");
  assert.doesNotMatch(headerCss, /\.sidebar-section-hint\s*\{[^}]*opacity:\s*0;/);

  const resPanel = read("components/session-resources/session-resources-panel.tsx");
  assert.match(resPanel, /<DelayedLoading/);
  assert.match(resPanel, /<MotionDrawer open=\{open\}>/);

  const resCss = read("components/session-resources/session-resources.module.css");
  assert.match(resCss, /\.row\s*\{[^}]*border-radius:\s*var\(--ui-list-radius\);/);
});

test("SHELL-06: computeFileColumnLayout keeps Name + Size within scroll width at 240px minWidth", () => {
  for (const width of [200, 224, 232, 240, 280, 544, 720, 960]) {
    const layout = computeFileColumnLayout(width, false);
    const total = layout.nameWidth + layout.metaWidth + 2 * fileColumnWidths.inset;
    assert.ok(total <= width, `width=${width}: total ${total} must fit within ${width}`);
    assert.ok(layout.sizeWidth >= 72 && layout.sizeWidth <= 100, `width=${width}: sizeWidth ${layout.sizeWidth} stays readable`);
  }
  assert.equal(computeFileColumnLayout(224, false).all, false);
  assert.equal(computeFileColumnLayout(720, false).all, true);
  assert.equal(computeFileColumnLayout(224, true).metaWidth, 0);
});
