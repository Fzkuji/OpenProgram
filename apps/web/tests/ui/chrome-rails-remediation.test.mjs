// Wave 1 Chrome & Rails remediation tests:
// 1. SecondaryRail: single <ActivePill> per rail (SET-03 / CC-05) and expanded
//    trailing-slot non-clipping geometry (HIST-03 / CC-08).
// 2. ManagePage & Capsule: mobile tab icon hiding, horizontal scroll centering
//    on the real scrollable ancestor, ManageSubnav scroller + dynamic edge fade,
//    flex-column body centering, and unified .headerSearch width (ABIL-02,
//    TASK-03, TASK-16, TASK-18, TASK-21, HIST-17).
// 3. SettingsPage & SettingsRow: low-specificity :where() width defaults,
//    min-w-0 max-w-[70%] overflow protection, max-w-4xl + wide opt-out,
//    semantic subnav slot outside <h2>, and mobile px-4 padding (SET-06,
//    HIST-07, SET-14, SET-21).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { compile as compileTailwind } from "tailwindcss";

import { installLoader } from "../_support/load.mjs";
import { installDom, render, setRect } from "../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const read = (relPath) => readFileSync(join(web, relPath), "utf8");

installLoader({
  stubs: {
    "next/link": "import { createElement } from 'react'; export default ({ href, children, scroll, ...props }) => createElement('a', { href, ...props }, children);",
    "next/navigation": "export const usePathname = () => '/settings/general';",
    "framer-motion": [
      "import { createElement as h } from 'react';",
      "export const AnimatePresence = ({ children }) => children;",
      "export const LayoutGroup = ({ id, children }) => h('div', { 'data-layout-group': id }, children);",
      "export const useReducedMotion = () => true;",
      "export const useAnimation = () => ({ start: () => {}, stop: () => {} });",
      "export const motion = new Proxy({}, { get: (_t, tag) => ({ layoutId, transition, initial, animate, variants, children, ...props }) => h(String(tag), { ...(layoutId ? { 'data-layout-id': layoutId } : {}), ...props }, children) });",
    ].join("\n"),
  },
  replace: {
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
    "/components/layout/phone-drawer-button.tsx": "export const PhoneDrawerButton = () => null;",
  },
});
installDom();
globalThis.HTMLFormElement ??= window.HTMLElement;
globalThis.getComputedStyle ??= () => ({ animationName: "none", overflowX: "visible" });
globalThis.DocumentFragment = function DocumentFragment() {
  return document.createDocumentFragment();
};

const { createElement: h, forwardRef } = await import("react");
const { SecondaryRail, RailItem } = await import("../../components/ui/secondary-rail.tsx");
const { PhoneRouteContext } = await import("../../lib/layout/phone-route.ts");
const { ManagePageHeader, ManageSubnav, MANAGE_HEADER_SEARCH } = await import("../../components/ui/manage-page.tsx");
const { CAPSULE_SCROLLER, SECTION_BAR, SECTION_OPTION } = await import("../../components/ui/capsule.ts");
const { SettingsPage, SettingsRow } = await import("../../components/settings/settings-ui.tsx");
const { Input } = await import("../../components/ui/input.tsx");
const { Button } = await import("../../components/ui/button.tsx");
const { SimpleSelect } = await import("../../components/ui/select.tsx");

afterEach(() => {
  document.body.innerHTML = "";
});

test("SecondaryRail renders a single ActivePill on the active item with scoped layoutId and wraps trailing inside contentInner", async () => {
  const view = await render(
    h(
      SecondaryRail,
      { railKey: "projects", label: "Projects" },
      h(RailItem, { icon: h("span", null, "F"), label: "Active project", trailing: h("span", { "data-warn": "" }, "!"), active: true }),
      h(RailItem, { icon: h("span", null, "F"), label: "Other project", trailing: h("span", { "data-warn": "" }, "!"), active: false }),
    ),
  );
  const group = view.container.querySelector('[data-layout-group="secondary-rail-projects"]');
  assert.ok(group, "SecondaryRail wraps its rows in a LayoutGroup scoped by railKey");

  const pills = view.container.querySelectorAll("[data-active-pill]");
  assert.equal(pills.length, 1, "exactly one ActivePill renders in the rail");
  assert.equal(pills[0].getAttribute("data-layout-id"), "secondary-rail-projects");
  assert.match(pills[0].className, /\bbg-bg-hover\b/);

  const items = [...view.container.querySelectorAll("button")];
  assert.equal(items.length, 2);
  assert.ok(items[0].querySelector("[data-active-pill]"), "active item owns the ActivePill");
  assert.equal(items[1].querySelector("[data-active-pill]"), null, "inactive item has no ActivePill");

  const warn = items[0].querySelector("[data-warn]");
  assert.ok(warn, "trailing warning glyph renders");
  assert.ok(warn.parentElement?.parentElement?.className.includes("flex"), "trailing sits inside the shared flex contentInner wrapper alongside .text");
  await view.unmount();
});

test("SecondaryRail suppresses ActivePill inside native PhoneRouteContext grouped lists", async () => {
  const view = await render(
    h(
      PhoneRouteContext.Provider,
      { value: () => {} },
      h(
        SecondaryRail,
        { railKey: "settings", label: "Settings" },
        h(RailItem, { href: "/settings/general", label: "General", active: true }),
      ),
    ),
  );
  assert.equal(view.container.querySelector("[data-active-pill]"), null);
  await view.unmount();
});

test("ManagePageHeader centers overflowing active tab by scrolling SECTION_BAR instead of inner w-fit groove", async () => {
  const DummyIcon = forwardRef((_props, _ref) => h("svg", { "data-tab-svg": "" }));
  const tabs = [
    { id: "programs", label: "Programs", icon: DummyIcon },
    { id: "plugins", label: "Plugins", icon: DummyIcon },
    { id: "skills", label: "Skills", icon: DummyIcon },
    { id: "mcp", label: "MCP", icon: DummyIcon },
  ];

  const view = await render(
    h(ManagePageHeader, {
      title: "Abilities",
      tabs,
      activeTab: "programs",
      onTabChange: () => {},
      tabLabel: "Ability types",
      panelId: "ability-panel",
    }),
  );

  const bar = view.container.querySelector("[data-section-bar]");
  const groove = bar?.querySelector('[role="tablist"]');
  const mcpTab = view.container.querySelector("#ability-panel-tab-mcp");
  assert.ok(bar && groove && mcpTab);

  // Icon wrapper uses Tailwind inline-flex + max-[760px]:hidden (no unlayered CSS module conflict).
  const iconWrap = mcpTab.querySelector("[data-tab-svg]")?.parentElement;
  assert.ok(iconWrap);
  assert.match(iconWrap.className, /\binline-flex\b/);
  assert.match(iconWrap.className, /\bmax-\[760px\]:hidden\b/);

  // Simulate narrow 390px viewport where inner groove is w-fit (scrollWidth === clientWidth)
  // and outer SECTION_BAR is the actual horizontal scroller (scrollWidth: 460 > clientWidth: 390).
  Object.defineProperty(groove, "scrollWidth", { value: 400, configurable: true });
  Object.defineProperty(groove, "clientWidth", { value: 400, configurable: true });
  Object.defineProperty(bar, "scrollWidth", { value: 460, configurable: true });
  Object.defineProperty(bar, "clientWidth", { value: 390, configurable: true });
  groove.scrollLeft = 0;
  bar.scrollLeft = 0;
  setRect(bar, { left: 0, top: 0, width: 390, height: 40 });
  setRect(mcpTab, { left: 340, top: 0, width: 80, height: 30 });

  await view.rerender(
    h(ManagePageHeader, {
      title: "Abilities",
      tabs,
      activeTab: "mcp",
      onTabChange: () => {},
      tabLabel: "Ability types",
      panelId: "ability-panel",
    }),
  );

  assert.equal(groove.scrollLeft, 0, "inner groove does not scroll");
  assert.equal(bar.scrollLeft, 70, "outer SECTION_BAR scrolls to bring MCP cleanly into view (clamped to maxScroll)");
  await view.unmount();
});

test("ManageSubnav wraps CAPSULE_GROOVE in a scrollable tablist with dynamic overflow fade and keeps sibling structure", async () => {
  const tabs = [
    { id: "all", label: "All tasks", count: 10 },
    { id: "once", label: "One-time", count: 3 },
    { id: "recurring", label: "Recurring", count: 6 },
    { id: "monitor", label: "Monitors", count: 1 },
  ];
  const view = await render(
    h(ManageSubnav, {
      tabs,
      activeTab: "all",
      onTabChange: () => {},
      ariaLabel: "Task types",
      panelId: "scheduler-panel",
      end: h("div", { "aria-label": "Scheduled tasks view" }, "List"),
    }),
  );

  const scroller = view.container.querySelector('[data-capsule-scroller][role="tablist"][aria-label="Task types"]');
  const switcher = view.container.querySelector('[aria-label="Scheduled tasks view"]');
  assert.ok(scroller && switcher);
  assert.ok(scroller.parentElement?.contains(switcher), "subnav tablist and trailing switcher remain siblings");
  assert.match(scroller.className, /\bmax-w-full\b/);
  assert.match(scroller.className, /\boverflow-x-auto\b/);

  // Simulate horizontal overflow and verify data-fade tracks scroll position.
  Object.defineProperty(scroller, "scrollWidth", { value: 420, configurable: true });
  Object.defineProperty(scroller, "clientWidth", { value: 358, configurable: true });
  scroller.scrollLeft = 0;
  await view.act(() => { scroller.dispatchEvent(new window.Event("scroll")); });
  assert.equal(scroller.dataset.fade, "right");

  scroller.scrollLeft = 30;
  await view.act(() => { scroller.dispatchEvent(new window.Event("scroll")); });
  assert.equal(scroller.dataset.fade, "both");

  scroller.scrollLeft = 62;
  await view.act(() => { scroller.dispatchEvent(new window.Event("scroll")); });
  assert.equal(scroller.dataset.fade, "left");
  await view.unmount();
});

test("Capsule and manage-page CSS satisfy mobile padding, overflow fade, flex body, and unified headerSearch contracts", () => {
  assert.match(CAPSULE_SCROLLER, /\bmax-w-full\b/);
  assert.match(CAPSULE_SCROLLER, /\boverflow-x-auto\b/);
  assert.match(SECTION_OPTION, /\bmax-\[760px\]:px-3\b/);
  assert.match(SECTION_BAR, /\bmax-\[760px\]:px-4\b/);
  assert.match(SECTION_BAR, /\[mask-image:linear-gradient\(/);
  assert.match(MANAGE_HEADER_SEARCH, /clamp\(150px,24vw,280px\)/);

  const css = read("components/ui/manage-page.module.css");
  assert.doesNotMatch(css, /^\.tabIcon\s*\{/m, "unlayered .tabIcon rule must be removed so mobile Tailwind hidden works");
  assert.match(css, /\.body\s*\{[^}]*display:\s*flex;[^}]*flex-direction:\s*column;/s, ".body must be flex-column so ManageEmptyState centers vertically");
  assert.match(css, /\.headerSearch\s*\{[^}]*max-width:\s*280px;/s, ".headerSearch desktop width capped uniformly at 280px");
  assert.match(css, /@media\s*\(max-width:\s*760px\)[\s\S]*?\.subnav\s*\{[^}]*padding:\s*10px\s+16px;/s, "mobile .subnav uses 16px horizontal padding");
});

test("SettingsPage supports semantic subnav outside <h2>, max-w-4xl default with wide opt-out, and mobile px-4", async () => {
  const standard = await render(
    h(
      SettingsPage,
      {
        title: "Model Services",
        description: "Configure providers.",
        subnav: h("div", { role: "tablist", "aria-label": "Section" }, "Providers"),
      },
      h("section", { "data-body-child": "" }, "Body"),
    ),
  );
  const head = standard.container.querySelector("[data-settings-head]");
  const heading = head?.querySelector("h2");
  const subnavSlot = head?.querySelector("[data-settings-subnav]");
  const tablist = subnavSlot?.querySelector('[role="tablist"]');
  const body = standard.container.querySelector("[data-settings-body]");
  const content = body?.querySelector("[data-settings-content]");

  assert.ok(head && heading && subnavSlot && tablist && body && content);
  assert.equal(heading.contains(tablist), false, "subnav tablist must never be nested inside <h2>");
  assert.match(head.className, /\bmax-\[760px\]:px-4\b/);
  assert.match(body.className, /\bmax-\[760px\]:px-4\b/);
  assert.match(content.className, /\bmax-w-4xl\b/);
  await standard.unmount();

  const wide = await render(
    h(SettingsPage, { title: "Web Search", wide: true }, h("div", { "data-wide-child": "" }, "Split")),
  );
  assert.equal(wide.container.querySelector("[data-settings-content]"), null, "wide={true} renders children directly without max-w-4xl wrapper");
  assert.ok(wide.container.querySelector("[data-wide-child]"));
  await wide.unmount();

  // Edge-to-edge split-pane callers like /settings/search pass `overflow-hidden p-0`
  // even without `wide={true}`: mobile px-4 must not re-inject padding, and the
  // content wrapper must stay `min-h-0 flex-1` (without `shrink-0`) so nested
  // 100%-height scrolling columns remain constrained.
  const locked = await render(
    h(
      SettingsPage,
      { title: "Web Search", bodyClassName: "gap-0 overflow-hidden p-0" },
      h("div", { "data-split-pane": "" }, "Two columns"),
    ),
  );
  const lockedBody = locked.container.querySelector("[data-settings-body]");
  const lockedContent = locked.container.querySelector("[data-settings-content]");
  assert.ok(lockedBody && lockedContent);
  assert.doesNotMatch(lockedBody.className, /\bmax-\[760px\]:px-4\b/, "p-0 body must not keep mobile px-4 padding");
  assert.match(lockedBody.className, /\bp-0\b/);
  assert.match(lockedContent.className, /\bmin-h-0\b/);
  assert.match(lockedContent.className, /\bflex-1\b/);
  assert.doesNotMatch(lockedContent.className, /\bshrink-0\b/, "overflow-hidden content wrapper must not use shrink-0");
  await locked.unmount();
});

test("SettingsRow aligns default Input/SimpleSelect to 12rem (w-48) while honoring explicit caller width overrides and truncating long values", async () => {
  const view = await render(
    h(
      "div",
      null,
      h(
        SettingsRow,
        { label: "Path", description: "Project working directory" },
        h("code", { className: "min-w-0 truncate" }, "/very/long/path/that/must/truncate"),
      ),
      h(SettingsRow, { label: "Default input" }, h(Input, { "aria-label": "Default input" })),
      h(SettingsRow, { label: "Wide input" }, h(Input, { "aria-label": "Wide input", className: "w-64" })),
      h(
        SettingsRow,
        { label: "Default select" },
        h(SimpleSelect, {
          label: "Default select",
          value: "a",
          onValueChange: () => {},
          options: [{ value: "a", label: "Auto" }],
        }),
      ),
      h(
        SettingsRow,
        { label: "Wide select" },
        h(SimpleSelect, {
          label: "Wide select",
          value: "a",
          onValueChange: () => {},
          className: "w-64 max-w-none",
          options: [{ value: "a", label: "Auto" }],
        }),
      ),
      h(
        SettingsRow,
        { label: "Compact select" },
        h(SimpleSelect, {
          label: "Compact select",
          size: "sm",
          value: "a",
          onValueChange: () => {},
          options: [{ value: "a", label: "Auto" }],
        }),
      ),
      h(
        SettingsRow,
        { label: "Action buttons" },
        h(Button, { type: "button", variant: "elevated" }, "Import"),
        h(Button, { type: "button", variant: "ghost", size: "icon-xs", "aria-label": "Copy" }, "C"),
      ),
    ),
  );

  const controls = [...view.container.querySelectorAll("[data-settings-control]")];
  assert.equal(controls.length, 7);
  const pathControl = controls[0];
  assert.match(pathControl.className, /\bmin-w-0\b/);
  assert.match(pathControl.className, /\bmax-w-\[70%\](?:\s|$)/);
  assert.doesNotMatch(pathControl.className, /(?:^|\s)shrink-0(?:\s|$)/, "control container must not force unconditional shrink-0");

  // Verify Tailwind v4 compiles active selectors (non-dead cascade) and matching
  // distinguishes default Input/SimpleSelect from caller-overridden widths.
  const tw = await compileTailwind(`@theme { --spacing: 4px; } @tailwind utilities;`);
  const compiled = tw.build(pathControl.className.split(/\s+/));
  assert.match(compiled, />\s*\[data-slot=input\]\.w-full\s*\{\s*width:\s*calc\(var\(--spacing\)\s*\*\s*48\)/);
  assert.match(compiled, />\s*\[data-slot=select-trigger\]\.w-full\.max-w-48\s*\{\s*width:\s*calc\(var\(--spacing\)\s*\*\s*48\)/);
  assert.match(compiled, /:where\([^\n]*>\s*\[data-slot=button\]:not\(\[data-size\^=icon\]\)\)\s*\{\s*min-width:\s*calc\(var\(--spacing\)\s*\*\s*32\)/);

  const defaultInput = controls[1].querySelector("[data-slot=input]");
  const wideInput = controls[2].querySelector("[data-slot=input]");
  assert.equal(defaultInput?.matches("[data-slot=input].w-full"), true, "default Input matches w-48 rule");
  assert.equal(wideInput?.matches("[data-slot=input].w-full"), false, "caller w-64 removes w-full so w-48 rule does not override it");
  assert.match(wideInput?.className ?? "", /\bw-64\b/);

  const defaultSelect = controls[3].querySelector("[data-slot=select-trigger]");
  const wideSelect = controls[4].querySelector("[data-slot=select-trigger]");
  const compactSelect = controls[5].querySelector("[data-slot=select-trigger]");
  assert.equal(defaultSelect?.matches("[data-slot=select-trigger].w-full.max-w-48"), true, "default SimpleSelect matches w-48 rule");
  assert.equal(wideSelect?.matches("[data-slot=select-trigger].w-full.max-w-48"), false, "overridden SimpleSelect does not match w-48 rule");
  assert.equal(compactSelect?.matches("[data-slot=select-trigger].w-full.max-w-48"), false, "size=sm SimpleSelect does not match w-48 rule");

  const textBtn = controls[6].querySelector('[data-slot=button][data-size="default"]');
  const iconBtn = controls[6].querySelector('[data-slot=button][data-size="icon-xs"]');
  assert.equal(textBtn?.matches("[data-slot=button]:not([data-size^=icon])"), true, "text Button receives min-w-32");
  assert.equal(iconBtn?.matches("[data-slot=button]:not([data-size^=icon])"), false, "icon-xs Button is excluded from min-w-32");

  await view.unmount();
});
