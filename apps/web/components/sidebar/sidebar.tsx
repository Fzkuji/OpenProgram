"use client";

/**
 * Left Sidebar — React port of apps/web/public/html/_sidebar.html +
 * apps/web/public/js/shared/sidebar.js.
 *
 * Re-uses the existing global CSS classes from
 *   apps/web/app/styles/02-sidebar.css   (sidebar / nav / fav / footer)
 *   apps/web/app/styles/03-settings.css  (conv-item)
 * so visual parity with the legacy template is exact.
 *
 * Data sources (this slice):
 *   - the conversation list comes from `useSessionStore` (store.conversations,
 *     fed by the runtime-bridge via conv-store-mirror).
 *
 * This shell owns collapse state and new-chat behavior. Fixed navigation and
 * its refresh action live in `sidebar-primary-nav.tsx`, the pinned programs
 * under it in `sessions/favorites-list.tsx`.
 */

import { memo, useCallback, useEffect, useLayoutEffect, useState, useRef } from "react";
import {
  type AnimatedNavIconHandle,
  PanelLeftCloseIcon,
  PanelLeftOpenIcon,
  PlusIcon,
  SearchIcon,
} from "../animated-icons";
import { usePathname } from "next/navigation";
import { motion } from "framer-motion";
import { useTranslation } from "@/lib/i18n";
import { activateOnKey } from "@/lib/utils";
import { HoverTrack } from "@/components/ui/active-pill";
import { UserMenuFooter } from "../user-menu-footer";
import { SessionDetail } from "./sessions/session-detail";
import { SessionsList } from "./sessions/sessions-list";
import { FavoritesList } from "./sessions/favorites-list";
import {
  sidebarNavIconClass,
  sidebarNavItemClass,
  sidebarNavLabelClass,
  sidebarToggleClass,
} from "./nav-classes";
import { openCommandPalette } from "@/lib/command-palette";
import { tabIsFree } from "@/lib/keybindings/tab-key";
import { useModKeyHeld, useShortcut, useShortcutCaps } from "@/lib/keybindings/use-keybindings";
import { NAV_LINKS, SidebarPrimaryNav } from "./sidebar-primary-nav";
import { RailSummary } from "./rail-summary";
import { MovesOn } from "./moves";
import { useListColumns, useSearchField } from "./use-wide-list";
import styles from "./sidebar.module.css";
import { Sidebar as SidebarShell } from "@/components/ui/sidebar";
import { runtimeState } from "@/lib/runtime-bridge/state";
import { openNewChat } from "@/lib/tabs/navigation/open-session";
import { useResizableRail } from "../layout/use-resizable-rail";
import { useStableScrollEnd } from "./use-stable-scroll-end";
import { useNavLinksReturn } from "./use-nav-links-return";
import { usePinnedEntries } from "./use-pinned-entries";
import { UpdateBadge } from "./update-badge";
import { isPhoneViewport } from "@/lib/layout/phone";
import { setSidebarDrawerApi } from "@/lib/layout/sidebar-drawer";

// At or below this width the expanded sidebar is a fixed overlay over the
// page (styles/base/layout.css), so it starts collapsed and closes after navigation.
const NARROW_QUERY = "(max-width: 900px)";

function isNarrowViewport(): boolean {
  return typeof window !== "undefined" && window.matchMedia?.(NARROW_QUERY).matches === true;
}

function readPersistedSidebarOpen(): boolean {
  if (typeof window === "undefined") return true;
  // Narrow screens always start collapsed: expanded, the sidebar is an
  // overlay that would cover the chat. The stored choice still applies
  // once the window is wide again.
  if (isNarrowViewport()) return false;
  try {
    const stored = localStorage.getItem("sidebarOpen");
    if (stored === null) return true;
    return stored !== "0";
  } catch {
    return true;
  }
}

/** Set once a Sidebar has mounted. The first mount hydrates the exported
 *  HTML, which is drawn open, so it starts open and the pre-hydration
 *  attribute holds it shut until the layout effect below closes it. A
 *  later mount (the shell mounts again once the owner sign-in finishes)
 *  renders on the client and starts in its settled state: starting open
 *  would play the closing slide, which waits for the busy main thread and
 *  leaves a phone's drawer over the page for a second or two. */
let mountedBefore = false;

/** Runs `onNavigate` when the route changes. It draws nothing, so following
 *  the route renders only it and not the whole sidebar. */
function CloseOnNavigate({ onNavigate }: { onNavigate: () => void }) {
  // shell-route: closing the phone drawer is a reaction to the navigation itself; this leaf draws nothing.
  const pathname = usePathname();
  const lastPathname = useRef(pathname);
  useEffect(() => {
    if (lastPathname.current === pathname) return;
    lastPathname.current = pathname;
    onNavigate();
  }, [pathname, onNavigate]);
  return null;
}

/** The button at the card's edge that opens and closes it: a leaf, for the
 *  keys its tip names. */
function SidebarToggle({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  const { text } = useTranslation();
  const toggleIconRef = useRef<AnimatedNavIconHandle>(null);
  const toggleOpenIconRef = useRef<AnimatedNavIconHandle>(null);
  const keys = useShortcutCaps("app.toggleSidebar");
  return (
    <button
      className={sidebarToggleClass}
      onClick={onToggle}
      onMouseEnter={() => (open ? toggleIconRef : toggleOpenIconRef).current?.startAnimation?.()}
      onMouseLeave={() => (open ? toggleIconRef : toggleOpenIconRef).current?.stopAnimation?.()}
      aria-label={open ? text("Hide sidebar", "隐藏侧边栏") : text("Show sidebar", "显示侧边栏")}
      data-tip={open ? text("Hide sidebar", "隐藏侧边栏") : text("Show sidebar", "显示侧边栏")}
      data-tip-keys={keys}
      type="button"
    >
      {/* Both glyphs stay mounted and cross-fade with the rail's move
          (.rail-toggle-glyphs, styles/base/layout.css). */}
      <span className="rail-toggle-glyphs" aria-hidden="true">
        <PanelLeftCloseIcon ref={toggleIconRef} size={20} className="rail-toggle-close" />
        <PanelLeftOpenIcon ref={toggleOpenIconRef} size={20} className="rail-toggle-open" />
      </span>
    </button>
  );
}

/** Fixed top actions (`New chat` + `Search`): kept in a memoized leaf so
 *  keybinding hydration and modifier-key hold only re-render these two rows,
 *  never the whole `<Sidebar />`. */
const SidebarTopActions = memo(function SidebarTopActions({ onNewChat, field }: { onNewChat: () => void; /** Search is a field on the wide sidebar's line. */ field: boolean }) {
  const { t, text } = useTranslation();
  const newChatIconRef = useRef<AnimatedNavIconHandle>(null);
  const searchIconRef = useRef<AnimatedNavIconHandle>(null);
  const newChatKeys = useShortcutCaps("app.newChat");
  const searchKeys = useShortcutCaps("app.commandPalette");
  const modHeld = useModKeyHeld();

  return (
    <div className="flex flex-col gap-px shrink-0 px-[8px] pt-[8px]">
      <div
        className={sidebarNavItemClass + " rail-row"}
        id="navNewChat"
        data-flip="link:navNewChat"
        onClick={() => onNewChat()}
        onMouseEnter={() => newChatIconRef.current?.startAnimation?.()}
        onMouseLeave={() => newChatIconRef.current?.stopAnimation?.()}
        role="button"
        tabIndex={0}
        onKeyDown={activateOnKey(onNewChat)}
        data-tip-keys={newChatKeys}
      >
        <span
          className="flex size-[22.4px] shrink-0 -mx-[3.2px] items-center
            justify-center rounded-full bg-[color:var(--new-chat-chip)]
            text-nav-color transition-colors duration-150 ease-out
            group-hover:bg-[color:var(--new-chat-chip-hover)]
            group-hover:[transform:scale(1.1)]
            group-active:bg-text-primary
            group-active:[transform:scale(0.98)]
            [transition:transform_0.3s_cubic-bezier(0.165,0.85,0.45,1),background_0.15s_ease,color_0.15s_ease]
            group-hover:text-nav-color-hover"
        >
          <PlusIcon ref={newChatIconRef} size={16} />
        </span>
        <span className="sidebar-nav-text flex min-w-0 flex-1 items-center gap-[8px]">
          <span className={sidebarNavLabelClass}>{t("nav.new_chat")}</span>
          {newChatKeys ? (
            <span
              aria-hidden="true"
              className={
                "ml-auto shrink-0 text-fs-xs text-text-muted transition-opacity duration-150 " +
                (modHeld ? "opacity-100" : "opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100")
              }
            >
              {newChatKeys}
            </span>
          ) : null}
        </span>
      </div>
      <div
        className={sidebarNavItemClass + " rail-row relative isolate"}
        id="navSearch"
        data-flip="link:navSearch"
        data-search-field={field || undefined}
        onClick={() => openCommandPalette()}
        onMouseEnter={() => searchIconRef.current?.startAnimation?.()}
        onMouseLeave={() => searchIconRef.current?.stopAnimation?.()}
        role="button"
        tabIndex={0}
        onKeyDown={activateOnKey(openCommandPalette)}
        aria-label={text("Search", "搜索")}
        data-tip-keys={searchKeys}
      >
        {/* Its width moves, the words on it do not. */}
        {field ? <i aria-hidden="true" className={styles.searchField} data-flip="field:navSearch" data-flip-size="" /> : null}
        <span className={sidebarNavIconClass}>
          <SearchIcon ref={searchIconRef} size={20} aria-hidden="true" />
        </span>
        <span className="sidebar-nav-text flex min-w-0 flex-1 items-center gap-[8px]">
          <span className={sidebarNavLabelClass}>{text("Search", "搜索")}</span>
          {searchKeys ? (
            <span
              aria-hidden="true"
              className={
                "ml-auto shrink-0 text-fs-xs text-text-muted transition-opacity duration-150 " +
                (modHeld ? "opacity-100" : "opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100")
              }
            >
              {searchKeys}
            </span>
          ) : null}
        </span>
      </div>
    </div>
  );
});

/** As high as the links of the closed sidebar, from the top of the scroll area: what stands under them keeps its place. */
function LinksRoom() {
  return <div className={styles.linksRoom} style={{ "--links": NAV_LINKS + usePinnedEntries().entries.length } as React.CSSProperties} />;
}

export const Sidebar = memo(function Sidebar() {
  const { text } = useTranslation();

  const [open, setOpen] = useState<boolean>(readPersistedSidebarOpen);
  const openRef = useRef(open);
  openRef.current = open;
  // The phone layout's header button, scrim and edge swipe open and close
  // the drawer from outside (lib/layout/sidebar-drawer.ts).
  useEffect(() => {
    setSidebarDrawerApi({
      isOpen: () => openRef.current,
      setOpen: (next) => {
        setOpen(next);
        runtimeState.sidebarOpen = next;
      },
    });
    return () => setSidebarDrawerApi(null);
  }, []);
  const changeOpen = useCallback((to: (prev: boolean) => boolean) => {
    setOpen((prev) => {
      const next = to(prev);
      if (next === prev) return prev;
      // The phone drawer is not a choice to keep: a wider window keeps
      // the stored one.
      if (!isPhoneViewport()) {
        try {
          localStorage.setItem("sidebarOpen", next ? "1" : "0");
        } catch {
          /* ignore */
        }
      }
      runtimeState.sidebarOpen = next;
      return next;
    });
  }, []);
  const {
    style: railStyle,
    shellProps: railShellProps,
    resizeHandleProps,
    closedSettled,
    pace,
  } = useResizableRail({
    open,
    // The wordmark, and the line over the list, whole.
    minWidth: 200,
    // Wide enough to lay the projects out in columns (project-group.tsx);
    // the conversation keeps at least two fifths of the window.
    maxWidth: 1200,
    defaultWidth: 288,
    direction: 1,
    railId: "left",
    storageKey: "openprogram.left-sidebar-width",
    maxWindowShare: 0.6,
    // Dragged well past its narrowest, it closes to its icons.
    onCollapse: () => changeOpen(() => false),
  });
  const columns = useListColumns();
  const pinnedCount = usePinnedEntries().entries.length;
  const hasSearchRoom = useSearchField(pinnedCount);
  const navLine = columns > 0 && open;
  const searchField = navLine && hasSearchRoom;
  /** Wide, the links stand on that line, over the scroll area, until a close
   *  has settled: they leave it and come back to it in view. */
  const overList = columns > 0 && !closedSettled;
  // 下面滚动区一旦向下滚动就为 true —— 驱动固定 New chat 行底部的
  // 分隔线（Claude 风格）。
  const [navScrolled, setNavScrolled] = useState(false);
  const navScrollerRef = useRef<HTMLDivElement>(null);
  const navSpacerRef = useRef<HTMLDivElement>(null);
  const detailRoomRef = useRef<HTMLDivElement>(null);
  const detailClickRef = useRef<((event: MouseEvent) => void) | null>(null);
  const navLinksRef = useRef<HTMLDivElement>(null);
  const convListRef = useRef<HTMLDivElement>(null);
  useStableScrollEnd(navScrollerRef, navSpacerRef, detailRoomRef);
  useNavLinksReturn(open, closedSettled, navScrollerRef, navLinksRef);

  // 挂载时从 localStorage 同步。必须在首次绘制前（useLayoutEffect）：
  // useEffect 在绘制后才跑，收起状态刷新页面会先画一帧展开、再播
  // 收起动画。右侧栏没这毛病，左侧栏也不该有。也回写共享状态
  // `runtimeState.sidebarOpen`。
  useLayoutEffect(() => {
    mountedBefore = true;
    const persisted = readPersistedSidebarOpen();
    if (persisted !== openRef.current) setOpen(persisted);
    runtimeState.sidebarOpen = persisted;
  }, []);
  // 水合前由 layout.tsx 内联脚本打上的强制收起属性，要等 DOM 上的
  // collapsed 类名和持久化状态一致后才摘。不能无条件摘：并发水合下
  // layout effect 里的 setOpen 不保证同步刷新，第一次 effect 跑的时
  // 候类名可能还是展开态——那时摘掉属性就会露一帧展开再播收起动画
  // （实测 t=311ms 正是这个洞）。
  useEffect(() => {
    const el = document.getElementById("sidebar");
    if (!el) return;
    const wantCollapsed = !readPersistedSidebarOpen();
    if (el.classList.contains("collapsed") === wantCollapsed) {
      document.documentElement.removeAttribute("data-sidebar-closed");
    }
  }, [open]);

  // On narrow screens the expanded sidebar overlays the page; dismiss it
  // once the user navigates (CloseOnNavigate). Not persisted, so the
  // stored choice stands.
  const closeNarrowOverlay = useCallback(() => {
    if (isNarrowViewport()) {
      setOpen(false);
      runtimeState.sidebarOpen = false;
    }
  }, []);

  // Crossing into the narrow breakpoint turns the expanded sidebar into an
  // overlay over the chat; collapse it then, and dismiss it on any press
  // outside. Neither is persisted, so widening again keeps the stored choice.
  useEffect(() => {
    const mq = window.matchMedia?.(NARROW_QUERY);
    if (!mq) return;
    const onChange = (event: MediaQueryListEvent) => {
      if (!event.matches) return;
      setOpen(false);
      runtimeState.sidebarOpen = false;
    };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!isNarrowViewport()) return;
      const target = event.target as Node | null;
      const el = document.getElementById("sidebar");
      if (!el || !target || el.contains(target)) return;
      // Menus and dialogs opened from the sidebar portal outside it.
      if ((target as Element).closest?.("[data-radix-popper-content-wrapper], [role='menu'], [role='dialog']")) return;
      setOpen(false);
      runtimeState.sidebarOpen = false;
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    return () => document.removeEventListener("pointerdown", onPointerDown, true);
  }, [open]);

  const openSidebar = useCallback(() => changeOpen(() => true), [changeOpen]);
  const toggleSidebar = () => changeOpen((prev) => !prev);

  useShortcut("app.toggleSidebar", (event) => {
    if ((event.key === "Tab" || event.code === "Tab") && !tabIsFree()) return false;
    // Held down, it does not flap.
    if (!event.repeat) toggleSidebar();
  });

  const newChat = useCallback((options?: { fresh?: boolean }) => {
    const draftId = openNewChat(options);
    // Same route (/chat), so the pathname effect below does not fire;
    // dismiss the narrow-screen overlay here too.
    if (isNarrowViewport()) {
      setOpen(false);
      runtimeState.sidebarOpen = false;
    }
    return draftId;
  }, []);

  return (
    <>
    <MovesOn form={String(columns)} />
    <MovesOn form={String(hasSearchRoom)} only="[data-flip^='link:'], [data-flip^='program:'], [data-flip^='field:']" />
    {/* Wide, the line of links becomes a column; narrow, they move only with a scrolled list. */}
    <MovesOn form={String(open)} pace={pace}
      only={(columns > 0 ? "[data-flip^='link:'], [data-flip^='program:'], [data-flip^='field:'], " : "[data-flip='links'], ") + "[data-flip-carry='over']"} />
    <CloseOnNavigate onNavigate={closeNarrowOverlay} />
    <SidebarShell
      id="sidebar"
      side="left"
      /* Landmark so screen readers can jump straight to navigation
         instead of tabbing in from the top of the document. */
      role="navigation"
      aria-label={text("Sidebar", "侧边栏")}
      // The shadcn floating shell (components/ui/sidebar.tsx) owns the
      // card: 7px gutter, rounded-2xl, raised shadow. This adds the
      // width transition and the stable hooks: `relative` anchors the
      // resize handle; `.sidebar` + `.collapsed` are what legacy
      // scrollbar.js, right-dock.css's `[data-view]` cascade and the
      // `.sidebar.collapsed` collapsed-state rules in styles/base/sidebar.css select.
      className={
        styles.side + " sidebar relative shrink-0 rail-shell " + (open ? "" : "collapsed")
      }
      style={railStyle}
      {...railShellProps}
    >
      {/* The resize handle draws nothing and stays mounted in both
          states; closed or closing, it takes no pointer
          (use-resizable-rail.ts). */}
      <div
        {...resizeHandleProps}
        aria-label={text("Resize sidebar", "调整侧边栏宽度")}
      />
      <div className="rail-content">
      {/* The toggle rides the card's right edge, 8px in when open and
          centred in the collapsed card (styles/base/layout.css
          .rail-header); the wordmark stays at the left edge, clipped just
          before the toggle, and fades. */}
      <div className="rail-header">
        <div
          className="rail-open-only rail-wordmark"
        >
          <span className="text-fs-lg font-bold tracking-[-0.01em] whitespace-nowrap" data-flip="wordmark">
            <span style={{ color: "var(--text-bright)" }}>Open</span>
            <span
              style={{
                background: "linear-gradient(90deg, var(--wordmark-from) 0%, var(--wordmark-to) 100%)",
                WebkitBackgroundClip: "text",
                backgroundClip: "text",
                WebkitTextFillColor: "transparent",
              }}
            >
              Program
            </span>
          </span>
          <UpdateBadge />
        </div>
        <SidebarToggle open={open} onToggle={toggleSidebar} />
      </div>

      {/* 固定在顶部的 New chat 行（不随下面列表滚动）。默认它紧贴下面的
          Functions（底 padding 1px），只有向下滚动时才拉开 8px 空白 +
          由滚动区顶边的 inset 分隔线分组；滚回顶部又收回 1px。间隔是
          「滚动时后加的」，不常驻占位。 */}
      {/* New chat 块：默认与下面 Functions 只隔 1px（下面滚动区的 pt-px），
          自身无底 padding——不占任何额外空白。滚动时的空白+分隔线由一个
          绝对定位浮层盖上（见下方 navScrolled 浮层），与本块无关、不占
          布局、默认不存在。 */}
      {/* Wide, the destinations join them on one line and stay in view; closing,
          they go from there to their places in the closed sidebar. */}
      <div className={navLine ? styles.navLine : overList ? styles.navClosing : "contents"} data-nav-line={navLine || undefined}>
        <SidebarTopActions onNewChat={newChat} field={searchField} />
        {overList ? <><SidebarPrimaryNav line={navLine} /><FavoritesList line={navLine} /></> : null}
      </div>

      {/* New chat 以下（导航链接 + 固定的程序 + 会话列表）一起滚动。滚动区外
          包一层 relative 容器，用来锚定「滚动时才出现的浮层」和底部的
          会话详情抽屉。 */}
      <div className={styles.view + " relative flex flex-1 min-h-0 flex-col"}>
        {/* 滚动时才出现的浮层：绝对定位贴在滚动区顶部，画一小段空白 +
          底部分隔线，盖在滚动内容之上。未滚动时不渲染。外层随侧栏一直
          挂着，收起时与只在展开态出现的内容一起淡出。 */}
        <div
          className={styles.topStrip + " rail-open-only pointer-events-none absolute inset-x-0 top-0 z-[6] h-[8px]"}
          aria-hidden="true"
        >
          {navScrolled && (
            <div className={styles.topEdge + " size-full"} />
          )}
        </div>
        {/* layoutScroll: project groups animate layout inside this
            scroller, so their positions are measured in its content, not
            shifted by its scrollTop. */}
        <motion.div
          ref={navScrollerRef}
          layoutScroll
          data-scrollbar="none"
          className="rail-scroll flex flex-1 min-h-0 flex-col overflow-y-auto overflow-x-hidden
          [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
          onScroll={(e) => {
            const s = e.currentTarget.scrollTop > 0;
            setNavScrolled((prev) => (prev === s ? prev : s));
          }}
        >
          <div ref={navLinksRef} className={overList ? styles.linksAway : "shrink-0"} data-flip="links" data-flip-edge="">
            {overList ? <LinksRoom /> : <><SidebarPrimaryNav /><FavoritesList /></>}
            <RailSummary open={open} onOpen={openSidebar} />
          </div>

          {/* The conversation list — classic Recents (date buckets by
              default; State / Flat via the filter's Group-by row), or the
              project folder tree when Group-by → Project. In project mode
              the group headers' ＋ buttons run the same newChat flow as
              the nav item above, then record the project for that draft
              key. Mounted in both states, at the open width: collapsed, it
              is faded out, and its contents are skipped once the close has
              settled (use-resizable-rail.ts). */}
          <div
            id="convSection"
            className="rail-open-only rail-open-width flex flex-col"
          >
            {/* No gap: each section header's own top padding spaces the
                sections, so labels stay 16px below what precedes them. */}
            <div id="convList" ref={convListRef} className={styles.list + " @container relative isolate flex flex-col px-[8px] pb-[8px]"} data-wide-list={columns > 0}
              onClick={(event) => detailClickRef.current?.(event.nativeEvent)}
              style={{ "--list-columns": columns } as React.CSSProperties}
            >
              <HoverTrack
                containerRef={convListRef}
                itemSelector="[data-conv-row].ui-list-item"
                isSuppressed={(row) =>
                  row.getAttribute("aria-current") === "true"
                  || row.dataset.selected === "true"
                  || row.hasAttribute("data-menu-open")
                  || row.hasAttribute("data-dragging")
                  || Boolean(row.querySelector("input"))
                }
              />
              <SessionsList onNewChat={newChat} />
            </div>
          </div>
          {/* Stands in for removed rows at the end; see useStableScrollEnd. */}
          <div ref={navSpacerRef} className="shrink-0" aria-hidden="true" />
          {/* As tall as the details that lie over the list's foot. */}
          <div ref={detailRoomRef} className={styles.detailRoom + " shrink-0 h-0"} aria-hidden="true" />
        </motion.div>
        <SessionDetail detailClickRef={detailClickRef} />
      </div>
      {/* /relative 浮层容器 */}

      </div>
      {/* User menu footer — rendered directly here (no portal), beside
         `.rail-content` rather than in it: it is laid out at the open width
         in both states (styles/base/sidebar.css), the avatar glides between
         its two resting places with the card, and the name and the chevron
         fade. */}
      <UserMenuFooter />
    </SidebarShell>
    </>
  );
});
