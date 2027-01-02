"use client";

import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, Search, X } from "lucide-react";

import type { CenterTabGroup } from "@/lib/tabs/center-tab-groups";
import type { CenterTab } from "@/lib/tabs/center-tabs-store";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import type { DesktopContextMenuItem } from "@/lib/desktop/desktop-bridge-types";
import { activeThemeId } from "@/lib/prefs/appearance/theme-pref";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import type { MenuGlyph } from "@/components/ui/menu/menu-parts";
import {
  CHECK_SLOT,
  CHECK_SLOT_PAD,
  GROUP_LABEL,
  itemCls,
  MENU_NOTE,
  MENU_PANEL,
  MENU_TAG,
} from "@/components/ui/menu/menu-styles";
import { cn } from "@/lib/utils";
import { CompoundMemberIcon, labelOf } from "./tab-items";
import styles from "./tab-strip.module.css";

type StripEntry =
  | { kind: "tab"; id: string; tabId: string }
  | { kind: "group"; id: string; group: CenterTabGroup };

interface TabListRow {
  key: string;
  entryId: string;
  canonicalTab: CenterTab;
  memberTabs: CenterTab[];
  isGroup: boolean;
  label: string;
  splitCount: number;
  active: boolean;
  hidden: boolean;
  sectionTitle?: string;
}

const EMPTY_OVERFLOW: ReadonlySet<string> = new Set();

export interface TabListMenuProps {
  entries: StripEntry[];
  tabs: CenterTab[];
  activeId: string | null;
  overflowEntryIds?: ReadonlySet<string>;
  getOverflowEntryIds?: () => ReadonlySet<string>;
  subscribeOverflow?: (listener: () => void) => () => void;
  overflowBadgeRef?: React.RefObject<HTMLSpanElement | null>;
  onActivate(tab: CenterTab): void;
  onCloseTab(event: React.SyntheticEvent, tab: CenterTab): void;
  onCloseTabs(event: React.SyntheticEvent, tabs: CenterTab[]): void;
}

const ROUTE_GLYPHS: Record<string, MenuGlyph> = {
  agents: "user-rounded",
  programs: "cpu",
  functions: "cpu",
  skills: "cpu",
  mcp: "cpu",
  plugins: "cpu",
  plugin: "cpu",
  applications: "widget-2",
  chats: "history",
  projects: "history",
  memory: "history",
  history: "history",
  tasks: "calendar",
  settings: "settings",
};

function tabMenuGlyph(tab: CenterTab): MenuGlyph {
  if (tab.navigationRoute) {
    const root = tab.navigationRoute.split(/[?#]/, 1)[0].split("/").filter(Boolean)[0];
    if (root && ROUTE_GLYPHS[root]) return ROUTE_GLYPHS[root];
  }
  if (tab.kind === "session") return "chat-round-line";
  if (tab.kind === "application") return "widget-2";
  if (tab.kind === "window") return "window-frame";
  if (tab.kind === "run") return "git-graph";
  if (tab.kind === "file") return "file-text";
  if (tab.kind === "web") return "global";
  if (tab.kind === "builtin") {
    if (tab.page === "files") return "file-text";
    if (tab.page === "review") return "pen-new-square";
    if (tab.page === "history") return "history";
    if (tab.page === "downloads") return "download-minimalistic";
    if (tab.page === "office") return "document-text";
    if (tab.page === "recording") return "record";
    if (tab.page === "browser") return "global";
    if (tab.page === "terminal" || tab.page === "claude") return "code-square";
    if (tab.page === "bookmarks") return "bookmark";
    return "monitor";
  }
  return "add-circle";
}

function syntheticCloseEvent(): React.SyntheticEvent {
  return { stopPropagation: () => {} } as React.SyntheticEvent;
}

function resolveTabListRows(
  entries: StripEntry[],
  tabs: CenterTab[],
  activeId: string | null,
  overflowEntryIds: ReadonlySet<string>,
  t: ReturnType<typeof useTranslation>["t"],
  text: ReturnType<typeof useTranslation>["text"],
): TabListRow[] {
  const byId = new Map(tabs.map((tab) => [tab.id, tab]));
  const raw: TabListRow[] = [];
  for (const entry of entries) {
    if (entry.kind === "group") {
      const memberTabs = entry.group.memberIds.flatMap((id) => {
        const candidate = byId.get(id);
        return candidate ? [candidate] : [];
      });
      const canonicalTab =
        memberTabs.find((tab) => tab.id === entry.group.focusedId)
        ?? memberTabs.find((tab) => tab.kind === "session")
        ?? memberTabs[0];
      if (!canonicalTab) continue;
      raw.push({
        key: entry.id,
        entryId: entry.id,
        canonicalTab,
        memberTabs,
        isGroup: true,
        label: memberTabs.map((tab) => labelOf(tab, t, text)).join(" · "),
        splitCount: memberTabs.length,
        active: entry.group.memberIds.includes(activeId ?? ""),
        hidden: overflowEntryIds.has(entry.id),
      });
    } else {
      const tab = byId.get(entry.tabId);
      if (!tab) continue;
      raw.push({
        key: entry.id,
        entryId: entry.id,
        canonicalTab: tab,
        memberTabs: [tab],
        isGroup: false,
        label: labelOf(tab, t, text),
        splitCount: 1,
        active: tab.id === activeId,
        hidden: overflowEntryIds.has(entry.id),
      });
    }
  }

  if (overflowEntryIds.size === 0) return raw;
  const hiddenRows = raw.filter((row) => row.hidden);
  const visibleRows = raw.filter((row) => !row.hidden);
  if (hiddenRows.length > 0) {
    hiddenRows[0] = {
      ...hiddenRows[0],
      sectionTitle: text("Hidden tabs", "已折叠的标签"),
    };
  }
  if (visibleRows.length > 0) {
    visibleRows[0] = {
      ...visibleRows[0],
      sectionTitle: text("Open tabs", "已显示的标签"),
    };
  }
  return [...hiddenRows, ...visibleRows];
}

function BrowserTabListPopover({
  rows,
  anchor,
  onSelect,
  onCloseRow,
  onDismiss,
}: {
  rows: TabListRow[];
  anchor: { top: number; right: number };
  onSelect(row: TabListRow): void;
  onCloseRow(row: TabListRow): void;
  onDismiss(): void;
}) {
  const { text } = useTranslation();
  const panelRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const rowRefs = useRef<Array<HTMLDivElement | null>>([]);
  const [query, setQuery] = useState("");
  // Start unhighlighted so opening the list does not paint a sticky grey selection
  // over the first row; highlight activates on search typing, pointer hover, or arrow keys.
  const [highlighted, setHighlighted] = useState(-1);
  const [hasMoreBelow, setHasMoreBelow] = useState(false);

  const needle = query.trim().toLowerCase();
  const filtered = useMemo(
    () => (needle ? rows.filter((row) => row.label.toLowerCase().includes(needle)) : rows),
    [needle, rows],
  );
  const safeHighlighted = highlighted < 0 || filtered.length === 0 ? -1 : Math.min(highlighted, filtered.length - 1);

  const updateScrollFade = useCallback(() => {
    const el = listRef.current;
    if (!el) return;
    setHasMoreBelow(el.scrollTop + el.clientHeight < el.scrollHeight - 2);
  }, []);

  useEffect(() => {
    updateScrollFade();
    const el = listRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(updateScrollFade);
    ro.observe(el);
    return () => ro.disconnect();
  }, [updateScrollFade, filtered.length]);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  useEffect(() => {
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as HTMLElement | null;
      if (panelRef.current?.contains(target)) return;
      if (target?.closest?.("[data-tab-list-toggle]")) return;
      onDismiss();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onDismiss();
      } else if (event.key === "ArrowDown" && filtered.length > 0) {
        event.preventDefault();
        setHighlighted((prev) => {
          const next = prev < 0 ? 0 : (Math.min(prev, filtered.length - 1) + 1) % filtered.length;
          rowRefs.current[next]?.scrollIntoView?.({ block: "nearest" });
          return next;
        });
      } else if (event.key === "ArrowUp" && filtered.length > 0) {
        event.preventDefault();
        setHighlighted((prev) => {
          const next = prev < 0
            ? filtered.length - 1
            : (Math.min(prev, filtered.length - 1) - 1 + filtered.length) % filtered.length;
          rowRefs.current[next]?.scrollIntoView?.({ block: "nearest" });
          return next;
        });
      } else if (event.key === "Enter" && safeHighlighted >= 0 && filtered[safeHighlighted]) {
        event.preventDefault();
        onSelect(filtered[safeHighlighted]);
      }
    };
    window.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown, true);
    };
  }, [filtered, safeHighlighted, onDismiss, onSelect]);

  const searchPlaceholder = text("Search tabs...", "搜索标签页...");
  const closeLabel = text("Close tab", "关闭标签页");

  return (
    <div
      ref={panelRef}
      className={cn(MENU_PANEL, styles.tabListPopover)}
      style={{ top: anchor.top, right: anchor.right }}
      role="menu"
      aria-label={text("All open tabs", "所有打开的标签")}
      onPointerDown={(event) => event.stopPropagation()}
    >
      <div className={styles.tabListSearch}>
        <Search size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
        <input
          ref={inputRef}
          type="text"
          value={query}
          onChange={(event) => {
            const next = event.target.value;
            setQuery(next);
            setHighlighted(next.trim() ? 0 : -1);
          }}
          placeholder={searchPlaceholder}
          aria-label={searchPlaceholder}
          className="min-w-0 flex-1 bg-transparent text-fs-sm text-text-bright placeholder:text-text-muted outline-none"
        />
        {query ? (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={text("Clear search", "清除搜索")}
            className="shrink-0 text-text-muted hover:text-text-bright"
            onClick={() => {
              setQuery("");
              setHighlighted(-1);
              inputRef.current?.focus();
            }}
          >
            <X size={12} />
          </Button>
        ) : null}
      </div>
      <div className="relative min-h-0">
        <div
          ref={listRef}
          onScroll={updateScrollFade}
          onMouseLeave={() => { if (!needle) setHighlighted(-1); }}
          className="max-h-[min(340px,calc(100vh-120px))] overflow-y-auto"
        >
          {filtered.length === 0 ? (
            <div className={MENU_NOTE} style={{ padding: "12px 8px", textAlign: "center" }}>
              {text("No matching tabs", "没有匹配的标签页")}
            </div>
          ) : (
            filtered.map((row, index) => (
              <div key={row.key}>
                {!needle && row.sectionTitle ? (
                  <div className={GROUP_LABEL}>{row.sectionTitle}</div>
                ) : null}
                <div
                  ref={(node) => { rowRefs.current[index] = node; }}
                  role="menuitemradio"
                  aria-checked={row.active}
                  data-highlighted={index === safeHighlighted ? "true" : undefined}
                  tabIndex={-1}
                  className={cn(itemCls(index === safeHighlighted), styles.tabListRow)}
                  onMouseEnter={() => setHighlighted(index)}
                  onClick={() => onSelect(row)}
                >
                  <span className="inline-flex w-[16px] shrink-0 items-center justify-center">
                    <CompoundMemberIcon tab={row.canonicalTab} animate={false} />
                  </span>
                  <span className="min-w-0 flex-1 truncate">{row.label}</span>
                  {row.isGroup ? (
                    <span className={MENU_TAG}>
                      {text(`${row.splitCount} panes`, `分屏 ${row.splitCount}`)}
                    </span>
                  ) : null}
                  {row.active ? (
                    <Check size={14} className={CHECK_SLOT} aria-hidden="true" />
                  ) : (
                    <span className={CHECK_SLOT_PAD} aria-hidden="true" />
                  )}
                  <button
                    type="button"
                    aria-label={`${closeLabel}: ${row.label}`}
                    data-tip={closeLabel}
                    className={styles.tabListRowClose}
                    onPointerDown={(event) => event.stopPropagation()}
                    onClick={(event) => {
                      event.stopPropagation();
                      onCloseRow(row);
                    }}
                  >
                    <X size={14} />
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
        {hasMoreBelow ? (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-x-0 bottom-0 h-6 bg-gradient-to-t from-popover to-transparent"
          />
        ) : null}
      </div>
    </div>
  );
}

export const TabListMenu = memo(function TabListMenu({
  entries,
  tabs,
  activeId,
  overflowEntryIds,
  getOverflowEntryIds,
  subscribeOverflow,
  overflowBadgeRef,
  onActivate,
  onCloseTab,
  onCloseTabs,
}: TabListMenuProps) {
  const { t, text } = useTranslation();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const skipInitialUpdateRef = useRef(false);
  const [desktopOpen, setDesktopOpen] = useState(false);
  const [browserOpen, setBrowserOpen] = useState(false);
  const [overflowVersion, setOverflowVersion] = useState(0);
  const [anchor, setAnchor] = useState({ top: 44, right: 8 });

  const mainMenu = desktopBridge()?.mainMenu;
  const isDesktopOpen = desktopOpen && entries.length > 0;
  const open = mainMenu ? isDesktopOpen : browserOpen;

  const currentOverflowIds = useCallback(
    () => overflowEntryIds ?? getOverflowEntryIds?.() ?? EMPTY_OVERFLOW,
    [getOverflowEntryIds, overflowEntryIds],
  );
  const labelFor = useCallback((hidden: number) => hidden > 0
    ? text(`Search tabs (${hidden} hidden)`, `搜索标签页（${hidden} 个已折叠）`)
    : text("Search tabs", "搜索标签页"), [text]);

  // The hidden tabs change with every few pixels of a moving side panel. Only
  // the open list draws them again; the closed button's label is written
  // where it stands, as the strip writes its badge.
  useEffect(() => {
    if (!subscribeOverflow) return;
    return subscribeOverflow(() => {
      if (open) {
        setOverflowVersion((value) => value + 1);
        return;
      }
      const label = labelFor(currentOverflowIds().size);
      triggerRef.current?.setAttribute("data-tip", label);
      triggerRef.current?.setAttribute("aria-label", label);
    });
  }, [currentOverflowIds, labelFor, open, subscribeOverflow]);

  const buildOverlayItems = useCallback((): DesktopContextMenuItem[] => {
    const rows = resolveTabListRows(entries, tabs, activeId, currentOverflowIds(), t, text);
    const searchPlaceholder = text("Search tabs...", "搜索标签页...");
    const emptyLabel = text("No matching tabs", "没有匹配的标签页");
    const closeLabel = text("Close tab", "关闭标签页");
    return rows.map((row, index) => {
      const favicon =
        row.canonicalTab.kind === "web"
        && row.canonicalTab.faviconUrl
        && row.canonicalTab.faviconUrl.length <= 256
          ? row.canonicalTab.faviconUrl
          : undefined;
      return {
        id: `tablist:activate:${row.key}`,
        label: row.label,
        glyph: tabMenuGlyph(row.canonicalTab),
        iconUrl: favicon,
        checked: row.active,
        badge: row.isGroup ? text(`${row.splitCount} panes`, `分屏 ${row.splitCount}`) : undefined,
        sectionTitle: row.sectionTitle,
        closeId: `tablist:close:${row.key}`,
        closeLabel,
        ...(index === 0 ? { searchPlaceholder, emptyLabel } : {}),
      };
    });
  }, [activeId, currentOverflowIds, entries, t, tabs, text]);

  const rowsForCurrentState = useCallback(
    () => resolveTabListRows(entries, tabs, activeId, currentOverflowIds(), t, text),
    [activeId, currentOverflowIds, entries, t, tabs, text],
  );

  const latestRef = useRef({
    buildOverlayItems,
    rowsForCurrentState,
    onActivate,
    onCloseTab,
    onCloseTabs,
  });
  useLayoutEffect(() => {
    latestRef.current = {
      buildOverlayItems,
      rowsForCurrentState,
      onActivate,
      onCloseTab,
      onCloseTabs,
    };
  }, [buildOverlayItems, rowsForCurrentState, onActivate, onCloseTab, onCloseTabs]);

  useEffect(() => {
    if (!mainMenu) return;
    const unsubAction = mainMenu.onAction((id) => {
      if (id === "tablist:hydrate") {
        mainMenu.updateItems?.(latestRef.current.buildOverlayItems());
        return;
      }
      if (id.startsWith("tablist:activate:")) {
        const key = id.slice("tablist:activate:".length);
        const row = latestRef.current.rowsForCurrentState().find((item) => item.key === key);
        if (row) latestRef.current.onActivate(row.canonicalTab);
        return;
      }
      if (id.startsWith("tablist:close:")) {
        const key = id.slice("tablist:close:".length);
        const row = latestRef.current.rowsForCurrentState().find((item) => item.key === key);
        if (!row) return;
        const ev = syntheticCloseEvent();
        if (row.isGroup) latestRef.current.onCloseTabs(ev, row.memberTabs);
        else latestRef.current.onCloseTab(ev, row.canonicalTab);
      }
    });
    const unsubClosed = mainMenu.onClosed?.(() => setDesktopOpen(false));
    return () => {
      unsubAction();
      unsubClosed?.();
    };
  }, [mainMenu]);

  useEffect(() => {
    if (!mainMenu || !desktopOpen) return;
    if (skipInitialUpdateRef.current) {
      skipInitialUpdateRef.current = false;
      return;
    }
    if (entries.length === 0) {
      mainMenu.close();
      return;
    }
    mainMenu.updateItems?.(buildOverlayItems());
  }, [buildOverlayItems, desktopOpen, entries.length, mainMenu, overflowVersion]);

  void overflowVersion;
  const activeOverflowIds = currentOverflowIds();
  const hiddenCount = activeOverflowIds.size;
  const label = labelFor(hiddenCount);

  const browserRows = useMemo(
    () => (
      browserOpen
        ? resolveTabListRows(entries, tabs, activeId, currentOverflowIds(), t, text)
        : []
    ),
    // overflowVersion refreshes rows when overflow membership changes while open.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [activeId, browserOpen, currentOverflowIds, entries, overflowVersion, t, tabs, text],
  );

  function handleToggle() {
    if (mainMenu) {
      if (isDesktopOpen) {
        mainMenu.close();
        setDesktopOpen(false);
        return;
      }
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const items = buildOverlayItems();
      const searchPlaceholder = text("Search tabs...", "搜索标签页...");
      const emptyLabel = text("No matching tabs", "没有匹配的标签页");
      const initialItems: DesktopContextMenuItem[] =
        JSON.stringify(items).length > 3500
          ? [{ id: "tablist:hydrate", label: "", searchPlaceholder, emptyLabel }]
          : items;
      skipInitialUpdateRef.current = true;
      setDesktopOpen(true);
      mainMenu.open({
        anchor: {
          right: rect.right,
          y: rect.bottom + 4,
          align: "end",
          vw: window.innerWidth,
          vh: window.innerHeight,
        },
        theme: activeThemeId(),
        width: 300,
        height: 420,
        items: initialItems,
      });
      return;
    }

    if (browserOpen) {
      setBrowserOpen(false);
      return;
    }
    const rect = triggerRef.current?.getBoundingClientRect();
    if (rect) {
      const top = Number.isFinite(rect.bottom) ? Math.round(rect.bottom + 4) : 40;
      const right =
        Number.isFinite(window.innerWidth) && Number.isFinite(rect.right)
          ? Math.max(8, Math.round(window.innerWidth - rect.right))
          : 8;
      setAnchor({ top, right });
    }
    setBrowserOpen(true);
  }

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className={styles.tabListBtn}
        data-tab-list-toggle=""
        data-state={open ? "open" : undefined}
        data-tip={label}
        aria-label={label}
        aria-expanded={open}
        aria-haspopup="menu"
        onClick={handleToggle}
      >
        <ChevronDown size={16} />
        <span
          ref={overflowBadgeRef}
          className={styles.tabListBadge}
          hidden={hiddenCount === 0}
          aria-hidden="true"
        >
          {hiddenCount > 0 ? hiddenCount : ""}
        </span>
      </button>
      {/* Portal into document.body so opening the menu never inserts a sibling
          between `.tabListBtn` and `.overviewBtn` inside the flex strip. */}
      {!mainMenu && browserOpen && typeof document !== "undefined"
        ? createPortal(
            <BrowserTabListPopover
              rows={browserRows}
              anchor={anchor}
              onSelect={(row) => {
                setBrowserOpen(false);
                onActivate(row.canonicalTab);
              }}
              onCloseRow={(row) => {
                const ev = syntheticCloseEvent();
                if (row.isGroup) onCloseTabs(ev, row.memberTabs);
                else onCloseTab(ev, row.canonicalTab);
              }}
              onDismiss={() => setBrowserOpen(false)}
            />,
            document.body,
          )
        : null}
    </>
  );
});
