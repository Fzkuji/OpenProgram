"use client";

/**
 * Desktop generic context-menu overlay page. Same mechanism as the
 * main-menu overlay (apps/desktop/main.js openMainMenu): a dedicated
 * top-layer WebContentsView that paints ABOVE native web-tab views a
 * DOM menu can't cover. Unlike main-menu (fixed rows), this page is
 * data-driven — the opener passes `items` ([{id,label,disabled?}])
 * JSON-encoded in the URL query, and each chosen id is routed back to
 * the real UI window via mainMenu.choose(id) on the shared
 * main-menu:action channel. Callers namespace their ids (e.g.
 * "tabmenu:*") so onAction subscribers each recognise only their own.
 *
 * Styles are the canonical menu family (menu-styles.ts), same as the
 * main-menu overlay page.
 */

import { Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { ChevronRight, X } from "lucide-react";

import { TabFavicon } from "@/components/center-tabs/strip/tab-favicon";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { CHECK_SLOT_PAD, GROUP_LABEL, itemCls, MENU_NOTE, MENU_PANEL, MENU_SEPARATOR, MENU_TAG } from "@/components/ui/menu/menu-styles";
import { SearchInput } from "@/components/ui/search-input";
import { SolarIcon, SOLAR_BODIES } from "@/components/solar-icons";
import { ActionMenuKey, MenuIcon, MenuKey, type MenuGlyph, type MenuKeys } from "@/components/ui/menu/menu-parts";
import { MenuOptionContent } from "@/components/ui/menu/option-content";
import { useTranslation } from "@/lib/i18n";
import { isThemeId } from "@/lib/prefs/appearance/theme-pref";
import { MenuCheck } from "@/components/ui/menu/menu-check";
import { cn } from "@/lib/utils";
import { themeModeForId } from "../_lib/theme-mode";

const useIsomorphicLayoutEffect =
  typeof window !== "undefined" ? useLayoutEffect : useEffect;

interface ContextMenuItem {
  id: string;
  label: string;
  description?: string;
  keepOpen?: boolean;
  iconUrl?: string;
  iconFallbackUrl?: string;
  icon?: "folder";
  glyph?: MenuGlyph;
  keys?: MenuKeys | string;
  disabled?: boolean;
  danger?: boolean;
  checked?: boolean;
  separatorBefore?: boolean;
  closeId?: string;
  closeLabel?: string;
  badge?: string;
  sectionTitle?: string;
  searchPlaceholder?: string;
  emptyLabel?: string;
  children?: ContextMenuItem[];
}

interface MainMenuBridge {
  choose(id: string, options?: { keepOpen?: boolean }): void;
  close(): void;
  scheduleClose?(delay?: number): void;
  cancelClose?(): void;
  resize?(size: { width: number; height: number }): void;
  getInitialState?(): Promise<Partial<MenuState> | null>;
  onUpdate?(cb: (state: Partial<MenuState>) => void): () => void;
}

interface MenuState {
  items: ContextMenuItem[];
  x: number;
  y: number;
  theme?: string;
  width?: number;
  reset?: boolean;
}

function mainMenuBridge(): MainMenuBridge | null {
  const api = (
    window as unknown as {
      openprogramDesktop?: { mainMenu?: MainMenuBridge };
    }
  ).openprogramDesktop?.mainMenu;
  return api ?? null;
}

const NESTED_MENU_WIDTH = 280;
const cancelHoverClose = () => mainMenuBridge()?.cancelClose?.();
const scheduleHoverClose = () => mainMenuBridge()?.scheduleClose?.(120);

function parseItems(raw: string | null): ContextMenuItem[] {
  try {
    const parsed = JSON.parse(raw ?? "[]") as unknown;
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (item): item is ContextMenuItem =>
        typeof item === "object"
        && item !== null
        && typeof (item as ContextMenuItem).id === "string"
        && typeof (item as ContextMenuItem).label === "string",
    );
  } catch {
    return [];
  }
}

/** The query is data from the opener: only a glyph the bundle has draws. */
function isMenuGlyph(value: unknown): value is MenuGlyph {
  return typeof value === "string" && Object.hasOwn(SOLAR_BODIES, value);
}

function ItemIcon({ item }: { item: ContextMenuItem }) {
  if (isMenuGlyph(item.glyph)) return <MenuIcon glyph={item.glyph} />;
  if (item.icon === "folder") return <SolarIcon name="folder" size={16} motionPreset="none" className="menu-row-icon text-[var(--folder-color)]" aria-hidden="true" />;
  if (!item.iconUrl) return null;
  return <TabFavicon url={item.iconUrl} fallbackUrl={item.iconFallbackUrl} />;
}

function hasItemIcon(item: ContextMenuItem) {
  return Boolean(isMenuGlyph(item.glyph) || item.icon === "folder" || item.iconUrl);
}

/** A checkable row's check sits at the row's end, as in every app menu;
 *  unchecked rows keep the column so labels stay aligned. */
function ItemCheck({ item }: { item: ContextMenuItem }) {
  if (typeof item.checked !== "boolean") return null;
  return item.checked ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} aria-hidden="true" />;
}

/** The row's key badge, when the opener gave one. */
function ItemKeys({ item }: { item: ContextMenuItem }) {
  if (typeof item.keys === "string") return <ActionMenuKey action={item.keys} />;
  return item.keys && typeof item.keys.key === "string" ? <MenuKey keys={item.keys} /> : null;
}

const NESTED_HIGHLIGHT_DEFAULT =
  "data-[highlighted]:bg-accent data-[highlighted]:text-text-bright data-[state=open]:bg-accent data-[state=open]:text-text-bright";
const NESTED_HIGHLIGHT_DANGER =
  "data-[highlighted]:bg-[color-mix(in_srgb,var(--accent-red)_15%,transparent)] data-[highlighted]:text-[var(--accent-red)] data-[state=open]:bg-[color-mix(in_srgb,var(--accent-red)_15%,transparent)] data-[state=open]:text-[var(--accent-red)]";
const FLAT_ACTIVE_DANGER =
  "menu-row-active bg-[color-mix(in_srgb,var(--accent-red)_15%,transparent)]";

function NestedMenuItems({ items, persistent = false }: { items: ContextMenuItem[]; persistent?: boolean }) {
  const hasAnyIcon = items.some(hasItemIcon);
  const choose = (item: ContextMenuItem) => {
    if (!item.disabled) mainMenuBridge()?.choose(item.id, { keepOpen: item.keepOpen });
  };
  return items.map((item) => {
    const highlightCls = item.danger ? NESTED_HIGHLIGHT_DANGER : NESTED_HIGHLIGHT_DEFAULT;
    return (
      <div key={item.id}>
        {item.separatorBefore ? <div className={MENU_SEPARATOR} /> : null}
        {item.children?.length ? (
          <DropdownMenuSub>
            <DropdownMenuSubTrigger
              disabled={item.disabled}
              className={`${itemCls(false, Boolean(item.danger))} w-full min-w-0 outline-none ${highlightCls}`}
              title={item.label}
            >
              {hasAnyIcon ? (
                <span
                  className={cn(
                    "inline-flex w-[16px] shrink-0 items-center justify-center",
                    item.danger && "[&_.menu-row-icon]:text-[var(--accent-red)]",
                  )}
                  aria-hidden={!hasItemIcon(item) || undefined}
                >
                  {hasItemIcon(item) ? <ItemIcon item={item} /> : null}
                </span>
              ) : null}
              <span className="min-w-0 flex-1 truncate text-left">{item.label}</span>
              <ChevronRight className="menu-row-chevron ml-auto size-4 shrink-0 text-text-muted" aria-hidden="true" />
            </DropdownMenuSubTrigger>
            <DropdownMenuSubContent
              sideOffset={2}
              alignOffset={-6}
              collisionPadding={8}
              hideWhenDetached={false}
              className={`${MENU_PANEL} w-[280px] max-w-[calc(100vw-16px)] outline-none`}
              onPointerEnter={cancelHoverClose}
              onPointerLeave={persistent ? undefined : scheduleHoverClose}
            >
              <NestedMenuItems items={item.children} persistent={persistent} />
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        ) : (
          <DropdownMenuItem
            disabled={item.disabled}
            className={`${itemCls(false, Boolean(item.danger))} w-full min-w-0 outline-none ${highlightCls} data-[disabled]:pointer-events-none data-[disabled]:opacity-55`}
            role={typeof item.checked === "boolean" ? "menuitemcheckbox" : "menuitem"}
            aria-checked={item.checked}
            title={item.description ? undefined : item.label}
            onSelect={(event) => {
              if (item.keepOpen) event.preventDefault();
              choose(item);
            }}
          >
            {item.description ? <MenuOptionContent glyph={isMenuGlyph(item.glyph) ? item.glyph : undefined}
              label={item.label} description={item.description} checked={item.checked} /> : <>
            {hasAnyIcon ? (
              <span
                className={cn(
                  "inline-flex w-[16px] shrink-0 items-center justify-center",
                  item.danger && "[&_.menu-row-icon]:text-[var(--accent-red)]",
                )}
                aria-hidden={!hasItemIcon(item) || undefined}
              >
                {hasItemIcon(item) ? <ItemIcon item={item} /> : null}
              </span>
            ) : null}
            <span className="min-w-0 flex-1 truncate">{item.label}</span>
            <ItemKeys item={item} />
            <ItemCheck item={item} /></>}

          </DropdownMenuItem>
        )}
      </div>
    );
  });
}

function NestedContextMenu({
  items,
  x,
  y,
  width,
}: {
  items: ContextMenuItem[];
  x: number;
  y: number;
  width?: number;
  reset?: boolean;
}) {
  const close = () => mainMenuBridge()?.close();
  const hoverClose = items.some((item) => item.keepOpen) ? undefined : scheduleHoverClose;
  return (
    <DropdownMenu open modal={false} onOpenChange={(open) => { if (!open) close(); }}>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          tabIndex={-1}
          aria-hidden="true"
          style={{ position: "fixed", left: x, top: y, width: 1, height: 1, opacity: 0 }}
        />
      </DropdownMenuTrigger>
      <DropdownMenuContent
        side="bottom"
        align="start"
        sideOffset={0}
        collisionPadding={8}
        hideWhenDetached={false}
        className={`${MENU_PANEL} w-[280px] max-w-[calc(100vw-16px)] outline-none`}
        style={{ width: width || NESTED_MENU_WIDTH }}
        onEscapeKeyDown={close}
        onPointerDownOutside={close}
        onPointerEnter={cancelHoverClose}
        onPointerLeave={hoverClose}
        onCloseAutoFocus={(event) => event.preventDefault()}
      >
        <NestedMenuItems items={items} persistent={!hoverClose} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

const contextRowDomId = (index: number) => `context-menu-item-${index}`;

function ContextMenuOverlayPage() {
  const params = useSearchParams();
  const { text } = useTranslation();
  const panelRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const rowRefs = useRef<Array<HTMLDivElement | null>>([]);
  const hydratedRef = useRef(false);
  const updatedByPushRef = useRef(false);
  const initialState = useMemo<MenuState>(() => ({
    items: parseItems(params.get("items")),
    x: Number(params.get("x")) || 0,
    y: Number(params.get("y")) || 0,
    theme: params.get("theme") || undefined,
    width: Math.max(0, Number(params.get("width")) || 0),
  }), [params]);
  const [menuState, setMenuState] = useState(initialState);
  const [generation, setGeneration] = useState(0);
  const [query, setQuery] = useState("");
  const items = menuState.items;

  const isHydrateStub = items.length === 1 && items[0]?.id === "tablist:hydrate";
  const searchPlaceholder = items.find((item) => item.searchPlaceholder)?.searchPlaceholder;
  const emptyLabel = items.find((item) => item.emptyLabel)?.emptyLabel;
  const searchable = Boolean(searchPlaceholder);

  const visibleItems = useMemo(() => {
    const base = items.filter((item) => item.id !== "tablist:hydrate");
    const needle = query.trim().toLowerCase();
    if (!searchable || !needle) return base;
    return base.filter((item) =>
      item.label.toLowerCase().includes(needle)
      || Boolean(item.description?.toLowerCase().includes(needle)),
    );
  }, [items, query, searchable]);

  const firstEnabled = visibleItems.findIndex((item) => !item.disabled);
  const lastEnabled = useMemo(() => {
    for (let i = visibleItems.length - 1; i >= 0; i -= 1) {
      if (!visibleItems[i]?.disabled) return i;
    }
    return -1;
  }, [visibleItems]);
  const [active, setActive] = useState(firstEnabled < 0 ? -1 : firstEnabled);
  const nested = params.get("cascade") === "1"
    || items.some((item) => Boolean(item.children?.length));
  const requestedWidth = menuState.width || 0;

  useEffect(() => {
    if (!isHydrateStub || hydratedRef.current) return;
    hydratedRef.current = true;
    mainMenuBridge()?.choose("tablist:hydrate", { keepOpen: true });
  }, [isHydrateStub]);

  useEffect(() => {
    let cancelled = false;
    const bridge = mainMenuBridge();
    if (!bridge?.getInitialState) return undefined;
    void bridge.getInitialState().then((state) => {
      if (cancelled || updatedByPushRef.current || !state) return;
      setMenuState((previous) => ({
        ...previous,
        ...state,
        items: Array.isArray(state.items) ? state.items : previous.items,
      }));
    }).catch(() => {});
    return () => { cancelled = true; };
  }, []);

  useEffect(() => mainMenuBridge()?.onUpdate?.((state) => {
    updatedByPushRef.current = true;
    if (state.reset) {
      setGeneration((value) => value + 1);
      setQuery("");
    }
    setMenuState((previous) => ({
      ...previous,
      ...state,
      items: Array.isArray(state.items) ? state.items : previous.items,
    }));
  }), []);

  useEffect(() => {
    setActive((prev) => {
      if (visibleItems.length === 0) return -1;
      if (prev >= 0 && prev < visibleItems.length && !visibleItems[prev]?.disabled) return prev;
      return firstEnabled < 0 ? -1 : firstEnabled;
    });
  }, [firstEnabled, visibleItems]);

  useEffect(() => {
    if (!searchable) return;
    searchInputRef.current?.focus();
  }, [searchable]);

  // Theme comes from the opener (query or live push) — sync both data-theme
  // and data-theme-mode so dark/light popover lift, ring, and shadow tokens match.
  useIsomorphicLayoutEffect(() => {
    const theme = menuState.theme;
    if (isThemeId(theme)) {
      document.documentElement.dataset.theme = theme;
      document.documentElement.dataset.themeMode = themeModeForId(theme);
    }
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
  }, [menuState.theme]);

  // main.js can only guess the overlay's size before this document exists
  // (it has no font metrics), so it sizes the host view from a row-count
  // estimate and we correct it here: measure the laid-out panel — which is
  // `max-content` wide with nowrap rows, so it is exactly as wide as the
  // longest label — and report it back. Without this, long labels wrapped
  // inside the 200px guess and tall menus were clipped.
  useEffect(() => {
    if (nested) return;
    const panel = panelRef.current;
    if (!panel) return;
    const report = () => {
      const rect = panel.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        // `maxHeight: calc(100vh - 48px)` is relative to this overlay's
        // current WebContentsView. Reporting only rect.height makes every
        // host resize reduce the next measurement by another 48px until the
        // menu becomes an unusable strip. scrollHeight/scrollWidth retain the
        // intrinsic menu size even while the current host clips it.
        const rawHeight = Math.max(rect.height, panel.scrollHeight);
        mainMenuBridge()?.resize?.({
          width: Math.max(rect.width, panel.scrollWidth),
          height: searchable ? Math.min(rawHeight, 460) : rawHeight,
        });
      }
    };
    report();
    // Web fonts can land after first paint and change the intrinsic width.
    const observer = new ResizeObserver(report);
    observer.observe(panel);
    return () => observer.disconnect();
  }, [visibleItems, nested, requestedWidth, searchable]);

  const choose = (item: ContextMenuItem) => {
    if (item.disabled) return;
    mainMenuBridge()?.choose(item.id, { keepOpen: item.keepOpen });
  };
  const close = () => mainMenuBridge()?.close();

  useEffect(() => {
    if (nested) return;
    const step = (from: number, dir: 1 | -1) => {
      if (visibleItems.length === 0) return -1;
      const start = from < 0 ? (dir === 1 ? -1 : 0) : from;
      // Next enabled row, wrapping.
      for (let n = 1; n <= visibleItems.length; n += 1) {
        const i = (start + dir * n + visibleItems.length * n) % visibleItems.length;
        if (!visibleItems[i]?.disabled) return i;
      }
      return -1;
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      const inSearch = document.activeElement === searchInputRef.current;
      if (e.key === "Escape") {
        e.preventDefault();
        close();
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        setActive((i) => {
          const next = step(i, 1);
          if (next >= 0) rowRefs.current[next]?.scrollIntoView?.({ block: "nearest" });
          return next;
        });
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setActive((i) => {
          const next = step(i, -1);
          if (next >= 0) rowRefs.current[next]?.scrollIntoView?.({ block: "nearest" });
          return next;
        });
      } else if (e.key === "Home" && !inSearch) {
        if (firstEnabled >= 0) {
          e.preventDefault();
          setActive(firstEnabled);
          rowRefs.current[firstEnabled]?.scrollIntoView?.({ block: "nearest" });
        }
      } else if (e.key === "End" && !inSearch) {
        if (lastEnabled >= 0) {
          e.preventDefault();
          setActive(lastEnabled);
          rowRefs.current[lastEnabled]?.scrollIntoView?.({ block: "nearest" });
        }
      } else if (e.key === "Enter") {
        if (active >= 0) {
          const item = visibleItems[active];
          if (item && !item.disabled) {
            e.preventDefault();
            choose(item);
          }
        }
      }
    };
    // Double safety beside main.js's blur close: a pointerdown outside
    // the panel closes the overlay.
    const onDown = (e: PointerEvent) => {
      if (panelRef.current && !panelRef.current.contains(e.target as Node)) {
        close();
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("pointerdown", onDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("pointerdown", onDown);
    };
  }, [active, firstEnabled, lastEnabled, visibleItems, nested]);

  if (nested) {
    return (
      <NestedContextMenu
        key={generation}
        items={items}
        x={menuState.x}
        y={menuState.y}
        width={requestedWidth}
      />
    );
  }

  const hasAnyIcon = visibleItems.some(hasItemIcon);
  const closeFallback = text("Close", "关闭");
  const emptyFallback = text("No matching tabs", "没有匹配的标签页");
  const activeDescendant = active >= 0 && active < visibleItems.length ? contextRowDomId(active) : undefined;

  const rowsBody = (
    <>
      {searchable && visibleItems.length === 0 && !isHydrateStub ? (
        <div className={cn(MENU_NOTE, "w-full max-w-none px-2 py-3 text-center")}>
          {emptyLabel ?? emptyFallback}
        </div>
      ) : null}
      {visibleItems.map((item, i) => {
        const showSection = Boolean(item.sectionTitle) && (!searchable || !query.trim());
        const isActive = i === active && !item.disabled;
        const closeText = item.closeLabel ?? closeFallback;
        return (
          <div key={item.id}>
            {item.separatorBefore ? <div className={MENU_SEPARATOR} /> : null}
            {showSection ? (
              <div className={GROUP_LABEL}>{item.sectionTitle}</div>
            ) : null}
            <div
              id={contextRowDomId(i)}
              ref={(node) => { rowRefs.current[i] = node; }}
              role={typeof item.checked === "boolean" ? "menuitemcheckbox" : "menuitem"}
              aria-checked={item.checked}
              aria-disabled={item.disabled || undefined}
              data-highlighted={isActive ? "" : undefined}
              tabIndex={-1}
              className={cn(
                itemCls(isActive, Boolean(item.danger)),
                isActive && item.danger && FLAT_ACTIVE_DANGER,
              )}
              style={
                item.disabled
                  ? { opacity: 0.55, cursor: "default", color: "var(--text-muted)" }
                  : undefined
              }
              onMouseEnter={() => {
                if (!item.disabled) setActive(i);
              }}
              onClick={() => choose(item)}
            >
              {item.description ? <MenuOptionContent glyph={isMenuGlyph(item.glyph) ? item.glyph : undefined} label={item.label} description={item.description} checked={item.checked} /> : <>
              {hasAnyIcon ? (
                <span
                  className={cn(
                    "inline-flex w-[16px] shrink-0 items-center justify-center",
                    item.danger && "[&_.menu-row-icon]:text-[var(--accent-red)]",
                  )}
                  aria-hidden={!hasItemIcon(item) || undefined}
                >
                  {hasItemIcon(item) ? <ItemIcon item={item} /> : null}
                </span>
              ) : null}
              <span
                className={requestedWidth
                  ? "min-w-0 flex-1 truncate"
                  : "flex-1 whitespace-nowrap"}
              >
                {item.label}
              </span>
              {item.badge ? <span className={MENU_TAG}>{item.badge}</span> : null}
              <ItemKeys item={item} />
              <ItemCheck item={item} />
              {item.closeId ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={closeText}
                  title={closeText}
                  className="ml-0.5 size-(--ui-control-inline) shrink-0 rounded-sm text-text-muted hover:text-text-bright"
                  onClick={(event) => {
                    event.stopPropagation();
                    mainMenuBridge()?.choose(item.closeId!, { keepOpen: true });
                  }}
                >
                  <X size={12} aria-hidden="true" />
                </Button>
              ) : null}</>}
            </div>
          </div>
        );
      })}
    </>
  );

  return (
    // The view is 24px (gutter) wider/taller than the panel on every side
    // for the drop shadow. Pin the panel top-LEFT at the gutter offset —
    // main.js places the view so the panel's top-left lands on the anchor.
    // Deliberately no right/bottom: the box must not constrain the panel's
    // intrinsic size, since that size is what gets measured and reported.
    <div
      style={{
        position: "absolute",
        top: 24,
        left: 24,
        display: "flex",
        justifyContent: "flex-start",
        alignItems: "flex-start",
      }}
    >
      {/* Generic menus keep their intrinsic width unless the caller supplies
         a finite width. Bookmark folders use the finite form so imported
         titles truncate instead of expanding the overlay. */}
      <div
        ref={panelRef}
        className={MENU_PANEL}
        style={{
          width: requestedWidth || "max-content",
          minWidth: 180,
          maxWidth: requestedWidth ? "calc(100vw - 48px)" : undefined,
          maxHeight: searchable ? "min(440px, calc(100vh - 48px))" : "calc(100vh - 48px)",
          overflowY: searchable ? "hidden" : "auto",
        }}
        role="menu"
        aria-activedescendant={activeDescendant}
      >
        {searchable ? (
          <>
            <div className="mb-1 border-b border-[var(--border)] px-0.5 pb-1.5 pt-0.5">
              <SearchInput
                ref={searchInputRef}
                value={query}
                onChange={setQuery}
                placeholder={searchPlaceholder}
                aria-label={searchPlaceholder}
                className="h-(--ui-button-h-sm)"
              />
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto" style={{ maxHeight: "340px" }}>
              {rowsBody}
            </div>
          </>
        ) : (
          rowsBody
        )}
      </div>
    </div>
  );
}

// Static export: useSearchParams needs a Suspense boundary at prerender.
export default function Page() {
  return (
    <Suspense fallback={null}>
      <ContextMenuOverlayPage />
    </Suspense>
  );
}
