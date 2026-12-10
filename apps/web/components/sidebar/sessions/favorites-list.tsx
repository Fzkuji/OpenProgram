"use client";

/**
 * Unified Pinned list (`sidebar.favorite_functions` -> "Pinned" / "快捷入口").
 *
 * Reads ordered keys from `programsMeta.favorites` (both workflow names and
 * `"app:<id>"` application keys) together with available workflows and enabled
 * applications to render one draggable FLIP-reordered list.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { Reorder } from "framer-motion";
import { MoreHorizontal } from "lucide-react";

import { ApplicationIcon } from "@/components/applications/application-icon";
import { useApplicationLauncher } from "@/components/applications/use-application-launcher";
import { type AnimatedNavIconHandle } from "@/components/animated-icons";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import {
  MENU_ITEM_STATES,
  MENU_PANEL,
  MENU_SEPARATOR,
  itemCls,
} from "@/components/ui/menu/menu-styles";
import { openFunctionForm } from "@/lib/abilities/functions-actions";
import {
  mergeReorderedKeys,
  persistProgramsMeta,
  resolvePinnedEntries,
  unpinKey,
  type PinnedEntry,
} from "@/lib/abilities/pinned-items";
import { setPendingRunFunction } from "@/lib/execution/use-pending-run-function";
import { useTranslation } from "@/lib/i18n";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { cn } from "@/lib/utils";
import { SIDEBAR_ROW_ACTION_ICON, sidebarNavIconClass } from "../nav-classes";
import { useSidebarMenu } from "../use-sidebar-menu";
import { FUNCTION_ICONS, normalizeIcon } from "./function-icons";
import { useWindowGlobals } from "../use-window-globals";

export function FavoritesList(): React.ReactElement | null {
  const { availableFunctions, programsMeta, appRows = [] } = useWindowGlobals();
  const { text } = useTranslation();
  const router = useAppRouter();
  const launcher = useApplicationLauncher(() => router.push("/chat"));

  const programsFavorites = programsMeta?.favorites;
  const rawFavorites = useMemo(
    () => (Array.isArray(programsFavorites) ? programsFavorites : []),
    [programsFavorites],
  );

  // Local copy of the pinned order; drag updates stay local until drag end.
  const [order, setOrder] = useState<string[]>(rawFavorites);
  const orderRef = useRef<string[]>(order);
  useEffect(() => {
    orderRef.current = order;
  }, [order]);

  // Suppress click activation immediately after finishing a drag.
  const [dragGuard, setDragGuard] = useState(false);

  useEffect(() => {
    setOrder((prev) => {
      if (
        prev.length === rawFavorites.length
        && prev.every((item, index) => item === rawFavorites[index])
      ) {
        return prev;
      }
      return rawFavorites;
    });
  }, [rawFavorites]);

  const items = useMemo(
    () => resolvePinnedEntries(order, availableFunctions || [], appRows),
    [order, availableFunctions, appRows],
  );

  if (items.length === 0) {
    return launcher.error ? (
      <div role="alert" className="px-[8px] py-[4px] text-fs-xs text-destructive">
        {launcher.error}
      </div>
    ) : (
      <>{launcher.dialog}</>
    );
  }

  function activateEntry(entry: PinnedEntry) {
    if (entry.kind === "application") {
      if (entry.app.definition) {
        void launcher.launch(entry.app.definition);
        return;
      }
      if (entry.app.builtinTab) {
        useCenterTabs.getState().openBuiltinTab(entry.app.builtinTab);
        router.push("/chat");
      }
      return;
    }

    // Read pathname at click time so the sidebar list never subscribes to route changes.
    const pathname = window.location.pathname;
    const onChat = pathname === "/chat" || pathname.startsWith("/s/");
    if (!onChat) {
      setPendingRunFunction({
        name: entry.fn.name,
        cat: entry.fn.category || "user",
      });
      router.push("/chat");
      return;
    }
    void openFunctionForm(entry.fn.name);
  }

  function handleReorder(next: PinnedEntry[]) {
    const merged = mergeReorderedKeys(
      next.map((item) => item.key),
      orderRef.current,
    );
    orderRef.current = merged;
    setOrder(merged);
  }

  function commitOrder() {
    const nextOrder = orderRef.current;
    const same =
      rawFavorites.length === nextOrder.length
      && rawFavorites.every((key, index) => key === nextOrder[index]);
    if (same) return;
    void persistProgramsMeta({
      favorites: nextOrder,
      folders: programsMeta?.folders || {},
      icons: programsMeta?.icons || {},
    });
  }

  return (
    <>
      {launcher.dialog}
      {launcher.error ? (
        <div role="alert" className="px-[8px] py-[4px] text-fs-xs text-destructive">
          {launcher.error}
        </div>
      ) : null}
      <Reorder.Group
        axis="y"
        values={items}
        onReorder={handleReorder}
        className="m-0 flex list-none flex-col gap-0 p-0"
      >
        {items.map((entry) => (
          <PinnedRow
            key={entry.key}
            entry={entry}
            iconName={normalizeIcon(
              entry.kind === "workflow"
                ? programsMeta?.icons?.[entry.fn.name]
                : undefined,
            )}
            dragGuard={dragGuard}
            onDragStart={() => setDragGuard(true)}
            onDragEnd={() => {
              commitOrder();
              window.setTimeout(() => setDragGuard(false), 50);
            }}
            onActivate={() => activateEntry(entry)}
            onManage={() => {
              router.push(entry.kind === "application" ? "/applications" : "/programs");
            }}
            onUnpin={() => void unpinKey(entry.key)}
          />
        ))}
      </Reorder.Group>
    </>
  );
}

function PinnedRow({
  entry,
  iconName,
  dragGuard,
  onDragStart,
  onDragEnd,
  onActivate,
  onManage,
  onUnpin,
}: {
  entry: PinnedEntry;
  iconName: keyof typeof FUNCTION_ICONS;
  dragGuard: boolean;
  onDragStart: () => void;
  onDragEnd: () => void;
  onActivate: () => void;
  onManage: () => void;
  onUnpin: () => void;
}) {
  const { text } = useTranslation();
  const menu = useSidebarMenu();
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  const WorkflowIcon = FUNCTION_ICONS[iconName];

  function openMenu(e: React.MouseEvent<HTMLElement>) {
    menu.show(e, []);
  }

  return (
    <Reorder.Item
      value={entry}
      layout="position"
      onDragStart={onDragStart}
      onDragEnd={onDragEnd}
      className="list-none"
      whileDrag={{
        scale: 1.02,
        boxShadow: "var(--shadow)",
        zIndex: 5,
      }}
      transition={{ type: "spring", stiffness: 600, damping: 40 }}
    >
      <DropdownMenu open={menu.open} onOpenChange={menu.onOpenChange}>
        <div
          className="ui-list-item group relative shrink-0 overflow-hidden text-text-primary
            !cursor-grab active:!cursor-grabbing select-none"
          onClick={(e) => {
            if (dragGuard) {
              e.preventDefault();
              e.stopPropagation();
              return;
            }
            onActivate();
          }}
          onContextMenu={openMenu}
          onMouseEnter={() => {
            if (entry.kind === "workflow") iconRef.current?.startAnimation?.();
          }}
          onMouseLeave={() => {
            if (entry.kind === "workflow") iconRef.current?.stopAnimation?.();
          }}
          data-tip={entry.tip}
          data-pinned-key={entry.key}
          data-pinned-kind={entry.kind}
        >
          <span className={sidebarNavIconClass} aria-hidden="true">
            {entry.kind === "application" ? (
              <ApplicationIcon icon={entry.app.icon} id={entry.app.id} size={20} />
            ) : (
              <WorkflowIcon ref={iconRef} size={20} />
            )}
          </span>
          <span className="min-w-0 flex-1 truncate text-fs-base">{entry.label}</span>
          <DropdownMenuTrigger asChild>
            <span
              aria-hidden="true"
              tabIndex={-1}
              className="pointer-events-none fixed size-0"
              style={menu.open ? { left: menu.point.x, top: menu.point.y } : undefined}
            />
          </DropdownMenuTrigger>
          <button
            type="button"
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              if (menu.open) menu.close();
              else openMenu(e);
            }}
            aria-label={text(`Options for ${entry.label}`, `${entry.label} 的操作`)}
            aria-haspopup="menu"
            aria-expanded={menu.open}
            data-state={menu.open ? "open" : "closed"}
            className="ui-list-item-action ui-list-item-action-slot absolute top-1/2 flex size-(--ui-list-action-size) -translate-y-1/2
              items-center justify-center text-text-muted
              opacity-0 pointer-events-none transition-[opacity,background-color,color] duration-150 ease-out
              group-hover:opacity-100 group-hover:pointer-events-auto
              focus-visible:opacity-100 focus-visible:pointer-events-auto focus-visible:outline-none
              data-[state=open]:opacity-100 data-[state=open]:pointer-events-auto
              data-[state=open]:bg-bg-selected data-[state=open]:text-text-bright
              hover:bg-bg-selected hover:text-text-bright"
          >
            <MoreHorizontal size={SIDEBAR_ROW_ACTION_ICON} aria-hidden="true" />
          </button>
        </div>
        <DropdownMenuContent
          align="start"
          side="bottom"
          sideOffset={4}
          onCloseAutoFocus={(e) => e.preventDefault()}
          onClick={(e) => e.stopPropagation()}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
          }}
          className={cn(MENU_PANEL, "min-w-[180px] text-text-primary")}
        >
          <DropdownMenuItem
            onSelect={onActivate}
            className={cn(itemCls(false), MENU_ITEM_STATES)}
          >
            <MenuRow
              glyph={entry.kind === "application" ? "square-arrow-right-up" : "play"}
              label={entry.kind === "application" ? text("Open", "打开") : text("Run", "运行")}
            />
          </DropdownMenuItem>
          <DropdownMenuItem
            onSelect={onManage}
            className={cn(itemCls(false), MENU_ITEM_STATES)}
          >
            <MenuRow
              glyph={entry.kind === "application" ? "widget-2" : "box"}
              label={
                entry.kind === "application"
                  ? text("View in Applications", "在应用中查看")
                  : text("View in Programs", "在程序中查看")
              }
            />
          </DropdownMenuItem>
          <DropdownMenuSeparator className={MENU_SEPARATOR} />
          <DropdownMenuItem
            onSelect={onUnpin}
            className={cn(itemCls(false), MENU_ITEM_STATES)}
          >
            <MenuRow glyph="pin" label={text("Unpin", "取消固定")} />
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </Reorder.Item>
  );
}
