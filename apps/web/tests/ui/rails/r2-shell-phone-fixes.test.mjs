// Focused Round 2 Wave 2 regression tests for Domain R2-04 (SHL2-01..SHL2-17).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseHTML } from "linkedom";
import { installLoader } from "../../_support/load.mjs";

installLoader();

const { window } = parseHTML("<!doctype html><html><body></body></html>");
const saved = new Map();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
window.localStorage = {
  getItem: (key) => saved.get(key) ?? null,
  setItem: (key, value) => saved.set(key, value),
  removeItem: (key) => saved.delete(key),
};
globalThis.requestAnimationFrame = (callback) => setTimeout(() => callback(0), 0);
window.requestAnimationFrame = globalThis.requestAnimationFrame;
window.cancelAnimationFrame = clearTimeout;
window.setTimeout = setTimeout;
window.clearTimeout = clearTimeout;

const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { computeRailLimits, minCenterWidthFor, useResizableRail } = await import(
  "../../../components/layout/use-resizable-rail.ts"
);
const { useChatDrag } = await import("../../../components/sidebar/sessions/use-chat-drag.ts");
const { useProjectDrag } = await import("../../../components/sidebar/sessions/use-project-drag.ts");

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const read = (rel) => readFileSync(join(web, rel), "utf8");

test.beforeEach(() => saved.clear());

test("SHL2-01: dual wide rails preserve MIN_CENTER_WIDTH (420px >=1200, 360px <1200) without mutating stored widths", async () => {
  assert.equal(minCenterWidthFor(1440), 420);
  assert.equal(minCenterWidthFor(1200), 420);
  assert.equal(minCenterWidthFor(1199), 360);
  assert.equal(minCenterWidthFor(1000), 360);

  // Pure calculation at 1440x900 with 864px left + 792px right (previously 1656px -> 0px center + 216px overflow).
  const leftSpec = { open: true, width: 864, minWidth: 200, maxWidth: 1200, maxWindowShare: 0.6 };
  const rightSpec = { open: true, width: 792, minWidth: 240, maxWidth: 800, maxWindowShare: 0.55 };
  const leftRes = computeRailLimits(leftSpec, rightSpec, 1440);
  const rightRes = computeRailLimits(rightSpec, leftSpec, 1440);
  assert.ok(leftRes.shownWidth >= 200 && rightRes.shownWidth >= 240);
  assert.ok(1440 - leftRes.shownWidth - rightRes.shownWidth >= 420, `center left=${1440 - leftRes.shownWidth - rightRes.shownWidth}`);

  // Compact desktop (<1200px) reserves at least 360px center.
  const leftCompact = computeRailLimits(leftSpec, rightSpec, 1000);
  const rightCompact = computeRailLimits(rightSpec, leftSpec, 1000);
  assert.ok(1000 - leftCompact.shownWidth - rightCompact.shownWidth >= 360);

  // Live React coordination between mounted left & right rails at 1440px.
  saved.set("left-k", "864");
  saved.set("right-k", "792");
  window.innerWidth = 1440;
  const listeners = new Set();
  const origAdd = window.addEventListener;
  const origRem = window.removeEventListener;
  window.addEventListener = (name, cb) => {
    if (name === "resize") listeners.add(cb);
    else origAdd.call(window, name, cb);
  };
  window.removeEventListener = (name, cb) => {
    if (name === "resize") listeners.delete(cb);
    else origRem.call(window, name, cb);
  };

  let leftRail;
  let rightRail;
  function DualHost() {
    leftRail = useResizableRail({
      open: true,
      minWidth: 200,
      maxWidth: 1200,
      defaultWidth: 288,
      direction: 1,
      railId: "left",
      storageKey: "left-k",
      maxWindowShare: 0.6,
    });
    rightRail = useResizableRail({
      open: true,
      minWidth: 240,
      maxWidth: 800,
      defaultWidth: 288,
      direction: -1,
      railId: "right",
      storageKey: "right-k",
      maxWindowShare: 0.55,
    });
    return null;
  }

  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(DualHost)));
    const leftW = parseInt(leftRail.style.width, 10);
    const rightW = parseInt(rightRail.style.width, 10);
    assert.ok(leftW + rightW <= 1440 - 420, `combined width ${leftW + rightW} must leave >= 420px center`);
    assert.equal(saved.get("left-k"), "864", "stored left preference preserved");
    assert.equal(saved.get("right-k"), "792", "stored right preference preserved");

    // Widening to ultrawide restores stored widths cleanly.
    window.innerWidth = 2200;
    await act(async () => {
      for (const fn of listeners) fn();
    });
    assert.equal(leftRail.style.width, "864px");
    assert.equal(rightRail.style.width, "792px");
  } finally {
    await act(async () => root.unmount());
    window.addEventListener = origAdd;
    window.removeEventListener = origRem;
  }

  const layout = read("app/styles/base/layout.css");
  assert.match(layout, /@media \(min-width:\s*901px\)[\s\S]*?\.app \.center-col\s*\{[^}]*min-width:\s*min\(360px,\s*100%\);/);
});

test("SHL2-02: tablet floating rails (<=900px) clamp to windowWidth - 62 and enforce max-width + active z-index in CSS", () => {
  const leftTablet = computeRailLimits(
    { open: true, width: 864, minWidth: 200, maxWidth: 1200, maxWindowShare: 0.6 },
    null,
    768,
  );
  assert.equal(leftTablet.limit, 706);
  assert.equal(leftTablet.shownWidth, 706);

  const rightTablet = computeRailLimits(
    { open: true, width: 792, minWidth: 240, maxWidth: 800, maxWindowShare: 0.55 },
    null,
    768,
  );
  assert.equal(rightTablet.limit, 706);
  assert.equal(rightTablet.shownWidth, 706);

  const layout = read("app/styles/base/layout.css");
  assert.match(
    layout,
    /@media \(min-width:\s*761px\) and \(max-width:\s*900px\)[\s\S]*?max-width:\s*calc\(100vw - var\(--rail-collapsed-w\)\);[\s\S]*?z-index:\s*calc\(var\(--z-drawer\) \+ 1\);/,
  );
});

test("SHL2-04: useChatDrag and useProjectDrag omit idle touchAction: none and ignore touch pointerDown", async () => {
  let chatDrag;
  let projDrag;
  function DragHost() {
    chatDrag = useChatDrag(true, true, () => {});
    projDrag = useProjectDrag(true, () => {});
    return null;
  }
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(DragHost)));
    const row = chatDrag.rowProps("s1", "p1");
    assert.equal(row.style?.touchAction, undefined, "resting chat row must not block vertical touch scroll");
    const hdr = projDrag.headerProps("p1");
    assert.equal(hdr.style?.touchAction, undefined, "resting project header must not block vertical touch scroll");

    let captured = false;
    const touchEvent = {
      isPrimary: true,
      button: 0,
      pointerType: "touch",
      pointerId: 1,
      clientX: 10,
      clientY: 20,
      target: { closest: () => null },
      currentTarget: {
        closest: () => null,
        setPointerCapture: () => { captured = true; },
      },
    };
    row.onPointerDown(touchEvent);
    hdr.onPointerDown(touchEvent);
    assert.equal(captured, false, "touch pointers must not initiate drag capture");
  } finally {
    await act(async () => root.unmount());
  }
});

test("SHL2-03, 05, 07, 08, 10, 12, 14, 15, 16, 17 structural contracts", () => {
  // SHL2-03: CommandPalette mobile tabs, aligned counts, and stripped markdown preview.
  const palette = read("components/command-palette.tsx");
  assert.match(palette, /stripPreviewMarkdown\(decodeHtmlEntities\(/);
  assert.match(palette, /Showing \$\{visibleCount\} of \$\{totalCount\}/);
  assert.match(palette, /overflow-x-auto/);
  assert.match(palette, /whitespace-nowrap/);

  // SHL2-05: ArchiveStaleDialog uses ToggleGroup segmented + text-destructive; AddResourceMenu uses --destructive.
  const archive = read("components/sidebar/sessions/archive-stale-dialog.tsx");
  assert.match(archive, /ToggleGroup[\s\S]*variant="segmented"/);
  assert.doesNotMatch(archive, /border-border-active|text-status-error/);
  assert.match(archive, /text-destructive/);
  const addResCss = read("components/session-resources/add-resource-menu.module.css");
  assert.doesNotMatch(addResCss, /--status-error/);
  assert.match(addResCss, /var\(--destructive\)/);

  // SHL2-07: Debugger localization, error inside body before DialogFooter, and button hierarchy.
  const dialogs = read("components/right-sidebar/debugger/execution-dialogs.tsx");
  const errorIdx = dialogs.indexOf("{draftError &&");
  const footerIdx = dialogs.lastIndexOf("<DialogFooter>");
  assert.ok(errorIdx > 0 && footerIdx > errorIdx, "draftError must render before DialogFooter");
  assert.match(dialogs, /variant="elevated" onClick=\{\(\) => onOpenChange\(false\)\}/);
  assert.match(dialogs, /variant="default"\s+action="steer"/);
  const waits = read("components/right-sidebar/debugger/execution-wait-forms.tsx");
  assert.match(waits, /variant="default"[\s\S]*?text\("Answer",\s*"答复"\)/);
  assert.match(waits, /variant="elevated"[\s\S]*?text\("Decline",\s*"拒绝"\)/);
  const tech = read("components/right-sidebar/debugger/execution-technical-details.tsx");
  assert.match(tech, /text\("Checkpoint inspector",\s*"检查点检查器"\)/);
  assert.match(tech, /text\("Resource wait",\s*"资源等待"\)/);

  // SHL2-08 & SHL2-12: RecentsFilter cascade gap, project-mode status guard, data-tip, MenuRow.
  const filter = read("components/sidebar/sessions/recents-filter.tsx");
  assert.match(filter, /cn\(rowCls,\s*"gap-3"\)/);
  assert.match(filter, /max-w-\[160px\] truncate text-text-muted/);
  assert.match(filter, /view\.groupBy !== "project" && view\.status !== DEFAULT_RECENTS_VIEW\.status/);
  assert.match(filter, /data-tip=\{t\("sidebar\.filter"\)\}/);
  assert.doesNotMatch(filter, /title=\{t\("sidebar\.filter"\)\}/);
  assert.match(filter, /<MenuRow glyph="archive"/);

  // SHL2-09, SHL2-10, SHL2-14, SHL2-16: PhoneApp fixes.
  const phoneHome = read("components/phone/phone-home.tsx");
  assert.match(phoneHome, /stripPreviewMarkdown\(decodeHtmlEntities\(/);
  assert.match(phoneHome, /<DelayedLoading/);
  const phoneApp = read("components/phone/phone-app.tsx");
  assert.match(phoneApp, /data-phone-settings-index/);
  const phoneCss = read("app/styles/base/phone-app.css");
  assert.match(phoneCss, /\.phone-route-body\[data-phone-settings-index\]\s*\{[^}]*overflow-y:\s*auto;/);
  assert.match(phoneCss, /border-radius:\s*calc\(var\(--radius-xl\) \+ 2px\);/);
  assert.match(phoneCss, /--f7-theme-color:\s*#3e88f7;/);
  assert.match(phoneCss, /backdrop-filter:\s*blur\(16px\);/);
  const switcher = read("components/phone/phone-computer-switcher.tsx");
  assert.doesNotMatch(switcher, /role="img"/);

  // SHL2-15: RightSidebar orphan view fallback, timeline concentricity, agent-chart delimiter & focus ring.
  const rightSidebar = read("components/right-sidebar/right-sidebar.tsx");
  // The simple view leaves Activity out in the same expression.
  assert.match(rightSidebar, /const view = \(isNodeView && !nodeSelected\) .+ \? VIEW_FILES : storedView/);
  const timelineCss = read("components/right-sidebar/context-commit-timeline/styles.module.css");
  assert.match(timelineCss, /\.popout\s*\{[^}]*padding:\s*4px;/);
  assert.match(timelineCss, /\.item\s*\{[^}]*border-radius:\s*var\(--radius-md\);/);
  const chartCss = read("components/right-sidebar/running/agent-chart/agent-chart.module.css");
  assert.match(chartCss, /\.ch \.crumb:not\(:empty\)::before/);
  assert.match(chartCss, /\.block:focus-visible\s*\{\s*outline:\s*1\.5px solid var\(--focus-ring\);/);

  // SHL2-17: UpdateBadge localization + wide sidebar Abilities context-menu refresh.
  const badge = read("components/sidebar/update-badge.tsx");
  assert.match(badge, /text\("Update available",\s*"有可用更新"\)/);
  assert.match(badge, /text\("Ready to update",\s*"更新已就绪"\)/);
  const primaryNav = read("components/sidebar/sidebar-primary-nav.tsx");
  assert.match(primaryNav, /<ContextMenu>/);
});
