"use client";

/**
 * CenterTabStrip — the browser-style tab row over the center column.
 *
 * Session tabs are bookmarks over the SINGLETON chat surface: clicking
 * one activates its session through the same path the left sidebar
 * uses (router.push("/s/<id>")); the chat DOM itself never remounts.
 * The session↔tab sync (activation upserts a tab, /chat with no session
 * focuses the draft tab, title changes rename tabs) plus the open/close
 * animation bookkeeping live in `../tab-actions/use-tab-lifecycle`; the pointer drag
 * engine in `../tab-actions/use-tab-pointer-drag`; the context menu and its actions in
 * `../tab-actions/use-tab-menu` + `../tab-actions/tab-context-menu`; the tab/segment rendering in
 * `./tab-items`. This file wires them together and owns the strip layout.
 *
 * Closing a tab with unsaved edits (dirty=true, set by the file
 * editor) saves the document first; a failed save keeps the tab open.
 */
import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { CirclePlus, LayoutGrid, Plus, SquarePen } from "lucide-react";

import { useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import { topLevelTabs } from "@/lib/browser/web-tab/web-page-management";
import { PageNavigation } from "../browser/toolbar/page-navigation";
import { usePhoneViewport } from "@/lib/layout/phone";
import { openNewChat } from "@/lib/tabs/navigation/open-session";
import { centerTabStripEntries } from "@/lib/tabs/center-tab-groups";
import { dragCoordinator } from "@/lib/tabs/transfer/tab-drag-coordinator";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { ToMainButton } from "./to-main-button";
import { WindowPin } from "./window-pin";
import { MainMenu } from "./main-menu";
import { PhoneDrawerButton } from "../../layout/phone-drawer-button";
import { PhoneTitleMenu } from "../../layout/phone-title-menu";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { dismissOverview, useCanvasOverview } from "@/lib/tabs/canvas/canvas-overview";
import { onViewportMotionSettle, viewportMoving } from "@/lib/tabs/canvas/rail-motion";
import { SplitViewPicker } from "../canvas/split-view-picker";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { prefersReducedMotion } from "@/lib/reduced-motion";
import styles from "./tab-strip.module.css";
import {
  computeLiveShifts,
  computeStripLayout,
  freezeStripWidths,
  measureAvailableFlowWidth,
  releaseStripWidths,
  STRIP_GAP,
  STRIP_ICON_GAP,
} from "./tab-strip-geometry";
import { cancelCoordinator, removeReleaseListener } from "../tab-actions/tab-drag-subject";
import { CompoundTabItem, TabItem, labelOf } from "./tab-items";
import { TabListMenu } from "./tab-list-menu";
import { TabContextMenu } from "../tab-actions/tab-context-menu";
import { useTabDropActions } from "../tab-actions/use-tab-drop-actions";
import { useTabLifecycle } from "../tab-actions/use-tab-lifecycle";
import { useTabMenu } from "../tab-actions/use-tab-menu";
import { useTabPointerDrag } from "../tab-actions/use-tab-pointer-drag";

/** Stable empty shift map — used while detaching, when neighbours must not
 *  move to fill the leaving tab's slot. A shared frozen instance avoids a new
 *  Map every render. */
const EMPTY_SHIFTS: ReadonlyMap<string, number> = new Map();
const EMPTY_IDS: ReadonlySet<string> = new Set();

/** Grace period between the cursor leaving the strip and the frozen tab
 *  widths being released — long enough to survive a graze along the
 *  strip's edge, short enough that a real exit reflows promptly. */
const UNFREEZE_GRACE_MS = 400;

function sameStringSet(a: ReadonlySet<string>, b: ReadonlySet<string>): boolean {
  if (a === b) return true;
  if (a.size !== b.size) return false;
  for (const value of a) {
    if (!b.has(value)) return false;
  }
  return true;
}

// Memoized: the shell redraws on every tab and route change, and this takes no part in those.
export const CenterTabStrip = memo(function CenterTabStrip() {
  const { t, text } = useTranslation();
  const phone = usePhoneViewport();

  const groups = useCenterTabs((s) => s.groups);
  const activeId = useCenterTabs((s) => s.activeId);
  // The tab a click picked, lit in the click's own frame; the switch itself
  // follows once that frame is painted (use-tab-lifecycle.ts). Everything the
  // strip draws as active reads this; what the tabs do reads the store.
  const [pickedId, setPickedId] = useState<string | null>(null);
  const shownActiveId = pickedId ?? activeId;

  const [focusedTabId, setFocusedTabId] = useState<string | null>(activeId);
  const [dragAnnouncement, setDragAnnouncement] = useState("");
  // Cross-window drop cue (destination side): true while a drag in ANOTHER
  // window hovers this one, meaning release will merge the tab in here. Driven
  // by main via the window-at-cursor poll, mirrored through onTransferHover.
  // Confined to the TOP TAB STRIP — a page-body glow would read as "split".
  const [transferHover, setTransferHover] = useState(false);
  useEffect(() => {
    const bridge = desktopBridge();
    const sub = bridge?.tabTransfer.onTransferHover;
    if (!sub) return;
    return sub((entering) => setTransferHover(entering));
  }, []);

  const stripRef = useRef<HTMLDivElement>(null);
  const tabsFlowRef = useRef<HTMLDivElement>(null);
  const plusBtnRef = useRef<HTMLButtonElement>(null);

  const { targetBeforeId, applyDrop } = useTabDropActions();

  // ---- Chrome's close-with-the-mouse width freeze --------------------
  // Closing a tab with the × pins every survivor to its current pixel
  // width, so the next tab's × lands under the cursor that is already
  // there and a row can be closed with repeated clicks in place. The
  // widths are released when the pointer leaves the strip — with a short
  // grace period, so brushing the strip's edge (or crossing the gap
  // between two tabs, which fires mouseleave on some layouts) does not
  // reflow the row mid-click-run. Any interaction that has to relayout
  // anyway — a new tab, a drag, a window resize — releases immediately,
  // exactly as Chrome does.
  const widthFrozenRef = useRef(false);
  const unfreezeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const syncStripLayoutRef = useRef<(remeasure?: boolean) => void>(() => {});
  const clearUnfreeze = () => {
    if (unfreezeTimerRef.current !== null) {
      clearTimeout(unfreezeTimerRef.current);
      unfreezeTimerRef.current = null;
    }
  };
  function releaseFrozenWidths() {
    clearUnfreeze();
    if (!widthFrozenRef.current) return;
    widthFrozenRef.current = false;
    releaseStripWidths(tabsFlowRef.current);
    syncStripLayoutRef.current(true);
  }
  /** Called by the lifecycle hook for MOUSE closes only — keyboard and
   *  programmatic closes (session deleted, tab dragged out) reflow at once. */
  function freezeWidthsForMouseClose(closeTarget?: EventTarget | null) {
    clearUnfreeze();
    // Mark the closing row entry before pinning: React stamps
    // data-tab-closing on the NEXT render, after freezeStripWidths has
    // already walked the row — so resolve the × click's row entry now and
    // mark it so the pin skips it and its exit shrink runs unopposed.
    const flow = tabsFlowRef.current;
    if (flow && closeTarget instanceof HTMLElement) {
      const entry = Array.from(flow.children).find((c) =>
        c.contains(closeTarget),
      ) as HTMLElement | undefined;
      if (entry) entry.dataset.tabClosing = "true";
    }
    // Re-measure on every close: the previous freeze may predate a tab
    // that has since gone, and re-pinning the CURRENT widths is a no-op
    // for already-frozen survivors.
    freezeStripWidths(flow);
    widthFrozenRef.current = true;
  }
  useEffect(() => {
    if (typeof window === "undefined") return;
    window.addEventListener("resize", releaseFrozenWidths);
    // The strip can narrow without a window resize — sidebar toggles, a
    // split-view drag. The survivors are pinned with flex-shrink:0, so a
    // narrower row would overflow instead of adapting; any container
    // resize releases the freeze. The flow box is display:contents in
    // browser mode (no box to observe), so observe its parent strip.
    const stripBox = tabsFlowRef.current?.parentElement;
    const ro = new ResizeObserver(() => {
      if (widthFrozenRef.current) releaseFrozenWidths();
    });
    if (stripBox) ro.observe(stripBox);
    return () => {
      window.removeEventListener("resize", releaseFrozenWidths);
      ro.disconnect();
      if (unfreezeTimerRef.current !== null) clearTimeout(unfreezeTimerRef.current);
    };
    // releaseFrozenWidths only touches refs — any render's instance works.
  }, []);

  // The three hooks below form a cycle (lifecycle closes → drag cancels;
  // menu acts → drag clears; drag presses → lifecycle activates), so the
  // backward edges go through refs that always hold the current render's
  // callback. The forward edges are passed directly.
  const cancelDragRef = useRef<(announce?: boolean) => void>(() => {});
  const clearDragStateRef = useRef<() => void>(() => {});
  const tabMenuRef = useRef<{ tabId: string } | null>(null);

  const {
    tabs,
    enteringIds,
    closingIds,
    suppressedClickRef,
    onTabClickFromPointer,
    onOpenNewTab,
    onOpenOverview,
    onTabClose,
    onTabsClose,
    finishClose,
  } = useTabLifecycle({
    cancelDrag: () => cancelDragRef.current(),
    activeId,
    setFocusedTabId,
    showActive: setPickedId,
    freezeWidthsForMouseClose,
    releaseFrozenWidths,
  });
  const {
    resourceDropError,
    draggedIds,
    dropMarker,
    dragWidth,
    detaching,
    onTabPointerDown,
    clearDragState,
    cancelDrag,
    teardownPointerDrag,
  } = useTabPointerDrag({
    stripRef,
    tabsFlowRef,
    // The drag engine snapshots slot geometry at drag start and assumes it
    // stays valid, so a frozen row must be released (and reflowed) before
    // the press arms anything.
    releaseFrozenWidths,
    suppressedClickRef,
    tabMenuRef,
    applyDrop,
    setDragAnnouncement,
  });
  cancelDragRef.current = cancelDrag;
  clearDragStateRef.current = clearDragState;

  const menu = useTabMenu({
    stripRef,
    onTabsClose,
    setFocusedTabId,
    setDragAnnouncement,
    clearDragState: () => clearDragStateRef.current(),
    targetBeforeId,
  });
  // Mirror of tabMenu for the pointer handlers, which run from listeners
  // registered on an earlier render and would otherwise read a stale value.
  const tabMenu = menu.tabMenu;
  tabMenuRef.current = tabMenu;
  const { splitPickerTabId, splitPickerHost, setSplitPickerTabId } = menu;

  // Each TabItem is memoized (tab-items.tsx), so a strip render redraws only
  // the tabs whose own props changed. Its handlers therefore must not change
  // per render: these forward to the newest ones, installed after each commit
  // (events and animation ends only arrive after it).
  const latestHandlers = useRef({
    onTabClickFromPointer,
    onTabClose,
    onTabsClose,
    finishClose,
    onTabPointerDown,
    openTabMenu: menu.openTabMenu,
  });
  useLayoutEffect(() => {
    latestHandlers.current = {
      onTabClickFromPointer,
      onTabClose,
      onTabsClose,
      finishClose,
      onTabPointerDown,
      openTabMenu: menu.openTabMenu,
    };
  });
  const [tabHandlers] = useState(() => ({
    onActivate: (tab: CenterTab) => latestHandlers.current.onTabClickFromPointer(tab),
    onClose: (event: React.SyntheticEvent, tab: CenterTab) =>
      latestHandlers.current.onTabClose(event, tab),
    onCloseTabs: (event: React.SyntheticEvent, targetTabs: CenterTab[]) =>
      latestHandlers.current.onTabsClose(event, targetTabs),
    onExited: (tab: CenterTab) => latestHandlers.current.finishClose(tab),
    onDragPointerDown: (...args: Parameters<typeof onTabPointerDown>) =>
      latestHandlers.current.onTabPointerDown(...args),
    onOpenMenu: (...args: Parameters<typeof menu.openTabMenu>) =>
      latestHandlers.current.openTabMenu(...args),
  }));

  const overviewMode = useCanvasOverview((s) => s.mode);
  const visibleTabs = useMemo(() => topLevelTabs(tabs, groups), [tabs, groups]);
  const tabsById = useMemo(() => new Map(tabs.map((tab) => [tab.id, tab])), [tabs]);
  const stripFocusId = visibleTabs.some(tab => tab.id === focusedTabId)
    ? focusedTabId : visibleTabs[0]?.id;
  // Splits formed since the last render (a merge) — not those restored
  // with the window, which are simply there.
  const prevGroupIds = useRef<ReadonlySet<string> | null>(null);
  const freshGroupIds = prevGroupIds.current === null
    ? EMPTY_IDS
    : new Set(groups.filter((group) => !prevGroupIds.current!.has(group.id)).map((group) => group.id));
  useEffect(() => {
    prevGroupIds.current = new Set(groups.map((group) => group.id));
  }, [groups]);
  const stripEntries = useMemo(() => centerTabStripEntries({
    tabIds: visibleTabs.map((tab) => tab.id),
    groups,
  }), [visibleTabs, groups]);

  const overflowEntryIdsRef = useRef<ReadonlySet<string>>(EMPTY_IDS);
  const stripGapRef = useRef(STRIP_GAP);
  const availableWidthRef = useRef<number | null>(null);
  const overheadRef = useRef<number | null>(null);
  const exactRef = useRef(false);
  const siblingCountRef = useRef<number>(-1);
  const lastPhoneRef = useRef(phone);
  const lastAppliedPlanKeyRef = useRef<string>("");
  const overflowBadgeRef = useRef<HTMLSpanElement>(null);
  const overflowListenersRef = useRef<Set<() => void>>(new Set());
  const [overflowSource] = useState(() => ({
    get: () => overflowEntryIdsRef.current,
    subscribe: (listener: () => void) => {
      overflowListenersRef.current.add(listener);
      return () => {
        overflowListenersRef.current.delete(listener);
      };
    },
  }));

  const syncStripLayout = (remeasure = false) => {
    const flow = tabsFlowRef.current;
    const strip = stripRef.current;
    if (!flow || !strip || widthFrozenRef.current) return;
    let siblingCount = 0;
    for (const child of Array.from(strip.children) as HTMLElement[]) {
      if (!child.hasAttribute("data-strip-overlay") && child.getAttribute("role") !== "menu") siblingCount += 1;
    }
    if (
      remeasure
      || availableWidthRef.current === null
      || availableWidthRef.current <= 0
      || overheadRef.current === null
      || siblingCountRef.current !== siblingCount
      || lastPhoneRef.current !== phone
    ) {
      if (viewportMoving()) {
        exactRef.current = true;
        if (availableWidthRef.current === null || availableWidthRef.current <= 0) return;
      } else {
        const m = measureAvailableFlowWidth(strip, flow);
        availableWidthRef.current = m;
        const s = globalThis.getComputedStyle?.(strip);
        const px = s ? (parseFloat(s.paddingLeft) || 0) + (parseFloat(s.paddingRight) || 0) : 0;
        overheadRef.current = strip.clientWidth > 0 ? Math.max(0, strip.clientWidth - px - m) : null;
        siblingCountRef.current = siblingCount;
        lastPhoneRef.current = phone;
        exactRef.current = false;
      }
    }
    const availableWidth = availableWidthRef.current ?? 0;
    const activeIndex = shownActiveId
      ? stripEntries.findIndex(e => e.kind === "group" ? e.group.memberIds.includes(shownActiveId) : e.tabId === shownActiveId)
      : -1;
    const activeIsCompound =
      activeIndex >= 0 && stripEntries[activeIndex]?.kind === "group";
    const plan = computeStripLayout(
      availableWidth,
      stripEntries.length,
      activeIndex,
      activeIsCompound,
    );
    const planKey = `${plan.density}|${plan.overflowIndices.join(",")}|${stripEntries.map((entry) => entry.id).join(",")}|${flow.children.length}`;
    if (planKey === lastAppliedPlanKeyRef.current) return;
    lastAppliedPlanKeyRef.current = planKey;

    if (flow.getAttribute("data-tab-density") !== plan.density) {
      flow.setAttribute("data-tab-density", plan.density);
    }

    const nextOverflow = new Set<string>();
    const overflowIndexSet = new Set(plan.overflowIndices);
    for (const index of plan.overflowIndices) {
      const entry = stripEntries[index];
      if (entry) nextOverflow.add(entry.id);
    }

    const children = Array.from(flow.children) as HTMLElement[];
    for (let i = 0; i < children.length; i++) {
      const child = children[i];
      if (i < stripEntries.length && overflowIndexSet.has(i)) {
        if (child.getAttribute("data-tab-overflow") !== "true") child.setAttribute("data-tab-overflow", "true");
      } else if (child.hasAttribute("data-tab-overflow")) {
        child.removeAttribute("data-tab-overflow");
      }
    }

    stripGapRef.current = plan.density === "icon" ? STRIP_ICON_GAP : STRIP_GAP;
    const badge = overflowBadgeRef.current;
    if (badge) {
      const count = nextOverflow.size;
      const nextText = count > 0 ? String(count) : "";
      const nextHidden = count === 0;
      if (badge.textContent !== nextText) badge.textContent = nextText;
      if (badge.hidden !== nextHidden) badge.hidden = nextHidden;
    }
    if (!sameStringSet(overflowEntryIdsRef.current, nextOverflow)) {
      overflowEntryIdsRef.current = nextOverflow.size === 0 ? EMPTY_IDS : nextOverflow;
      for (const listener of overflowListenersRef.current) listener();
    }
  };
  syncStripLayoutRef.current = syncStripLayout;

  useLayoutEffect(() => {
    syncStripLayout(false);
  }, [stripEntries, shownActiveId, phone]);

  // Pure-math GPU sibling slides for clip-path tabEnter (180ms) and tabExit (160ms).
  const exitAnimsRef = useRef<Animation[]>([]);
  const enteringKey = enteringIds.size ? [...enteringIds].join(",") : "";
  const closingKey = closingIds.size ? [...closingIds].join(",") : "";
  const slideX = (el: HTMLElement | null, a: number, b: number, o: KeyframeAnimationOptions) =>
    el?.animate?.([{ transform: `translateX(${a}px)` }, { transform: `translateX(${b}px)` }], o);
  const stripMetrics = (n: number) => {
    const gap = stripGapRef.current, max = document.documentElement.classList.contains("is-desktop") ? 240 : 200, avail = availableWidthRef.current ?? 0;
    const span = (c: number) => { const s = c > 0 ? c * max + (c - 1) * gap : 0; return avail > 0 ? Math.min(avail, s) : s; };
    const step = (el?: HTMLElement) => {
      const p = el ? Number.parseFloat(el.style.width) : Number.NaN;
      return (Number.isFinite(p) && p > 0 ? p : avail > 0 && n > 0 ? Math.min(max, Math.max(30, (avail - (n - 1) * gap) / n)) : max) + gap;
    };
    return { span, step };
  };
  useLayoutEffect(() => {
    const flow = tabsFlowRef.current;
    if (!enteringKey || !flow || prefersReducedMotion()) return;
    const kids = Array.from(flow.children) as HTMLElement[], m = stripMetrics(stripEntries.length), step = m.step(), o = { duration: 180, easing: "ease-out" };
    let shift = 0, added = 0;
    for (let i = 0; i < stripEntries.length && i < kids.length; i++) {
      const e = stripEntries[i];
      if (e.kind === "tab" && enteringIds.has(e.tabId)) { shift += step; added += 1; } else if (shift > 0) slideX(kids[i], -shift, 0, o);
    }
    const ps = Math.min(shift, Math.max(0, m.span(stripEntries.length) - m.span(stripEntries.length - added)));
    if (ps > 0) slideX(plusBtnRef.current, -ps, 0, o);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enteringKey]);
  useLayoutEffect(() => {
    exitAnimsRef.current.forEach(a => a?.cancel?.()); exitAnimsRef.current = [];
    const flow = tabsFlowRef.current;
    if (!closingKey || !flow || prefersReducedMotion()) return;
    const kids = Array.from(flow.children) as HTMLElement[], m = stripMetrics(stripEntries.length), o: KeyframeAnimationOptions = { duration: 160, easing: "ease-in", fill: "forwards" };
    const run = (el: HTMLElement | null, a: number, b: number) => { const anim = slideX(el, a, b, o); if (anim) exitAnimsRef.current.push(anim); };
    let shift = 0, closed = 0;
    for (let i = 0; i < stripEntries.length && i < kids.length; i++) {
      const e = stripEntries[i];
      const hit = e.kind === "group" ? e.group.memberIds.length > 0 && e.group.memberIds.every(id => closingIds.has(id)) : closingIds.has(e.tabId);
      if (hit) { if (shift > 0) run(kids[i], -shift, -shift); shift += m.step(kids[i]); closed += 1; } else if (shift > 0) run(kids[i], 0, -shift);
    }
    const ps = widthFrozenRef.current ? shift : Math.min(shift, Math.max(0, m.span(stripEntries.length) - m.span(stripEntries.length - closed)));
    if (ps > 0) run(plusBtnRef.current, 0, -ps);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [closingKey, stripEntries]);
  useEffect(() => () => { exitAnimsRef.current.forEach(a => a?.cancel?.()); exitAnimsRef.current = []; }, []);

  useEffect(() => {
    const strip = stripRef.current;
    if (!strip || typeof ResizeObserver === "undefined") return;
    let lastWidth = -1;
    let dirtyWhileMoving = false;
    let cancelSettle: (() => void) | null = null;
    const observer = new ResizeObserver((entries) => {
      const w = entries?.[entries.length - 1]?.contentRect?.width;
      if (typeof w === "number" && lastWidth >= 0 && Math.abs(w - lastWidth) <= 0.5) return;
      const prevWidth = lastWidth;
      if (typeof w === "number") lastWidth = w;
      const validW = typeof w === "number" && w > 0;
      if (viewportMoving()) {
        dirtyWhileMoving = true;
        if (availableWidthRef.current !== null && prevWidth > 0 && validW) {
          availableWidthRef.current = Math.max(0, availableWidthRef.current + (w - prevWidth));
          syncStripLayoutRef.current(false);
        } else if (overheadRef.current !== null && validW) {
          availableWidthRef.current = Math.max(0, w - overheadRef.current);
          syncStripLayoutRef.current(false);
        } else {
          exactRef.current = true;
        }
        return;
      }
      dirtyWhileMoving = false;
      if (overheadRef.current !== null && !exactRef.current && validW) {
        availableWidthRef.current = Math.max(0, w - overheadRef.current);
        syncStripLayoutRef.current(false);
        return;
      }
      syncStripLayoutRef.current(true);
    });
    observer.observe(strip);
    const offMotion = onViewportMotionSettle(() => {
      if (!dirtyWhileMoving && !exactRef.current) return;
      dirtyWhileMoving = false;
      if (!exactRef.current && overheadRef.current !== null && availableWidthRef.current !== null) {
        syncStripLayoutRef.current(false);
        return;
      }
      cancelSettle?.();
      cancelSettle = afterNextPaint(() => {
        cancelSettle = null;
        if (viewportMoving()) return;
        exactRef.current = false;
        syncStripLayoutRef.current(true);
      });
    });
    return () => {
      cancelSettle?.();
      offMotion();
      observer.disconnect();
    };
  }, []);

  // Live-reorder geometry for this render: entry id → translateX px.
  // Out of the strip the dragged tab's slot closes by width instead
  // (data-drag-out, set by the drag engine), so the tabs after it slide
  // over and the + button follows; dragging back in reopens it. So
  // detaching contributes no shifts; only an in-strip reorder (with a drop
  // marker) moves neighbours.
  const liveShifts = detaching
    ? EMPTY_SHIFTS
    : computeLiveShifts(stripEntries, draggedIds, dropMarker, dragWidth, stripGapRef.current);

  function onTabListKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
    const target = (e.target as HTMLElement).closest<HTMLElement>('[role="tab"]');
    if (!target || target !== e.target || !e.currentTarget.contains(target)) return;
    const items = Array.from(
      e.currentTarget.querySelectorAll<HTMLElement>('[role="tab"]'),
    ).filter((item) => !item.closest('[data-tab-overflow="true"]'));
    const index = items.indexOf(target);
    if (index < 0 || items.length === 0) return;
    const nextIndex =
      e.key === "Home"
        ? 0
        : e.key === "End"
          ? items.length - 1
          : e.key === "ArrowRight"
            ? (index + 1) % items.length
            : (index - 1 + items.length) % items.length;
    e.preventDefault();
    setFocusedTabId(items[nextIndex].dataset.tabId ?? null);
    items[nextIndex].focus();
  }

  useEffect(() => {
    const onEscape = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const menuTabId = tabMenu?.tabId;
      const cancelled = Boolean(dragCoordinator.current() || menuTabId);
      teardownPointerDrag(); // return-home animation for a live pointer drag
      cancelCoordinator();
      removeReleaseListener();
      clearDragState();
      menu.setTabMenu(null);
      if (cancelled) {
        setDragAnnouncement(text("Tab move cancelled", "标签移动已取消"));
      }
      if (menuTabId) menu.returnFocusToMenuInvoker(menuTabId);
    };
    // Capture phase on document: the menu's own buttons hold focus while
    // it is open, and a focused native web view can swallow window-level
    // keydown entirely — Escape must reach us either way.
    document.addEventListener("keydown", onEscape, true);
    return () => {
      document.removeEventListener("keydown", onEscape, true);
      teardownPointerDrag();
      cancelCoordinator();
      removeReleaseListener();
    };
    // teardownPointerDrag only touches refs + stable setters — any render's
    // instance is equivalent, so it is deliberately not a dependency.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tabMenu, text]);

  return (
    <div
      ref={stripRef}
      className={styles.strip}
      data-center-tab-strip=""
      data-transfer-hover={transferHover || undefined}
      // Leaving the strip ends the click run → release the frozen widths
      // and let the normal rules (plus the .tab transition) reflow. The
      // delay absorbs a cursor grazing the strip's edge; re-entering
      // before it fires keeps the row pinned.
      onMouseLeave={() => {
        if (!widthFrozenRef.current || unfreezeTimerRef.current !== null) return;
        unfreezeTimerRef.current = setTimeout(
          releaseFrozenWidths,
          UNFREEZE_GRACE_MS,
        );
      }}
      onMouseEnter={clearUnfreeze}
    >
      {/* Phone only: the sidebar drawer's button (layout/phone-shell.tsx). */}
      <PhoneDrawerButton />
      <PageNavigation />
      {/* Phone only: the open page's title, which opens its menu
         (layout/phone-title-menu.tsx); the tabs are hidden there. */}
      <PhoneTitleMenu />
      {/* tab 流容器：浏览器模式 display:contents 零影响；桌面模式限宽，
         让＋号既跟随 tab、又最深只顶到右栏图标轴线（见 module css）。 */}
      <div
        ref={tabsFlowRef}
        className={styles.tabsFlow}
        role="tablist"
        aria-label={text("Open tabs", "打开的标签")}
        onKeyDown={onTabListKeyDown}
      >
        {stripEntries.map((entry) => {
          if (entry.kind === "group") {
            return (
              <CompoundTabItem
                key={entry.id}
                group={entry.group}
                tabs={tabs}
                activeId={shownActiveId}
                focusedTabId={stripFocusId ?? null}
                closingIds={closingIds}
                onActivate={tabHandlers.onActivate}
                onFocusTab={setFocusedTabId}
                onOpenMenu={tabHandlers.onOpenMenu}
                onClose={tabHandlers.onCloseTabs}
                onExited={tabHandlers.onExited}
                shiftX={liveShifts.get(entry.id) ?? 0}
                fresh={freshGroupIds.has(entry.group.id)}
                onDragPointerDown={tabHandlers.onDragPointerDown}
              />
            );
          }
          const tab = tabsById.get(entry.tabId);
          if (!tab) return null;
          return (
            <TabItem
              key={entry.id}
              tab={tab}
              active={tab.id === shownActiveId}
              tabStop={tab.id === stripFocusId}
              enter={enteringIds.has(tab.id)}
              closing={closingIds.has(tab.id)}
              label={labelOf(tab, t, text)}
              closeLabel={text("Close tab", "关闭标签")}
              onActivate={tabHandlers.onActivate}
              onFocusTab={setFocusedTabId}
              onOpenMenu={tabHandlers.onOpenMenu}
              onClose={tabHandlers.onClose}
              onExited={tabHandlers.onExited}
              dragSubject={{ kind: "tab", tabIds: [tab.id] }}
              shiftX={liveShifts.get(entry.id) ?? 0}
              onDragPointerDown={tabHandlers.onDragPointerDown}
            />
          );
        })}
      </div>
      <HoverTip label={phone ? text("New chat", "新对话") : text("New tab", "新标签页")} side="bottom">
        <button
          ref={plusBtnRef}
          type="button"
          className={styles.plusBtn}
          aria-label={phone ? text("New chat", "新对话") : text("New tab", "新标签页")}
          // A phone shows one page at a time, so ＋ starts a chat in place.
          onClick={phone ? () => openNewChat() : onOpenNewTab}
          // ponytail: onOpenNewTab already releases (every new-tab path runs
          // through it); this stays a plain click handler.
        >
          {phone ? <SquarePen size={20} strokeWidth={1.8} /> : <Plus size={16} />}
        </button>
      </HoverTip>
      {/* A narrow desktop window hides its tabs but keeps them, so it lists them when there are several. */}
      {!phone || (tabs.length > 1 && desktopBridge()) ? (
        <TabListMenu
          entries={stripEntries}
          tabs={tabs}
          activeId={shownActiveId}
          getOverflowEntryIds={overflowSource.get}
          subscribeOverflow={overflowSource.subscribe}
          overflowBadgeRef={overflowBadgeRef}
          onActivate={tabHandlers.onActivate}
          onCloseTab={tabHandlers.onClose}
          onCloseTabs={tabHandlers.onCloseTabs}
        />
      ) : null}
      {/* Window overview, like Safari's tab overview: every window as a
         card that keeps its split. Pinching in on the center area opens
         it too. */}
      <HoverTip label={text("Show all windows", "显示所有窗口")} side="bottom">
        <button
          type="button"
          className={styles.overviewBtn}
          data-overview-toggle=""
          aria-label={text("Show all windows", "显示所有窗口")}
          aria-pressed={overviewMode === "browse"}
          onClick={() => (overviewMode === "browse" ? dismissOverview() : onOpenOverview())}
        >
          <LayoutGrid size={16} />
        </button>
      </HoverTip>
      {/* Main menu (Chrome's ⋮) owns the reserved column at the right
         end of the strip; the ＋ above is therefore free to sit
         naturally after the last tab. */}
      <ToMainButton />
      <WindowPin />
      <MainMenu />
      {tabMenu ? (
        <TabContextMenu
          tabMenu={tabMenu}
          groups={groups}
          canMoveToNewWindow={menu.canMoveToNewWindow}
          canMoveMenuTab={menu.canMoveMenuTab}
          moveMenuTab={menu.moveMenuTab}
          closeMenuTab={menu.closeMenuTab}
          closableTabsAround={menu.closableTabsAround}
          closeMenuTabs={menu.closeMenuTabs}
          canOpenSplitPicker={menu.canOpenSplitPicker}
          openSplitPicker={menu.openSplitPicker}
          removeMenuTabFromGroup={menu.removeMenuTabFromGroup}
          moveMenuTabToNewWindow={menu.moveMenuTabToNewWindow}
        />
      ) : null}
      {/* Split picker lives in the center body (the strip is a 40px band
         that would clip it), so portal it onto that surface. */}
      {splitPickerTabId && splitPickerHost
        ? createPortal(
            <SplitViewPicker
              subjectId={splitPickerTabId}
              titleOf={(tab) => labelOf(tab, t, text)}
              onClose={(reason) => {
                const subject = splitPickerTabId;
                setSplitPickerTabId(null);
                if (reason !== "outside") {
                  menu.returnFocusToMenuInvoker(subject);
                }
              }}
              onPicked={(accepted) => {
                const subject = splitPickerTabId;
                setSplitPickerTabId(null);
                setDragAnnouncement(
                  accepted
                    ? text("Tab added to split", "标签已加入分屏")
                    : text(
                        "A split tab contains two views",
                        "一个分屏标签包含两个视图",
                      ),
                );
                menu.returnFocusToMenuInvoker(subject);
              }}
            />,
            splitPickerHost,
          )
        : null}
      {resourceDropError ? <div className={styles.resourceDropError} data-strip-overlay="true" role="alert">{resourceDropError}</div> : null}
      {/* Cross-window drop cue (destination side): a drag from another window
         is hovering this one, so release merges the tab in here. Confined to
         the TOP TAB STRIP — the .strip gets a subtle accent highlight (see
         data-transfer-hover) plus this pill pinned at the strip's bottom edge.
         Rendered as a direct child of .strip (NOT inside the overflow-clipped
         .tabsFlow) and pointer-events:none so it never blocks the drop. */}
      {transferHover ? (
        <div className={styles.transferHoverPill} data-strip-overlay="true" aria-hidden="true">
          <CirclePlus size={14} />
          {text("Drop to open here", "松开以在此打开")}
        </div>
      ) : null}
      <span className={styles.dragAnnouncement} role="status" aria-live="polite">
        {dragAnnouncement}
      </span>
    </div>
  );
});
