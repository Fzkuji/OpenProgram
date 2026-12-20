"use client";

import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type {
  ForwardRefExoticComponent,
  ReactNode,
  RefAttributes,
} from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { RefreshCw } from "lucide-react";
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
  sidebarNavActionClass,
  sidebarNavIconClass,
  sidebarNavItemClass,
  sidebarNavLabelClass,
} from "./nav-classes";
import { MovesOn } from "./moves";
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
  return (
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
        " rail-row relative isolate " +
        className +
        (active ? " text-nav-color-hover" : "")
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
      {active ? <i aria-hidden="true" data-flip="place" data-flip-size="" data-flip-carry="over"
        className="pointer-events-none absolute -inset-px -z-1 rounded-(--ui-list-radius) bg-bg-hover" /> : null}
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
      {badge ? <span aria-hidden="true" className={styles.navBadge}>{badge}</span> : null}
    </Link>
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
    || pathname.startsWith("/mcp") || pathname.startsWith("/programs")) return "ability";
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
      else if (kind === "plugins" || kind === "skills" || kind === "programs") setAbilityHref(`/${kind}`);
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
      href: "/chats",
      id: "navHistory",
      active: active === "history",
      label: t("nav.history"),
      icon: HistoryIcon,
      prefetch: "history",
    },
  ];

  const refreshAction = (
    <span
      className={
        sidebarNavActionClass +
        " inline-flex size-(--ui-button-h-xs) items-center justify-center rounded-xs" +
        " [transition:background_0.15s,color_0.15s,opacity_0.15s]" +
        " hover:bg-bg-hover hover:text-text-bright hover:!opacity-100" +
        " active:bg-bg-tertiary" +
        (refreshing || refreshDone ? " !opacity-100" : "") +
        (refreshDone ? " !text-[color:var(--status-refresh-done)]" : "")
      }
      onClick={(event) => {
        event.preventDefault();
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
          size={16}
          strokeWidth={2}
          className={refreshing ? "animate-spin-refresh" : ""}
        />
      )}
    </span>
  );

  // A quiet number: how many Inbox items need the user; nothing at zero.
  const inboxCount = inbox.length > 0 ? (
    <span className="ml-auto text-fs-xs text-text-muted" aria-label={text(`${inbox.length} need you`, `${inbox.length} 项等你处理`)}>
      {inbox.length > 99 ? "99+" : inbox.length}
    </span>
  ) : undefined;

  return (
    <div className="flex flex-col gap-px shrink-0 px-[8px] pt-px">
      <MovesOn form={active} only="[data-flip='place']" />
      {items.map((item) => (
        <SidebarNavLink
          line={line}
          key={item.id}
          {...item}
          onPick={onPick}
          badge={item.id === "navTasks" && inbox.length ? (inbox.length > 99 ? "99+" : String(inbox.length)) : undefined}
          action={item.id === "navAbility" ? refreshAction : item.id === "navTasks" ? inboxCount : undefined}
        />
      ))}
    </div>
  );
});
