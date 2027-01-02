"use client";

/**
 * Strip tab presentation — the two components the strip maps over.
 *
 * `TabItem` is one ordinary top-level tab. `CompoundTabItem` is one top-level
 * tab whose content surface contains a split-view group. Split members are
 * not independently selectable from the strip.
 */
import { memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import { X } from "lucide-react";

import {
  MessageCircleIcon,
  type AnimatedNavIconHandle,
} from "@/components/animated-icons";
import type { CenterTab } from "@/lib/tabs/center-tabs-store";
import type { CenterTabGroup } from "@/lib/tabs/center-tab-groups";
import { rowLayout, type LayoutNode } from "@/lib/tabs/canvas/canvas-layout";
import type { TabDragSubject } from "@/lib/tabs/transfer/tab-drag-coordinator";
import { useTranslation } from "@/lib/i18n";
import { localPathFromUrl } from "@/lib/files/local-file-url";
import { prefersReducedMotion } from "@/lib/reduced-motion";
import { labelOf } from "./tab-label";
export { labelOf } from "./tab-label";
import { shiftStyle } from "./tab-strip-geometry";
import { TabIcon } from "./tab-icon";
import styles from "./tab-strip.module.css";

interface CompoundTabItemProps {
  group: CenterTabGroup;
  tabs: CenterTab[];
  activeId: string | null;
  focusedTabId: string | null;
  closingIds: ReadonlySet<string>;
  onActivate(tab: CenterTab): void;
  onFocusTab(tabId: string): void;
  onOpenMenu(
    event: React.MouseEvent<HTMLElement> | React.KeyboardEvent<HTMLElement>,
    tabId: string,
  ): void;
  onClose(event: React.SyntheticEvent, tabs: CenterTab[]): void;
  onExited(tab: CenterTab): void;
  shiftX: number;
  /** The split was just formed in this window (a merge): its name arrives
   *  with the same motion as a change of the pane it names. */
  fresh?: boolean;
  onDragPointerDown(
    subject: TabDragSubject,
    event: React.PointerEvent<HTMLElement>,
  ): void;
}


/** A web tab's address as a reader would type it: a local page by its
 *  path, anything else with its escapes (%E4%BA%A4…) turned back into text. */
function readableUrl(url: string | undefined): string | undefined {
  if (!url) return url;
  const local = localPathFromUrl(url);
  if (local) return local;
  try {
    return decodeURI(url);
  } catch {
    return url;
  }
}

export function CompoundMemberIcon({ tab, animate, iconRef }: { tab: CenterTab; animate?: boolean; iconRef?: React.RefObject<AnimatedNavIconHandle | null> }) {
  const localRef = useRef<AnimatedNavIconHandle>(null);
  const ref = iconRef ?? localRef;
  useEffect(() => {
    if (animate === undefined) return;
    if (animate) ref.current?.startAnimation?.();
    else ref.current?.stopAnimation?.();
  }, [animate, ref]);
  return (
    <span className={styles.tabIcon} aria-hidden="true">
      <TabIcon tab={tab} size={14} sessionIcon={<MessageCircleIcon ref={ref} size={14} />} />
    </span>
  );
}

/** The split's shape in miniature, its panes laid out as on screen; the
 *  pane of the tab the strip names is the filled one. */
function SplitGlyph({ root, current }: { root: LayoutNode; current: string }) {
  const W = 16, H = 11, GAP = 1.5;
  const rects: Array<{ x: number; y: number; w: number; h: number; on: boolean }> = [];
  const walk = (node: LayoutNode, x: number, y: number, w: number, h: number) => {
    if (node.kind === "pane") { rects.push({ x, y, w, h, on: node.content === current }); return; }
    const total = node.sizes.reduce((sum, size) => sum + size, 0) || 1;
    const span = (node.dir === "row" ? w : h) - GAP * (node.children.length - 1);
    let at = node.dir === "row" ? x : y;
    node.children.forEach((child, i) => {
      const size = span * (node.sizes[i] ?? 1) / total;
      if (node.dir === "row") walk(child, at, y, size, h); else walk(child, x, at, w, size);
      at += size + GAP;
    });
  };
  walk(root, 0, 0, W, H);
  return (
    <svg className={`${styles.splitGlyph} w-[16px] h-[11px]`} viewBox={`0 0 ${W} ${H}`} aria-hidden="true">
      {rects.map((r, i) => <rect key={i} x={r.x} y={r.y} width={Math.max(0, r.w)} height={Math.max(0, r.h)} rx={1.2} data-on={r.on || undefined} />)}
    </svg>
  );
}

function sameCompoundTabProps(a: CompoundTabItemProps, b: CompoundTabItemProps): boolean {
  const ids = a.group.memberIds;
  return a.group === b.group && a.shiftX === b.shiftX && a.fresh === b.fresh
    && a.onActivate === b.onActivate && a.onFocusTab === b.onFocusTab && a.onOpenMenu === b.onOpenMenu
    && a.onClose === b.onClose && a.onExited === b.onExited && a.onDragPointerDown === b.onDragPointerDown
    && ids.includes(a.activeId ?? "") === ids.includes(b.activeId ?? "")
    && ids.includes(a.focusedTabId ?? "") === ids.includes(b.focusedTabId ?? "")
    && (a.closingIds === b.closingIds || ids.every(id => a.closingIds.has(id) === b.closingIds.has(id)))
    && (a.tabs === b.tabs || ids.every(id => a.tabs.find(t => t.id === id) === b.tabs.find(t => t.id === id)));
}

/** A split window is one tab, like Chrome's and Arc's split views: it
 *  names the pane in focus, and a miniature of the split with the number
 *  of panes stands for the rest (the overview shows them all). Its close
 *  closes the whole window; a single pane closes from its own grip. */
export const CompoundTabItem = memo(CompoundTabItemView, sameCompoundTabProps);

function CompoundTabItemView({
  group,
  tabs,
  activeId,
  focusedTabId,
  closingIds,
  onActivate,
  onFocusTab,
  onOpenMenu,
  onClose,
  onExited,
  shiftX,
  fresh = false,
  onDragPointerDown,
}: CompoundTabItemProps) {
  const { t, text } = useTranslation();
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  const nameRef = useRef<HTMLSpanElement>(null);
  const active = group.memberIds.includes(activeId ?? "");
  const memberTabs = group.memberIds.flatMap((tabId) => {
    const tab = tabs.find((candidate) => candidate.id === tabId);
    return tab ? [tab] : [];
  });
  const canonicalTab = memberTabs.find((tab) => tab.id === group.focusedId)
    ?? memberTabs.find((tab) => tab.kind === "session")
    ?? memberTabs[0];
  // The tab names one pane. When that pane changes (another pane takes
  // focus, or a merge forms the split) the new name and icon rise in, so
  // the swap reads as a change rather than a different tab appearing.
  const shownId = useRef<string | null>(fresh ? null : canonicalTab?.id ?? null);
  const canonicalTabId = canonicalTab?.id ?? null;
  useLayoutEffect(() => {
    if (shownId.current === canonicalTabId) return;
    shownId.current = canonicalTabId;
    const name = nameRef.current;
    if (!name || prefersReducedMotion()) return;
    for (const el of [name.previousElementSibling, name]) {
      el?.animate([{ opacity: 0, transform: "translateY(5px)" }, { opacity: 1, transform: "none" }], { duration: 200, easing: "cubic-bezier(.2, .8, .2, 1)" });
    }
  }, [canonicalTabId]);
  // One pane closing leaves the tab as it is and is removed at once
  // (onTabsClose); only the whole split closing plays the exit.
  const closingTabs = memberTabs.filter((tab) => closingIds.has(tab.id));
  const closing = closingTabs.length > 0 && closingTabs.length === memberTabs.length;
  if (!canonicalTab) return null;
  const combinedLabel = memberTabs.map((tab) => labelOf(tab, t, text)).join(" · ");
  const label = labelOf(canonicalTab, t, text);
  const closeLabel = text(`Close split window (${memberTabs.length})`, `关闭分屏窗口（${memberTabs.length} 个）`);
  const tabStop = group.memberIds.includes(focusedTabId ?? "");
  return (
    <div
      className={`${styles.compoundTab} ${active ? styles.compoundTabActive : ""} ${closing ? styles.tabExit : ""}`}
      data-member-count={group.memberIds.length}
      data-tab-closing={closing || undefined}
      style={shiftStyle(shiftX)}
      role="presentation"
      onClick={() => onActivate(canonicalTab)}
      onMouseEnter={() => iconRef.current?.startAnimation?.()}
      onMouseLeave={() => iconRef.current?.stopAnimation?.()}
      onContextMenu={(event) => onOpenMenu(event, canonicalTab.id)}
      onPointerDown={(event) => onDragPointerDown({
        kind: "group",
        tabIds: [...group.memberIds],
        sourceGroup: group,
      }, event)}
      onMouseDown={(event) => {
        if (event.button === 1) event.preventDefault();
      }}
      onAuxClick={(event) => {
        if (event.button !== 1) return;
        event.preventDefault();
        onClose(event, memberTabs);
      }}
      onAnimationEnd={(event) => {
        if (event.target !== event.currentTarget || !closing) return;
        closingTabs.forEach(onExited);
      }}
    >
      <div
        className={styles.compoundTarget}
        role="tab"
        data-tab-id={canonicalTab.id}
        aria-selected={active}
        aria-label={`${text("Split tab", "分屏标签")}: ${combinedLabel}`}
        tabIndex={tabStop ? 0 : -1}
        onFocus={() => onFocusTab(canonicalTab.id)}
        onKeyDown={(event) => {
          if (event.shiftKey && event.key === "F10") {
            onOpenMenu(event, canonicalTab.id);
            return;
          }
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          onActivate(canonicalTab);
        }}
      />
      <div className={styles.compoundMembers}>
        <span className={styles.compoundMember}>
          <CompoundMemberIcon tab={canonicalTab} iconRef={iconRef} />
          <span ref={nameRef} className={styles.compoundMemberName} aria-hidden="true">{label}</span>
          {memberTabs.some((tab) => tab.dirty) ? (
            <span className={styles.tabDirtyDot} aria-hidden="true">
              <span style={{ width: 8, height: 8, borderRadius: "50%", background: "currentColor" }} />
            </span>
          ) : null}
          <span className={styles.splitMark} aria-hidden="true">
            <SplitGlyph root={group.canvas?.root ?? rowLayout(group.memberIds).root} current={canonicalTab.id} />
            {memberTabs.length}
          </span>
          <button
            type="button"
            className={`${styles.tabClose} ${styles.compoundMemberClose}`}
            aria-label={closeLabel}
            tabIndex={active ? 0 : -1}
            aria-disabled={closing || undefined}
            onPointerDown={(event) => event.stopPropagation()}
            onMouseDown={(event) => event.stopPropagation()}
            onClick={(event) => {
              event.stopPropagation();
              if (!closing) onClose(event, memberTabs.filter((tab) => !closingIds.has(tab.id)));
            }}
          >
            <X size={14} />
          </button>
        </span>
      </div>
    </div>
  );
}

/** One strip tab. A component (not map-inline JSX) so each session
 *  tab owns the ref that drives its animated icon from row hover. */
type TabItemProps = Parameters<typeof TabItemView>[0];

/** Same drag subject: the strip builds a new `{ kind: "tab" }` per render. */
function sameDragSubject(a: TabDragSubject, b: TabDragSubject): boolean {
  if (a === b) return true;
  if (a.kind !== "tab" || b.kind !== "tab") return false;
  return a.tabIds[0] === b.tabIds[0];
}

function sameTabItemProps(a: TabItemProps, b: TabItemProps): boolean {
  for (const key of Object.keys(a) as (keyof TabItemProps)[]) {
    if (key === "dragSubject") continue;
    if (!Object.is(a[key], b[key])) return false;
  }
  return Object.keys(a).length === Object.keys(b).length
    && sameDragSubject(a.dragSubject, b.dragSubject);
}

/**
 * One tab in the strip. Memoized: the strip re-renders on every tab or
 * focus change, and with hundreds of tabs open only the tabs whose own
 * props changed (the one activated, the one deactivated) render again. The
 * strip passes stable handlers, so equal props mean an equal tab.
 */
export const TabItem = memo(TabItemView, sameTabItemProps);

function TabItemView({
  tab,
  active,
  tabStop,
  enter,
  closing,
  label,
  closeLabel,
  onActivate,
  onFocusTab,
  onOpenMenu,
  onClose,
  onExited,
  dragSubject,
  shiftX = 0,
  onDragPointerDown,
}: {
  tab: CenterTab;
  active: boolean;
  tabStop: boolean;
  enter: boolean;
  closing: boolean;
  label: string;
  closeLabel: string;
  onActivate: (tab: CenterTab) => void;
  onFocusTab: (tabId: string) => void;
  onOpenMenu: (
    event: React.MouseEvent<HTMLElement> | React.KeyboardEvent<HTMLElement>,
    tabId: string,
  ) => void;
  onClose: (e: React.SyntheticEvent, tab: CenterTab) => void;
  onExited: (tab: CenterTab) => void;
  dragSubject: TabDragSubject;
  shiftX?: number;
  onDragPointerDown: (
    subject: TabDragSubject,
    event: React.PointerEvent<HTMLElement>,
  ) => void;
}) {
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  // 入场动画只在挂载那一次播；播完摘掉 class（.tabEnter 的 overflow:hidden
  // 不能留着，否则会裁掉活动 tab 的 fillet）。
  const [entering, setEntering] = useState(enter);
  return (
    <div
      className={`${styles.tab} ${active ? styles.tabActive : ""} ${entering ? styles.tabEnter : ""} ${closing ? styles.tabExit : ""}`}
      style={shiftStyle(shiftX)}
      // Read by freezeStripWidths: a tab mid-exit must keep its shrinking
      // width, not be pinned to the width it had when the freeze ran.
      data-tab-closing={closing || undefined}
      onAnimationEnd={(e) => {
        if (e.target !== e.currentTarget) return;
        if (closing) onExited(tab);
        else setEntering(false);
      }}
      data-tip={tab.kind === "file" ? tab.path : tab.kind === "web" ? readableUrl(tab.url) : label}
      onClick={() => onActivate(tab)}
      onMouseEnter={() => iconRef.current?.startAnimation?.()}
      onMouseLeave={() => iconRef.current?.stopAnimation?.()}
      // Middle-click closes (browser convention). preventDefault on
      // mousedown stops the autoscroll cursor; the close itself
      // fires on auxclick.
      onMouseDown={(e) => {
        if (e.button === 1) e.preventDefault();
      }}
      onPointerDown={(event) => onDragPointerDown(dragSubject, event)}
      onAuxClick={(e) => {
        if (e.button === 1) {
          e.preventDefault();
          onClose(e, tab);
        }
      }}
    >
      <div
        className={styles.tabTarget}
        role="tab"
        data-tab-id={tab.id}
        aria-selected={active}
        aria-label={label}
        tabIndex={tabStop ? 0 : -1}
        onFocus={() => onFocusTab(tab.id)}
        onContextMenu={(e) => onOpenMenu(e, tab.id)}
        onKeyDown={(e) => {
          if (e.shiftKey && e.key === "F10") {
            onOpenMenu(e, tab.id);
            return;
          }
          if (e.key !== "Enter" && e.key !== " ") return;
          e.preventDefault();
          onActivate(tab);
        }}
      >
        <span className={styles.tabIcon} aria-hidden="true">
          <TabIcon tab={tab} size={14} sessionIcon={<MessageCircleIcon ref={iconRef} size={14} />} />
        </span>
        <span className={styles.tabName}>{label}</span>
      </div>
      {tab.dirty ? (
        <span className={styles.tabDirtyDot} aria-hidden="true">
          {/* 8px round marker via currentColor — no text glyph */}
          <span
            style={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              background: "currentColor",
            }}
          />
        </span>
      ) : null}
      <button
        type="button"
        className={styles.tabClose}
        aria-label={closeLabel}
        data-tip={closeLabel}
        tabIndex={active ? 0 : -1}
        onPointerDown={(event) => event.stopPropagation()}
        onMouseDown={(event) => event.stopPropagation()}
        onClick={(event) => onClose(event, tab)}
      >
        <X size={14} />
      </button>
    </div>
  );
}

/** Offscreen template for a pane grip's drag; shares the strip tab styling. */
export function PaneDragLabel({ tab }: { tab: CenterTab }) {
  const { t, text } = useTranslation();
  return <span data-pane-drag-label hidden style={{ display: "none" }} className={styles.tab}>
    <span className={styles.tabTarget}>
      <CompoundMemberIcon tab={tab} animate={false} />
      <span className={styles.tabName}>{labelOf(tab, t, text)}</span>
    </span>
    <span className={styles.tabClose} aria-hidden="true"><X size={12} /></span>
  </span>;
}
