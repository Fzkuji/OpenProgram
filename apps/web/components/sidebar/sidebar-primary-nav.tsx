"use client";

import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type {
  ForwardRefExoticComponent,
  ReactNode,
  RefAttributes,
} from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { LayoutGroup } from "framer-motion";
import { RefreshCw } from "lucide-react";
import { ActivePill, HoverTrack } from "@/components/ui/active-pill";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import {
  type AnimatedNavIconHandle,
  type AnimatedNavIconProps,
  BotIcon,
  CpuIcon,
  BlocksIcon,
  CalendarDaysIcon,
  HistoryIcon,
} from "../animated-icons";
import { useTranslation } from "@/lib/i18n";
import { refreshFunctionsList } from "@/lib/abilities/functions-actions";
import { useChanged } from "@/lib/net/ws/changes";
import { usePendingInbox } from "@/lib/agents/pending-inbox";
import { prefetchPage, prefetchPagesWhenIdle, type PrefetchPage } from "@/lib/abilities/page-prefetch";
import { onStartupReady } from "@/lib/net/startup-ready";
import {
  SIDEBAR_ROW_ACTION_ICON,
  sidebarNavIconClass,
  sidebarNavItemClass,
  sidebarNavLabelClass,
  sidebarProjectActionClass,
} from "./nav-classes";
import styles from "./sidebar.module.css";

type NavIcon = ForwardRefExoticComponent<
  AnimatedNavIconProps & RefAttributes<AnimatedNavIconHandle>
>;

function SidebarNavLink({
  href,
  id,
  active,
  label,
  icon: Icon,
  className = "",
  action,
  trailingButton,
  contextMenu,
  badge,
  prefetch,
  onPick,
  line,
}: {
  href: string;
  id: string;
  active: boolean;
  label: string;
  icon: NavIcon;
  className?: string;
  action?: ReactNode;
  /** Interactive sibling button placed beside `<Link>` (never nested inside `<a>`). */
  trailingButton?: ReactNode;
  /** Optional right-click menu items when the item collapses to an icon in wide mode. */
  contextMenu?: ReactNode;
  /** A count on the icon's corner, where the row shows its icon alone. */
  badge?: string;
  /** The page whose first reads start when the pointer or focus arrives. */
  prefetch?: PrefetchPage;
  /** Light this link before its route commits. */
  onPick?: (href: string) => void;
  /** On the wide sidebar's line, not in the column. */
  line?: boolean;
}) {
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  const link = (
    <Link
      href={href}
      prefetch={false}
      onClick={(event) => {
        // A plain click navigates here; one with a modifier opens elsewhere.
        if (event.defaultPrevented || event.button !== 0
          || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        onPick?.(href);
      }}
      className={
        sidebarNavItemClass +
        " rail-row relative " +
        className +
        (active ? " " + styles.hasPill + " text-nav-color-hover" : "")
      }
      id={id}
      data-flip={`link:${id}`}
      data-flip-carry={line ? undefined : "row"}
      onMouseEnter={() => {
        iconRef.current?.startAnimation?.();
        if (prefetch) void prefetchPage(prefetch);
      }}
      onFocus={() => { if (prefetch) void prefetchPage(prefetch); }}
      onMouseLeave={() => iconRef.current?.stopAnimation?.()}
    >
      {active ? <ActivePill layoutId="sidebar-nav-active" className="bg-bg-selected" /> : null}
      <span className={sidebarNavIconClass}>
        <Icon ref={iconRef} size={20} aria-hidden="true" />
      </span>
      {/* What follows the icon is laid out at the open sidebar's width in
          both states and fades with it (styles/base/layout.css .rail-row):
          a row with an action keeps the label and the action together. */}
      {action ? (
        <span className="sidebar-nav-text flex min-w-0 items-center gap-[12px]" data-flip={`label:${id}`}>
          <span className={sidebarNavLabelClass}>{label}</span>
          {action}
        </span>
      ) : (
        <span className={sidebarNavLabelClass} data-flip={`label:${id}`}>{label}</span>
      )}
      {badge ? <span aria-hidden="true" className={styles.navBadge + " hidden"}>{badge}</span> : null}
    </Link>
  );
  if (line && contextMenu) {
    return (
      <ContextMenu>
        <ContextMenuTrigger asChild>{link}</ContextMenuTrigger>
        <ContextMenuContent>{contextMenu}</ContextMenuContent>
      </ContextMenu>
    );
  }
  if (!trailingButton || line) return link;
  return (
    <div className="group/navrow relative flex items-center">
      {link}
      {trailingButton}
    </div>
  );
}

/** How many links there are. */
export const NAV_LINKS = 5;

/** Which of the fixed links a route belongs to ("" for none). */
type NavSection = "tasks" | "agents" | "ability" | "applications" | "history" | "";

export function navSectionFor(pathname: string): NavSection {
  if (pathname.startsWith("/tasks")) return "tasks";
  if (pathname.startsWith("/agents")) return "agents";
  if (pathname.startsWith("/skills") || pathname.startsWith("/plugins")
    || pathname.startsWith("/mcp") || pathname.startsWith("/knowledge") || pathname.startsWith("/programs")) return "ability";
  if (pathname.startsWith("/applications")) return "applications";
  if (pathname.startsWith("/chats") || pathname.startsWith("/projects")
    || pathname.startsWith("/memory") || pathname.startsWith("/history")) return "history";
  return "";
}

/** Follows the route and passes on only what the links draw from it: which
 *  one is active and where the Ability link goes. A navigation that changes
 *  neither (Settings, one chat to another) leaves the links as they are. */
export function SidebarPrimaryNav({ line = false }: { line?: boolean }) {
  // shell-route: the active link is drawn from the route; this leaf is all that renders on a navigation.
  const pathname = usePathname();
  // The route changes once the page it opens is ready, so a link lit from
  // the route lit only then. The link a click picked is lit in the click's
  // own frame; the pick stands until the route changes.
  const [pick, setPick] = useState<{ section: NavSection; over: string } | null>(null);
  const routeRef = useRef(pathname);
  useLayoutEffect(() => { routeRef.current = pathname; }, [pathname]);
  const onPick = useCallback((href: string) => {
    setPick({ section: navSectionFor(href), over: routeRef.current });
  }, []);
  const active = pick && pick.over === pathname ? pick.section : navSectionFor(pathname);
  const [abilityHref, setAbilityHref] = useState("/programs");
  useEffect(() => {
    try {
      const kind = sessionStorage.getItem("op.ability.kind");
      if (kind === "mcp") setAbilityHref("/mcp");
      else if (kind === "plugins" || kind === "skills" || kind === "programs" || kind === "knowledge") setAbilityHref(`/${kind}`);
    } catch { /* ignore */ }
  }, [pathname]);
  return <PrimaryNavLinks line={line} active={active} abilityHref={abilityHref} onPick={onPick} />;
}

const PrimaryNavLinks = memo(function PrimaryNavLinks({ line, active, abilityHref, onPick }: { line: boolean; active: NavSection; abilityHref: string; onPick: (href: string) => void }) {
  const { t, text } = useTranslation();
  // What always-on Agents and scheduled tasks left for the user (the Tasks page's Inbox).
  const { items: inbox } = usePendingInbox();
  const [refreshing, setRefreshing] = useState(false);
  const [refreshDone, setRefreshDone] = useState(false);
  const navGroupRef = useRef<HTMLDivElement>(null);
  const refreshSvgRef = useRef<SVGSVGElement>(null);

  // The Worker's `programs:changed` frame refreshes the function list
  // (lib/net/ws/use-ws.ts); `useChanged` reads it once more after the socket
  // comes back, since a frame sent while it was down is lost.
  useChanged("programs", () => refreshFunctionsList());

  // Wait until startup's live session list arrives (or fallback timer) so
  // background page reads don't compete with initial sidebar + chat loading.
  useEffect(() => {
    let stopPrefetch: (() => void) | null = null;
    const cancelWait = onStartupReady(() => {
      stopPrefetch = prefetchPagesWhenIdle();
    });
    return () => {
      cancelWait();
      stopPrefetch?.();
    };
  }, []);

  function doRefresh() {
    if (refreshing) return;
    setRefreshing(true);
    void refreshFunctionsList();
    const svg = refreshSvgRef.current;
    if (!svg) {
      setTimeout(() => {
        setRefreshing(false);
        setRefreshDone(true);
        setTimeout(() => setRefreshDone(false), 800);
      }, 600);
      return;
    }
    const finish = () => {
      svg.removeEventListener("animationend", finish);
      setRefreshing(false);
      setRefreshDone(true);
      setTimeout(() => setRefreshDone(false), 800);
    };
    svg.addEventListener("animationend", finish);
    setTimeout(() => setRefreshing(false), 1200);
  }

  const items: Array<{
    href: string;
    id: string;
    active: boolean;
    label: string;
    icon: NavIcon;
    className?: string;
    prefetch?: PrefetchPage;
  }> = [
    {
      href: "/tasks",
      id: "navTasks",
      active: active === "tasks",
      label: t("nav.tasks"),
      icon: CalendarDaysIcon,
      prefetch: "tasks",
    },
    {
      href: "/agents",
      id: "navAgents",
      active: active === "agents",
      label: t("nav.agents"),
      icon: BotIcon,
      prefetch: "agents",
    },
    {
      href: abilityHref,
      id: "navAbility",
      active: active === "ability",
      label: t("nav.ability"),
      icon: CpuIcon,
      prefetch: abilityHref.slice(1) as PrefetchPage,
    },
    {
      href: "/applications",
      id: "navApplications",
      active: active === "applications",
      label: text("Applications", "应用"),
      icon: BlocksIcon,
      prefetch: "applications",
    },
    {
      href: "/history",
      id: "navHistory",
      active: active === "history",
      label: t("nav.history"),
      icon: HistoryIcon,
      prefetch: "history",
    },
  ];

  const refreshAction = (
    <button
      type="button"
      className={
        sidebarProjectActionClass +
        " rail-open-only sidebar-nav-action absolute right-(--ui-list-action-inset) top-1/2 z-[3] -translate-y-1/2" +
        " cursor-pointer bg-transparent text-nav-color opacity-0" +
        " [transition:background_0.15s,color_0.15s,opacity_0.15s]" +
        " group-hover/navrow:opacity-60 focus-visible:opacity-100 focus-visible:outline-none" +
        " hover:text-text-bright hover:!opacity-100 active:bg-bg-tertiary" +
        (refreshing || refreshDone ? " !opacity-100" : "") +
        (refreshDone ? " !text-[color:var(--status-refresh-done)]" : "")
      }
      onClick={(event) => {
        event.stopPropagation();
        doRefresh();
      }}
      data-tip={t("sidebar.refresh")}
      aria-label={t("sidebar.refresh")}
    >
      {refreshDone ? (
        <span aria-hidden="true">&#10003;</span>
      ) : (
        <RefreshCw
          ref={refreshSvgRef}
          size={SIDEBAR_ROW_ACTION_ICON}
          strokeWidth={2}
          className={refreshing ? "animate-spin-refresh" : ""}
        />
      )}
    </button>
  );

  // A quiet number: how many Inbox items need the user; nothing at zero.
  const inboxCount = inbox.length > 0 ? (
    <span className="ml-auto text-fs-xs text-text-muted" aria-label={text(`${inbox.length} need you`, `${inbox.length} 项需要你处理`)}>
      {inbox.length > 99 ? "99+" : inbox.length}
    </span>
  ) : undefined;

  return (
    <LayoutGroup id="sidebar-primary-nav">
      <div
        ref={navGroupRef}
        className={styles.navGroup + " relative isolate flex flex-col gap-px shrink-0 px-[8px] pt-px"}
      >
        <HoverTrack
          containerRef={navGroupRef}
          itemSelector="a.ui-list-item, div.ui-list-item"
          isSuppressed={(row) => row.classList.contains(styles.hasPill)}
        />
        {items.map((item) => (
          <SidebarNavLink
            line={line}
            key={item.id}
            {...item}
            onPick={onPick}
            badge={item.id === "navTasks" && inbox.length ? (inbox.length > 99 ? "99+" : String(inbox.length)) : undefined}
            action={item.id === "navTasks" ? inboxCount : undefined}
            trailingButton={item.id === "navAbility" ? refreshAction : undefined}
            contextMenu={item.id === "navAbility" ? (
              <ContextMenuItem onSelect={() => doRefresh()} disabled={refreshing}>
                <MenuRow glyph="refresh" label={t("sidebar.refresh")} />
              </ContextMenuItem>
            ) : undefined}
          />
        ))}
      </div>
    </LayoutGroup>
  );
});
