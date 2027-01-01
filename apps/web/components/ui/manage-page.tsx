"use client";

/**
 * Shared chrome for OpenProgram management pages such as /skills, /mcp,
 * /plugins and /scheduler.
 *
 * Before this, each page hand-rolled its own topbar, tab pills, action
 * buttons and list rows; the same 64px bar existed three times with
 * three different button styles. These two components + the sibling
 * CSS module are the ONLY shared pieces — anything page-specific
 * (mcp's server rail, plugins' dialogs, skills' discovery) stays put.
 */

import type {
  ForwardRefExoticComponent,
  KeyboardEvent,
  ReactNode,
  RefAttributes,
  RefObject,
} from "react";
import { useEffect, useRef } from "react";

import type {
  AnimatedNavIconHandle,
  AnimatedNavIconProps,
} from "@/components/animated-icons";

import { cn } from "@/lib/utils";
import { PageTitleContext } from "@/lib/layout/phone-route";
import { Button } from "@/components/ui/button";
import { HoverTip } from "@/components/ui/tooltip";
import { isManageActionIcon } from "./manage-action-icon";
import { CAPSULE_GROOVE, CAPSULE_OPTION, CAPSULE_SCROLLER, CHOSEN_OPTION, SECTION_BAR, SECTION_GROOVE, SECTION_OPTION } from "./capsule";
import { SlidingThumb } from "./sliding-thumb";
import { useSectionEnter } from "./section-slide";
import { PhoneDrawerButton } from "@/components/layout/phone-drawer-button";
import styles from "./manage-page.module.css";

export { styles as managePageStyles };

/** Unified header toolbar search width shared across all ManagePage surfaces. */
export const MANAGE_HEADER_SEARCH =
  "min-w-[96px] flex-1 min-[761px]:flex-none min-[761px]:min-w-[140px] min-[761px]:w-[clamp(150px,24vw,280px)] min-[761px]:max-w-[280px]";

/** Find the horizontal scroll container that actually scrolls a tab row
 *  (SECTION_BAR or ManageSubnav's scroller, not the w-fit groove inside it). */
function findHorizontalScroller(el: HTMLElement): HTMLElement | null {
  const marked = el.closest<HTMLElement>("[data-section-bar], [data-capsule-scroller]");
  if (marked) return marked;
  for (let cur = el.parentElement; cur; cur = cur.parentElement) {
    if (cur.scrollWidth > cur.clientWidth) {
      const overflowX = typeof getComputedStyle === "function" ? getComputedStyle(cur).overflowX : "";
      if (overflowX === "auto" || overflowX === "scroll") return cur;
    }
  }
  return el.parentElement;
}

/** Tracks horizontal overflow on a scrollable capsule container and writes
 *  `data-fade="left" | "right" | "both"` so edges fade only when clipped. */
function useHorizontalOverflowFade(ref: RefObject<HTMLDivElement | null>, dep: string) {
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const sync = () => {
      const overflow = el.scrollWidth - el.clientWidth;
      let nextFade: string | undefined;
      if (overflow > 1) {
        const left = el.scrollLeft > 1;
        const right = el.scrollLeft < overflow - 1;
        if (left && right) nextFade = "both";
        else if (left) nextFade = "left";
        else if (right) nextFade = "right";
      }
      if (nextFade === el.dataset.fade) return;
      if (nextFade) el.dataset.fade = nextFade;
      else delete el.dataset.fade;
    };
    el.addEventListener("scroll", sync, { passive: true });
    // Let ResizeObserver's initial post-layout delivery perform the first sync
    // instead of forcing a synchronous layout read inside useEffect on mount.
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(sync);
    if (observer) {
      observer.observe(el);
      if (el.firstElementChild) observer.observe(el.firstElementChild);
    } else {
      sync();
    }
    return () => {
      el.removeEventListener("scroll", sync);
      observer?.disconnect();
    };
  }, [ref, dep]);
}

export type ManageTabIcon = ForwardRefExoticComponent<
  AnimatedNavIconProps & RefAttributes<AnimatedNavIconHandle>
>;

export interface ManageTab {
  id: string;
  label: string;
  /** Optional trailing count: a quiet number after the label. A pill would
   *  weigh the option's right side and pull it off centre under the face. */
  count?: number;
  /** Optional pqoqubbw animated icon; hover is driven by the pill. */
  icon?: ManageTabIcon;
}

function ManageTabButton({
  tab,
  active,
  tabIndex,
  onClick,
  onKeyDown,
  secondary = false,
  id,
  ariaControls,
}: {
  tab: ManageTab;
  active: boolean;
  tabIndex: number;
  onClick: () => void;
  onKeyDown?: (event: KeyboardEvent<HTMLButtonElement>) => void;
  secondary?: boolean;
  id?: string;
  ariaControls?: string;
}) {
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  // Narrow tab rows scroll horizontally; center the selected tab inside its
  // scrollable bar/scroller ancestor without scrolling the page vertically.
  useEffect(() => {
    const button = buttonRef.current;
    if (!active || !button) return;
    const scroller = findHorizontalScroller(button);
    if (!scroller) return;
    // Batch all geometry reads before deciding whether scrollLeft needs a write
    // so non-overflowing bars and already-centered tabs never trigger reflow.
    const maxScroll = scroller.scrollWidth - scroller.clientWidth;
    if (maxScroll <= 0) return;
    const currentScroll = scroller.scrollLeft;
    const b = button.getBoundingClientRect();
    const s = scroller.getBoundingClientRect();
    const target = currentScroll + (b.left - s.left) - (s.width - b.width) / 2;
    const clamped = Math.max(0, Math.min(maxScroll, target));
    if (Math.abs(clamped - currentScroll) >= 0.5) {
      scroller.scrollLeft = clamped;
    }
  }, [active]);
  const Icon = tab.icon;
  return (
    <button
      ref={buttonRef}
      type="button"
      id={id}
      role="tab"
      aria-selected={active}
      aria-controls={ariaControls}
      tabIndex={tabIndex}
      onClick={onClick}
      onKeyDown={onKeyDown}
      onMouseEnter={() => iconRef.current?.startAnimation?.()}
      onMouseLeave={() => iconRef.current?.stopAnimation?.()}
      className={secondary ? CAPSULE_OPTION : SECTION_OPTION}
    >
      {Icon ? (
        <span className="inline-flex size-4 shrink-0 items-center justify-center max-[760px]:hidden" aria-hidden>
          <Icon ref={iconRef} size={16} />
        </span>
      ) : null}
      <span>{tab.label}</span>
      {tab.count !== undefined && <span className={styles.tabCountQuiet}>{tab.count}</span>}
    </button>
  );
}

export interface ManageAction {
  label: string;
  onClick: () => void;
  /** 16px leading icon: a pqoqubbw component or a lucide node. */
  icon?: ManageTabIcon | ReactNode;
  /** Icon-only square button; label becomes the tooltip. */
  iconOnly?: boolean;
  /** Primary = the page's main call to action (New / Add / Install). */
  primary?: boolean;
  disabled?: boolean;
}

function ManageActionButton({ a }: { a: ManageAction }) {
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  const Icon = isManageActionIcon(a.icon) ? a.icon as ManageTabIcon : null;
  const button = (
    <Button
      size={a.iconOnly ? "icon" : "default"}
      variant={a.primary ? "default" : "elevated"}
      onClick={a.onClick}
      disabled={a.disabled}
      aria-label={a.iconOnly ? a.label : undefined}
      onMouseEnter={() => iconRef.current?.startAnimation?.()}
      onMouseLeave={() => iconRef.current?.stopAnimation?.()}
    >
      {Icon ? <Icon ref={iconRef} size={16} /> : a.icon as ReactNode}
      {!a.iconOnly && a.label}
    </Button>
  );
  return a.iconOnly ? <HoverTip label={a.label}>{button}</HoverTip> : button;
}

/**
 * Outer frame of every top-level management page (Agents, Abilities,
 * Applications, History, Tasks): the shell's `.main` column plus the
 * full-height flex view. Pages render a ManagePageHeader as the first
 * child so all of them start at the same width, height and padding.
 */
export function ManagePage({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <div className="main" style={{ minWidth: 0, overflow: "hidden" }}>
      <div className={cn(styles.view, className)}>{children}</div>
    </div>
  );
}

/** Quiet count / status text shown before the header's search and actions. */
export function ManageSummary({ children }: { children: ReactNode }) {
  return <span className={styles.headerSummary} aria-live="polite">{children}</span>;
}

/**
 * One empty / first-run state for every management page: a framed icon,
 * a heading, one line of explanation and an optional call to action.
 * `compact` drops the vertical centering for empty states inside a list.
 */
export function ManageEmptyState({
  icon,
  title,
  description,
  action,
  compact = false,
  dense = false,
  children,
}: {
  icon?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  compact?: boolean;
  /** Inside a card's list: a small round icon and tight padding. */
  dense?: boolean;
  children?: ReactNode;
}) {
  return (
    <div className={cn(styles.emptyState, compact && styles.emptyStateCompact, dense && styles.emptyStateDense)}>
      {icon && <span className={styles.emptyIcon} aria-hidden>{icon}</span>}
      <h2 className={styles.emptyTitle}>{title}</h2>
      {description && <p className={styles.emptyDescription}>{description}</p>}
      {action && <div className={styles.emptyAction}>{action}</div>}
      {children}
    </div>
  );
}

/** Icon-only row action (pause, delete, ...): a ghost Button with a tooltip. */
export function ManageIconButton({
  label,
  tooltip,
  onClick,
  children,
  disabled,
  danger = false,
}: {
  /** Accessible name; include the target ("Pause Daily brief"). */
  label: string;
  /** Short hover text; defaults to the accessible name. */
  tooltip?: string;
  onClick: () => void;
  children: ReactNode;
  disabled?: boolean;
  danger?: boolean;
}) {
  return (
    <HoverTip label={tooltip ?? label}>
      <Button
        variant="ghost"
        size="icon-xs"
        className={cn("text-text-secondary", danger && "hover:text-destructive")}
        onClick={onClick}
        disabled={disabled}
        aria-label={label}
      >
        {children}
      </Button>
    </HoverTip>
  );
}

/**
 * The 64px page header: title, optional tab pills, right-aligned custom
 * toolbar content and actions. Every consumer renders the same element
 * tree so heights, gaps and button styling do not drift.
 */
export function ManagePageHeader({
  title,
  railToggle,
  tabs,
  activeTab,
  onTabChange,
  toolbar,
  tabLabel,
  panelId,
  actions = [],
}: {
  title: string;
  /** The page's <RailToggle>, shown before the title. */
  railToggle?: ReactNode;
  tabs?: ManageTab[];
  activeTab?: string;
  onTabChange?: (id: string) => void;
  toolbar?: ReactNode;
  tabLabel?: string;
  panelId?: string;
  actions?: ManageAction[];
}) {
  function moveTab(event: React.KeyboardEvent<HTMLButtonElement>, index: number) {
    if (!tabs || !onTabChange) return;
    let next = index;
    if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
    else if (event.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = tabs.length - 1;
    else return;
    event.preventDefault();
    onTabChange(tabs[next].id);
    event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>("button[role=tab]")[next]?.focus();
  }

  const sectioned = Boolean(tabs && tabs.length > 0);
  // The sections are often routes of their own, so this header is drawn anew
  // on each change; the switch remembers itself by its sections' names.
  const memory = tabs?.map((tb) => tb.id).join("|");
  const bar = useRef<HTMLDivElement>(null);
  useSectionEnter(memory, tabs?.findIndex((tb) => tb.id === activeTab) ?? -1, () => {
    const after: Element[] = [];
    for (let next = bar.current?.nextElementSibling; next; next = next.nextElementSibling) after.push(next);
    return after;
  });
  return (
    <>
      <div data-manage-topbar="" className={cn(styles.topbar, railToggle !== undefined && styles.topbarWithToggle, sectioned && styles.topbarSectioned)}>
        {/* Phone only: the sidebar drawer's button (layout/phone-shell.tsx). */}
        <PhoneDrawerButton />
        <PageTitleContext.Provider value={title}>{railToggle}</PageTitleContext.Provider>
        <span className={styles.title}>{title}</span>
        {(toolbar || actions.length > 0) && (
          <div className={styles.toolbar}>
            {toolbar}
            {actions.map((a) => (
              <ManageActionButton key={a.label} a={a} />
            ))}
          </div>
        )}
      </div>
      {/* The page's sections: a switch centred on the line under the header. */}
      {sectioned && tabs && (
        <div ref={bar} data-section-bar="" className={SECTION_BAR}>
          <div className={SECTION_GROOVE} role="tablist" aria-label={tabLabel}>
            {tabs.map((tb, index) => (
              <ManageTabButton
                key={tb.id}
                tab={tb}
                active={activeTab === tb.id}
                tabIndex={activeTab === tb.id ? 0 : -1}
                onClick={() => onTabChange?.(tb.id)}
                onKeyDown={(event) => moveTab(event, index)}
                id={panelId ? `${panelId}-tab-${tb.id}` : undefined}
                ariaControls={panelId}
              />
            ))}
            <SlidingThumb selector={CHOSEN_OPTION} memory={memory} />
          </div>
        </div>
      )}
    </>
  );
}

/**
 * Slim inner row for a page embedded in a hub (no second 64px title): a
 * view or filter switch in a button-tall capsule groove, a summary and an action.
 */
export function ManageSubnav({
  tabs,
  activeTab,
  onTabChange,
  summary,
  action,
  end,
  ariaLabel,
  panelId,
  className,
}: {
  tabs: ManageTab[];
  activeTab: string;
  onTabChange: (id: string) => void;
  summary?: ReactNode;
  action?: ManageAction;
  /** A control at the row's end, after the summary (a view switch). */
  end?: ReactNode;
  ariaLabel: string;
  panelId: string;
  /** Extra class on the bar, e.g. to sit flush inside a padded page body. */
  className?: string;
}) {
  function moveTab(event: React.KeyboardEvent<HTMLButtonElement>, index: number) {
    let next = index;
    if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
    else if (event.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = tabs.length - 1;
    else return;
    event.preventDefault();
    onTabChange(tabs[next].id);
    event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>("button[role=tab]")[next]?.focus();
  }

  const scrollerRef = useRef<HTMLDivElement>(null);
  useHorizontalOverflowFade(scrollerRef, activeTab);

  return (
    <div className={cn(styles.subnav, className)}>
      <div
        ref={scrollerRef}
        data-capsule-scroller=""
        role="tablist"
        aria-label={ariaLabel}
        className={cn(CAPSULE_SCROLLER, styles.subnavScroller)}
      >
        <div className={CAPSULE_GROOVE} role="presentation">
          {tabs.map((tb, index) => (
            <ManageTabButton
              key={tb.id}
              tab={tb}
              active={activeTab === tb.id}
              tabIndex={activeTab === tb.id ? 0 : -1}
              onClick={() => onTabChange(tb.id)}
              onKeyDown={(event) => moveTab(event, index)}
              secondary
              id={`${panelId}-tab-${tb.id}`}
              ariaControls={panelId}
            />
          ))}
          <SlidingThumb selector={CHOSEN_OPTION} />
        </div>
      </div>
      {(summary !== undefined || action || end) && (
        <div className={styles.subnavEnd}>
          {summary !== undefined && (
            <div className={styles.subnavSummary} aria-live="polite">{summary}</div>
          )}
          {action && <ManageActionButton a={action} />}
          {end}
        </div>
      )}
    </div>
  );
}

/**
 * One manageable item. `icon` is a 16px node (animated-icons or
 * lucide), `meta` holds badges shown next to the name, `actions`
 * holds the trailing controls (a Switch, buttons, ...).
 */
export function ManageRow({
  handle,
  icon,
  name,
  description,
  meta,
  count,
  actions,
  onClick,
  className,
}: {
  /** A control before the icon that stays in the accessibility tree (a
   *  drag handle a keyboard can pick up), unlike the decorative icon. */
  handle?: ReactNode;
  icon?: ReactNode;
  name: ReactNode;
  description?: ReactNode;
  meta?: ReactNode;
  count?: ReactNode;
  actions?: ReactNode;
  onClick?: () => void;
  className?: string;
}) {
  const content = (
    <>
      {handle !== undefined && <span className="-mx-1.5 inline-flex shrink-0">{handle}</span>}
      {icon !== undefined && <span className={styles.rowIcon} aria-hidden>{icon}</span>}
      <div className={styles.rowMain}>
        {/* On a phone, badges that do not fit beside the name go below it. */}
        <div className={`${styles.rowName} max-[760px]:flex-wrap`}>
          <span className={styles.rowLabel}>{name}</span>
          {meta}
        </div>
        {description && <div className={styles.rowDesc}>{description}</div>}
      </div>
      {count !== undefined && <span className={styles.rowCount}>{count}</span>}
    </>
  );
  return (
    <div
      className={cn(styles.row, !onClick && styles.rowStatic, className)}
    >
      {onClick ? (
        <button type="button" className={styles.rowOpen} onClick={onClick}>{content}</button>
      ) : content}
      {actions && (
        <div className={styles.rowActions}>
          {actions}
        </div>
      )}
    </div>
  );
}

/** Shared card anatomy for Plugin, Skill, and MCP discovery catalogs. */
export function ManageCatalogCard({
  icon,
  title,
  subtitle,
  description,
  meta,
  status,
  actions,
}: {
  icon?: ReactNode;
  title: ReactNode;
  subtitle?: ReactNode;
  description?: ReactNode;
  meta?: ReactNode;
  status?: ReactNode;
  actions: ReactNode;
}) {
  return (
    <article className={styles.catalogCard}>
      <div className={styles.catalogHeader}>
        {icon && <span className="shrink-0 text-text-secondary">{icon}</span>}
        <div className={styles.catalogTitles}>
          <div className={styles.catalogTitle}>{title}</div>
          {subtitle && <div className={styles.catalogSubtitle}>{subtitle}</div>}
        </div>
        {status && <div className={styles.catalogStatus}>{status}</div>}
      </div>
      {description && <div className={styles.catalogDescription}>{description}</div>}
      <div className={styles.catalogFooter}>
        <div className={styles.catalogMeta}>{meta}</div>
        <div className={styles.catalogActions}>{actions}</div>
      </div>
    </article>
  );
}
