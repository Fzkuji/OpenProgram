// Sidebar active-row & sliding-hover highlight invariants:
// 1. Conversation and primary-nav rows use the shared Framer Motion
//    <ActivePill layoutId="..." /> (z-index: 1, --bg-selected) and a single
//    persistent container-level <HoverTrack /> (z-index: 0, --bg-hover,
//    no `layoutId` flying/unmounting).
// 2. Inside the isolated list/nav container, `[data-hover-pill]` sits at
//    `z-index: 0`, `[data-active-pill]` at `z-index: 1` (above `.card` at -1),
//    and row labels/icons at `z-index: 2` (so both pills glide strictly behind
//    text/icons without double-painting gray).
// 3. Running active rows render <RunningGlow /> directly inside <ActivePill>
//    at `inset: 0` (covering the exact -inset-px border-box with zero 1px
//    outer gray rim) and suppress underlying gray hover fill.
// 4. Hovering unselected primary nav or conversation rows shows the single
//    persistent `[data-hover-pill]` (`opacity: 1`), suppresses it on
//    active/selected/menu-open/touch rows, fades smoothly on click
//    (`data-click-fade="true"`), and hides on pointer leave.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const read = (relPath) => readFileSync(join(web, relPath), "utf8");

globalThis.__mockPathname = "/applications";
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": `
      import { createElement as h } from "react";
      export default function Link({ href, prefetch: _p, children, onClick, ...rest }) {
        return h("a", {
          href,
          ...rest,
          onClick: (event) => {
            onClick?.(event);
            event.preventDefault();
          },
        }, children);
      }
    `,
    "next/navigation": `export const usePathname = () => globalThis.__mockPathname;`,
    "framer-motion": `
      import { createElement as h } from "react";
      export const LayoutGroup = ({ children }) => children;
      export const useReducedMotion = () => false;
      export const useAnimation = () => ({ start: () => {}, stop: () => {} });
      export const motion = {
        span: ({ layoutId, transition: _t, children, ...rest }) =>
          h("span", { ...rest, "data-layout-id": layoutId }, children),
      };
    `,
    "@/lib/abilities/functions-actions": "export const refreshFunctionsList = () => {};",
    "@/lib/net/ws/changes": "export const useChanged = () => {};",
    "@/lib/agents/pending-inbox": "export const usePendingInbox = () => ({ items: [] });",
    "@/lib/abilities/page-prefetch": "export const prefetchPage = () => {}; export const prefetchPagesWhenIdle = () => () => {};",
    "@/lib/net/startup-ready": "export const onStartupReady = () => () => {};",
    "@/components/ui/dropdown-menu": `
      import { createElement as h } from "react";
      export const DropdownMenu = ({ children }) => h("div", null, children);
      export const DropdownMenuTrigger = ({ children }) => children;
    `,
    "@/components/ui/context-menu": `
      import { createElement as h } from "react";
      export const ContextMenu = ({ children }) => children;
      export const ContextMenuTrigger = ({ children }) => children;
      export const ContextMenuContent = () => null;
      export const ContextMenuItem = () => null;
    `,
    "@/components/ui/menu/menu-parts": "export const MenuRow = () => null;",
    "@/components/channels/channel-logo": "export const ChannelLogo = () => null;",
    "@/lib/channels/channel-brands": "export const channelBrand = (c) => c || '';",
    "@/components/chat/top-bar/chips/model-mark": "export const AgentMark = () => null;",
    "@/lib/models/harnesses": "export const agentName = () => null;",
  },
  replace: {
    "/components/animated-icons/index.tsx": `
      import { createElement as h, forwardRef } from "react";
      const Icon = forwardRef((_p, _r) => h("i"));
      export const BotIcon = Icon;
      export const CpuIcon = Icon;
      export const BlocksIcon = Icon;
      export const CalendarDaysIcon = Icon;
      export const HistoryIcon = Icon;
    `,
    "/components/sidebar/sessions/conv-menu.tsx": "export const ConvMenu = () => null; export const BulkConvMenu = () => null;",
    "/components/sidebar/use-sidebar-menu.ts": "export const useSidebarMenu = () => ({ open: !!globalThis.__mockMenuOpen, point: { x: 0, y: 0 }, onOpenChange: () => {}, show: () => {}, close: () => {} });",
    "/components/sidebar/sessions/row-machine.tsx": "export const RowMachine = () => null;",
    "/components/sidebar/sessions/running-glow.tsx": "import { createElement as h } from 'react'; export const RunningGlow = () => h('span', { 'data-running-glow': '' });",
    "/components/sidebar/sessions/status-marker.tsx": "export const StatusMarker = () => null;",
  },
});

const window = installDom();
const { createElement: h, useRef } = await import("react");
const { HoverTrack } = await import("../../../components/ui/active-pill.tsx");
const { SidebarPrimaryNav } = await import("../../../components/sidebar/sidebar-primary-nav.tsx");
const { ConvRow } = await import("../../../components/sidebar/sessions/conv-item.tsx");

function firePointer(el, type, pointerType = "mouse") {
  const event = new window.Event(type, { bubbles: type !== "pointerleave", cancelable: true });
  Object.defineProperty(event, "pointerType", { value: pointerType });
  el.dispatchEvent(event);
}

test("ActivePill uses GPU WAAPI shared flight and HoverTrack is a persistent container-level single layer", () => {
  const pill = read("components/ui/active-pill.tsx");
  assert.doesNotMatch(pill, /from "framer-motion"/, "ActivePill & HoverTrack must run without Framer Motion main-thread projection");
  assert.match(pill, /export function ActivePill/);
  assert.match(pill, /data-active-pill=""/);
  assert.match(pill, /data-layout-id=\{layoutId\}/);
  assert.match(pill, /export function HoverTrack/);
  assert.match(pill, /data-hover-pill=""/);
  assert.doesNotMatch(pill, /export function HoverPill/, "old layoutId HoverPill must be replaced");
  assert.doesNotMatch(pill, /pill\.offsetWidth/, "HoverTrack must never force synchronous reflow via offsetWidth");
  assert.match(pill, /bg-bg-hover/);
  assert.match(pill, /SNAP_DISTANCE_Y\s*=\s*72/);
  assert.match(pill, /data-rail-sizing/);
  assert.match(pill, /prefersReducedMotion/);
});

test("sidebar conversation and primary nav containers stack HoverTrack (0) < ActivePill (1) < content (2)", () => {
  const convItem = read("components/sidebar/sessions/conv-item.tsx");
  assert.doesNotMatch(convItem, /data-flip="current"/, "conv-item must not spawn a floating Moves ghost");
  assert.doesNotMatch(convItem, /HoverPill|conv-hover-store/, "conv-item must not mount per-row hover pills");
  assert.match(convItem, /<ActivePill[\s\S]*?layoutId="sidebar-session-active"/);
  assert.match(convItem, /running \? "bg-transparent" : "bg-bg-selected"/);
  assert.match(convItem, /running \? <RunningGlow \/> : null/);

  const primaryNav = read("components/sidebar/sidebar-primary-nav.tsx");
  assert.doesNotMatch(primaryNav, /data-flip="place"/, "primary nav must not spawn a floating Moves ghost");
  assert.doesNotMatch(primaryNav, /HoverPill|hoveredId/, "primary nav must not re-render on hover");
  assert.match(primaryNav, /<HoverTrack/);
  assert.match(primaryNav, /<ActivePill layoutId="sidebar-nav-active" className="bg-bg-selected" \/>/);
  assert.doesNotMatch(primaryNav, /<LayoutGroup|from "framer-motion"/, "primary nav must not wrap pure-WAAPI ActivePill in dead Framer Motion LayoutGroup");

  const sessionsList = read("components/sidebar/sessions/sessions-list.tsx");
  assert.doesNotMatch(sessionsList, /<LayoutGroup/, "in a layout group, one state mark that has faded draws every row's mark again");
  assert.match(sessionsList, /\{squares\s*\?\s*<MovesOn form=\{currentId \?\? ""\} only="\[data-flip='current'\]" \/>\s*:\s*null\}/);

  const sidebarTsx = read("components/sidebar/sidebar.tsx");
  assert.match(sidebarTsx, /id="convList"[\s\S]*?isolate/);
  assert.match(sidebarTsx, /<HoverTrack[\s\S]*?containerRef=\{convListRef\}/);
  assert.doesNotMatch(sidebarTsx, /conv-hover-store/);

  const projectGroup = read("components/sidebar/sessions/project-group.tsx")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/\/\/[^\n]*/g, "");
  assert.doesNotMatch(
    projectGroup,
    /content-visibility:\s*auto/,
    "projectGroup must not apply content-visibility:auto (traps .card above HoverTrack and clips ActivePill across cards)",
  );

  const sidebarCss = read("components/sidebar/sidebar.module.css");
  assert.match(sidebarCss, /\[data-hover-pill\][\s\S]*?z-index:\s*0;/);
  assert.match(sidebarCss, /transition:\s*transform 75ms cubic-bezier\(0\.2, 0\.9, 0\.2, 1\), opacity 50ms ease-out;/);
  assert.match(sidebarCss, /\[data-hover-pill\]\[data-snap="true"\][\s\S]*?transition:\s*opacity 50ms ease-out;/);
  assert.match(sidebarCss, /\[data-hover-pill\]\[data-click-fade="true"\][\s\S]*?transition:\s*opacity 80ms ease-out;/);
  assert.match(sidebarCss, /\[data-active-pill\][\s\S]*?z-index:\s*1;/);
  assert.match(sidebarCss, /:not\(:global\(\[data-active-pill\]\)\):not\(:global\(\[data-hover-pill\]\)\)[\s\S]*?z-index:\s*2;/);
  assert.match(sidebarCss, /:global\(\[data-conv-row\]\):not\(\[data-selected="true"\]\):not\(\[data-menu-open\]\):hover\s*\{\s*background:\s*transparent;/);
  assert.match(sidebarCss, /\.navGroup :global\(\.ui-list-item\):not\(\.hasPill\):hover\s*\{\s*background:\s*transparent;/);
  assert.match(sidebarCss, /\.hasPill\.hasPill,\s*\.hasPill\.hasPill:hover\s*\{\s*background:\s*transparent;/);
  assert.match(sidebarCss, /\.reflow\s*\{[\s\S]*?overflow:\s*visible;/);
});

test("running glow fills ActivePill edge-to-edge without an outer gray rim", () => {
  const motionCss = read("app/styles/base/motion.css").replace(/\/\*[\s\S]*?\*\//g, "");
  assert.match(
    motionCss,
    /\.ui-list-item\.convRunning\[aria-current="true"\],\s*\.ui-list-item\.convRunning\[aria-current="true"\]:hover\s*\{\s*background:\s*transparent;/,
  );
  assert.match(motionCss, /\.convRunningGlow\s*\{[\s\S]*?inset:\s*0;/);
  assert.match(motionCss, /\.convFinishing::before\s*\{[\s\S]*?inset:\s*-1px;[\s\S]*?z-index:\s*1;/);
});

// --- Live DOM interaction tests for persistent <HoverTrack /> ---

test("PrimaryNavLinks keeps one persistent HoverTrack pill that snaps/glides, suppresses on active row, and click-fades", async () => {
  globalThis.__mockPathname = "/applications";
  const view = await render(h(SidebarPrimaryNav));
  const apps = view.container.querySelector("#navApplications");
  const agents = view.container.querySelector("#navAgents");
  const tasks = view.container.querySelector("#navTasks");
  const navGroup = apps.parentElement;

  const pills = view.container.querySelectorAll("[data-hover-pill]");
  assert.equal(pills.length, 1, "one persistent HoverTrack pill per navGroup");
  const pill = pills[0];
  assert.equal(pill.getAttribute("data-layout-id"), null, "HoverTrack must not use Framer Motion layoutId");
  assert.equal(pill.style.opacity, "", "starts hidden via opacity-0 class");

  // Active row holds ActivePill (bg-bg-selected).
  const activePill = apps.querySelector("[data-active-pill]");
  assert.ok(activePill, "active nav row renders ActivePill");
  assert.match(activePill.className, /\bbg-bg-selected\b/);

  // Hovering active row keeps HoverTrack hidden.
  await view.act(() => firePointer(apps, "pointerover"));
  assert.equal(pill.style.opacity, "0");

  // Hovering unselected row reveals the persistent pill with translate3d.
  await view.act(() => firePointer(agents, "pointerover"));
  assert.equal(pill.style.opacity, "1");
  assert.match(pill.style.transform, /^translate3d\(/);

  // Touch pointers are ignored.
  await view.act(() => firePointer(navGroup, "pointerleave"));
  assert.equal(pill.style.opacity, "0");
  await view.act(() => firePointer(tasks, "pointerover", "touch"));
  assert.equal(pill.style.opacity, "0");

  // Clicking a hovered row fades smoothly (data-click-fade="true") and moves ActivePill immediately.
  await view.act(() => firePointer(tasks, "pointerover", "mouse"));
  assert.equal(pill.style.opacity, "1");
  await view.act(() => {
    const click = new window.Event("click", { bubbles: true, cancelable: true });
    Object.defineProperty(click, "button", { value: 0 });
    tasks.dispatchEvent(click);
  });
  assert.equal(pill.dataset.clickFade, "true");
  assert.equal(pill.style.opacity, "0");
  assert.ok(tasks.querySelector("[data-active-pill]"), "clicked nav row immediately receives ActivePill");

  await view.unmount();
});

test("ConvList HoverTrack suppresses active/selected/menuOpen/touch rows and keeps a single persistent node", async () => {
  globalThis.__mockMenuOpen = false;
  const noop = () => {};
  const shared = {
    running: false,
    groups: [],
    onClick: noop,
    onRename: noop,
    onAutoRename: noop,
    onTogglePin: noop,
    onToggleArchive: noop,
    onMoveToGroup: noop,
    onCopyLink: noop,
    onExport: noop,
    onDelete: noop,
  };
  const convA = { id: "c-active", title: "Active chat" };
  const convB = { id: "c-idle-1", title: "Idle chat 1" };
  const convC = { id: "c-selected", title: "Bulk selected" };

  function ConvListHarness({ menuOpen = false }) {
    globalThis.__mockMenuOpen = menuOpen;
    const ref = useRef(null);
    return h(
      "div",
      { id: "convList", ref },
      h(HoverTrack, {
        containerRef: ref,
        itemSelector: "[data-conv-row].ui-list-item",
        isSuppressed: (row) =>
          row.getAttribute("aria-current") === "true"
          || row.dataset.selected === "true"
          || row.hasAttribute("data-menu-open")
          || row.hasAttribute("data-dragging")
          || Boolean(row.querySelector("input")),
      }),
      h(ConvRow, { ...shared, conv: convA, label: "Active chat", active: true }),
      h(ConvRow, { ...shared, conv: convB, label: "Idle chat 1", active: false }),
      h(ConvRow, { ...shared, conv: convC, label: "Bulk selected", active: false, selected: true }),
    );
  }

  const view = await render(h(ConvListHarness));
  const list = view.container.querySelector("#convList");
  const pill = list.querySelector("[data-hover-pill]");
  assert.equal(list.querySelectorAll("[data-hover-pill]").length, 1);

  const rowA = list.querySelector('[data-conv-row="c-active"]');
  const rowB = list.querySelector('[data-conv-row="c-idle-1"]');
  const rowC = list.querySelector('[data-conv-row="c-selected"]');

  // Active row uses bg-bg-selected ActivePill and keeps HoverTrack hidden.
  assert.match(rowA.querySelector("[data-active-pill]").className, /\bbg-bg-selected\b/);
  await view.act(() => firePointer(rowA, "pointerover"));
  assert.equal(pill.style.opacity, "0");

  // Bulk-selected row suppresses HoverTrack.
  await view.act(() => firePointer(rowC, "pointerover"));
  assert.equal(pill.style.opacity, "0");

  // Touch pointerover does not show HoverTrack.
  await view.act(() => firePointer(rowB, "pointerover", "touch"));
  assert.equal(pill.style.opacity, "0");

  // Mouse pointerover on unselected row reveals the single persistent pill.
  await view.act(() => firePointer(rowB, "pointerover", "mouse"));
  assert.equal(pill.style.opacity, "1");
  assert.match(pill.style.transform, /^translate3d\(/);

  // Click fades the pill smoothly.
  await view.act(() => rowB.click());
  assert.equal(pill.dataset.clickFade, "true");
  assert.equal(pill.style.opacity, "0");

  // Pointer leave resets hidden state.
  await view.act(() => firePointer(rowB, "pointerover", "mouse"));
  assert.equal(pill.style.opacity, "1");
  await view.act(() => firePointer(list, "pointerleave", "mouse"));
  assert.equal(pill.style.opacity, "0");

  await view.unmount();

  // Menu-open row suppresses HoverTrack.
  const menuView = await render(h(ConvListHarness, { menuOpen: true }));
  const menuList = menuView.container.querySelector("#convList");
  const menuPill = menuList.querySelector("[data-hover-pill]");
  const menuRow = menuList.querySelector('[data-conv-row="c-idle-1"]');
  await menuView.act(() => firePointer(menuRow, "pointerover", "mouse"));
  assert.equal(menuPill.style.opacity, "0");
  await menuView.unmount();
  globalThis.__mockMenuOpen = false;
});

test("HoverTrack glides smoothly across 1px row gaps, skips redundant intra-row reads, and hides on scroll", async () => {
  function GapHarness() {
    const ref = useRef(null);
    return h(
      "div",
      { className: "rail-scroll" },
      h(
        "div",
        { id: "gapList", ref },
        h(HoverTrack, { containerRef: ref, itemSelector: ".ui-list-item" }),
        h("div", { id: "r1", className: "ui-list-item" }, h("span", { id: "r1child" }, "One")),
        h("div", { id: "gap", className: "row-gap" }),
        h("div", { id: "r2", className: "ui-list-item" }, h("span", { id: "r2child" }, "Two")),
      ),
    );
  }

  const view = await render(h(GapHarness));
  const scroller = view.container.querySelector(".rail-scroll");
  const list = view.container.querySelector("#gapList");
  const pill = list.querySelector("[data-hover-pill]");
  const r1 = list.querySelector("#r1");
  const r1child = list.querySelector("#r1child");
  const gap = list.querySelector("#gap");
  const r2 = list.querySelector("#r2");

  let measureCount = 0;
  list.scrollLeft = 0;
  list.scrollTop = 0;
  list.getBoundingClientRect = () => ({ left: 0, top: 0, width: 272, height: 100 });
  r1.getBoundingClientRect = () => {
    measureCount += 1;
    return { left: 8, top: 0, width: 256, height: 30 };
  };
  r2.getBoundingClientRect = () => {
    measureCount += 1;
    return { left: 8, top: 31, width: 256, height: 30 };
  };

  let offsetReads = 0;
  const origOffset = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetWidth");
  Object.defineProperty(pill, "offsetWidth", {
    configurable: true,
    get() {
      offsetReads += 1;
      return 256;
    },
  });

  // Initial entry into r1 snaps via data-snap="true" with zero forced offsetWidth reflow.
  await view.act(() => firePointer(r1, "pointerover"));
  assert.equal(pill.style.opacity, "1");
  assert.equal(pill.style.transform, "translate3d(8px, 0px, 0)");
  assert.equal(measureCount, 1);
  assert.equal(pill.dataset.snap, "true", "first entry sets data-snap='true' to suppress transform transition");
  assert.equal(offsetReads, 0, "first entry must not force synchronous reflow via offsetWidth");

  // Moving to a child element inside the same row does NOT re-measure.
  await view.act(() => firePointer(r1child, "pointerover"));
  assert.equal(measureCount, 1, "intra-row child hover must short-circuit getBoundingClientRect");

  // Crossing the 1px non-row gap and immediately entering r2 keeps opacity=1 and clears data-snap to glide.
  await view.act(() => firePointer(gap, "pointerover"));
  assert.equal(pill.style.opacity, "1", "crossing a 1px gap must not immediately hide the pill");
  await view.act(() => firePointer(r2, "pointerover"));
  assert.equal(pill.style.opacity, "1");
  assert.equal(pill.style.transform, "translate3d(8px, 31px, 0)");
  assert.equal(measureCount, 2);
  assert.equal(pill.dataset.snap, undefined, "crossing 1px gap to adjacent row glides without snapping");
  assert.equal(offsetReads, 0, "glide must never force synchronous reflow");

  // Leaving into the gap and waiting past 32ms hides the pill cleanly.
  await view.act(() => firePointer(gap, "pointerover"));
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(pill.style.opacity, "0");

  // Re-entering and scrolling .rail-scroll hides the pill immediately.
  await view.act(() => firePointer(r1, "pointerover"));
  assert.equal(pill.style.opacity, "1");
  await view.act(() => scroller.dispatchEvent(new window.Event("scroll")));
  assert.equal(pill.style.opacity, "0");

  if (origOffset) {
    Object.defineProperty(pill, "offsetWidth", origOffset);
  }
  await view.unmount();
});

test("HoverTrack anchors to pill.offsetParent when container has display: contents", async () => {
  function ContentsHarness() {
    const ref = useRef(null);
    return h(
      "div",
      { id: "navLine", style: { position: "relative" } },
      h(
        "div",
        { id: "navGroup", ref, style: { display: "contents" } },
        h(HoverTrack, { containerRef: ref, itemSelector: "a.ui-list-item" }),
        h("a", { id: "navItem", className: "ui-list-item", href: "/skills" }, "Abilities"),
      ),
    );
  }

  const view = await render(h(ContentsHarness));
  const navLine = view.container.querySelector("#navLine");
  const navGroup = view.container.querySelector("#navGroup");
  const navItem = view.container.querySelector("#navItem");
  const pill = navGroup.querySelector("[data-hover-pill]");

  navLine.scrollLeft = 0;
  navLine.scrollTop = 0;
  navLine.getBoundingClientRect = () => ({ left: 10, top: 48, width: 520, height: 40 });
  // Simulate display: contents returning a zero rect for the container itself.
  navGroup.getBoundingClientRect = () => ({ left: 0, top: 0, width: 0, height: 0 });
  navItem.getBoundingClientRect = () => ({ left: 118, top: 56, width: 30, height: 30 });
  Object.defineProperty(pill, "offsetParent", { configurable: true, get: () => navLine });

  await view.act(() => firePointer(navItem, "pointerover"));
  assert.equal(pill.style.opacity, "1");
  assert.equal(pill.style.transform, "translate3d(108px, 8px, 0)");

  await view.unmount();
});
