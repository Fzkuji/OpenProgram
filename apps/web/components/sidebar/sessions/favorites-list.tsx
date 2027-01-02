"use client";

/**
 * The pinned programs: rows of the sidebar's navigation, under its own links.
 *
 * Reads ordered keys from `programsMeta.favorites` (both workflow names and
 * `"app:<id>"` application keys) together with available workflows and enabled
 * applications. On a wide sidebar's one line they are icons behind the links'
 * (sidebar.module.css .navLine); those the line has no room for are in a menu
 * at its end. Closed, the sidebar keeps their icons as it does its links'.
 */

import { memo, useRef } from "react";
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
  unpinKey,
  type PinnedEntry,
} from "@/lib/abilities/pinned-items";
import { setPendingRunFunction } from "@/lib/execution/use-pending-run-function";
import { useTranslation } from "@/lib/i18n";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { activateOnKey, cn } from "@/lib/utils";
import { MovesOn } from "../moves";
import { keyFocus, SIDEBAR_ROW_ACTION_ICON, sidebarNavIconClass, sidebarNavItemClass } from "../nav-classes";
import styles from "../sidebar.module.css";
import { useSidebarMenu } from "../use-sidebar-menu";
import { useLineRoom } from "../use-wide-list";
import { FUNCTION_ICONS, normalizeIcon } from "./function-icons";
import { useRowDrag } from "./use-row-drag";
import { usePinnedEntries } from "../use-pinned-entries";

type IconName = keyof typeof FUNCTION_ICONS;
const item = cn(itemCls(false), MENU_ITEM_STATES);

/** `line`: they stand on the wide sidebar's one line. */
export const FavoritesList = memo(function FavoritesList({ line = false }: { line?: boolean }) {
  const { entries, meta } = usePinnedEntries();
  const { text } = useTranslation();
  const router = useAppRouter();
  const launcher = useApplicationLauncher(() => router.push("/chat"));
  const room = useLineRoom(entries.length);

  // With too many for the line, its last place is the menu's.
  const shown = line && entries.length > room ? entries.slice(0, Math.max(0, room - 1)) : entries;
  const rest = entries.slice(shown.length);
  const keys = shown.map((entry) => entry.key);
  const { carrying, rowProps } = useRowDrag(keys, line, (next) => void persistProgramsMeta({
    favorites: mergeReorderedKeys([...next, ...rest.map((entry) => entry.key)], meta?.favorites ?? []),
    folders: meta?.folders || {},
    icons: meta?.icons || {},
  }));
  const iconOf = (entry: PinnedEntry) =>
    normalizeIcon(entry.kind === "workflow" ? meta?.icons?.[entry.fn.name] : undefined);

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

  return (
    <>
      {launcher.dialog}
      <MovesOn form={[carrying, rest.length > 0, ...keys].join()} />
      {entries.length ? (
        <div className={line ? "contents" : "flex shrink-0 flex-col gap-px px-[8px] pt-px"} data-carrying={carrying || undefined} data-pinned-programs="">
          {shown.map((entry) => (
            <PinnedRow
              key={entry.key}
              line={line}
              entry={entry}
              iconName={iconOf(entry)}
              dragProps={rowProps(entry.key)}
              onActivate={() => activateEntry(entry)}
              onManage={() => router.push(entry.kind === "application" ? "/applications" : "/programs")}
              onUnpin={() => void unpinKey(entry.key)}
            />
          ))}
          {rest.length ? (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button type="button" className={sidebarNavItemClass + " rail-row bg-transparent"} data-flip="program:more"
                  aria-label={text(`${rest.length} more programs`, `还有 ${rest.length} 个程序`)}>
                  <span className={sidebarNavIconClass}><MoreHorizontal size={20} aria-hidden="true" /></span>
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" side="bottom" sideOffset={4} className={cn(MENU_PANEL, "min-w-[180px] text-text-primary")}>
                {rest.map((entry) => (
                  <DropdownMenuItem key={entry.key} className={item} onSelect={() => activateEntry(entry)}>
                    <MenuRow icon={<ProgramIcon entry={entry} iconName={iconOf(entry)} size={16} />} label={entry.label} />
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
          ) : null}
        </div>
      ) : null}
    </>
  );
});

/** An application's tile, as large as the drawing inside a 20px glyph, or a workflow's glyph. */
function ProgramIcon({ entry, iconName, size = 20, iconRef }: {
  entry: PinnedEntry; iconName: IconName; size?: number; iconRef?: React.Ref<AnimatedNavIconHandle>;
}) {
  // A logo fills its box, a line icon of 20px draws 17 to 18.5 of it: at 18px they look one size.
  if (entry.kind === "application") return <ApplicationIcon icon={entry.app.icon} id={entry.app.id} size={Math.min(size, 18)} />;
  const WorkflowIcon = FUNCTION_ICONS[iconName];
  return <WorkflowIcon ref={iconRef} size={size} />;
}

function PinnedRow({ line, entry, iconName, dragProps, onActivate, onManage, onUnpin }: {
  line: boolean;
  entry: PinnedEntry;
  iconName: IconName;
  dragProps: React.HTMLAttributes<HTMLElement>;
  onActivate: () => void;
  onManage: () => void;
  onUnpin: () => void;
}) {
  const { text } = useTranslation();
  const menu = useSidebarMenu();
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  const application = entry.kind === "application";

  return (
    <div
      {...dragProps}
      {...keyFocus}
      role="button"
      tabIndex={0}
      className={cn(sidebarNavItemClass, "rail-row relative select-none", styles.reflow)}
      data-flip={`program:${entry.key}`}
      data-flip-carry={line ? undefined : "row"}
      data-menu-host=""
      data-menu-open={menu.open ? "" : undefined}
      data-tip={entry.tip}
      data-pinned-key={entry.key}
      data-pinned-kind={entry.kind}
      onClick={onActivate}
      onKeyDown={(event) => { if (event.target === event.currentTarget) activateOnKey(onActivate)(event); }}
      onContextMenu={(event) => menu.show(event, [])}
      onMouseEnter={() => iconRef.current?.startAnimation?.()}
      onMouseLeave={() => iconRef.current?.stopAnimation?.()}
    >
      {/* Lazy-mount Radix DropdownMenu strictly while this pinned row's menu
          is open so reparenting FavoritesList across 0 <-> 2 column crossings
          mounts zero idle popper trees. */}
      {menu.open ? (
        <span
          className="contents"
          onClick={(event) => event.stopPropagation()}
          onContextMenu={(event) => {
            event.preventDefault();
            event.stopPropagation();
          }}
        >
          <DropdownMenu open onOpenChange={menu.onOpenChange}>
            <DropdownMenuTrigger asChild>
              <span aria-hidden="true" tabIndex={-1} className="pointer-events-none absolute size-0" style={menu.at} />
            </DropdownMenuTrigger>
            <DropdownMenuContent
              align="start"
              side="bottom"
              sideOffset={4}
              onCloseAutoFocus={(event) => event.preventDefault()}
              className={cn(MENU_PANEL, "min-w-[180px] text-text-primary")}
            >
              <DropdownMenuItem onSelect={onActivate} className={item}>
                <MenuRow glyph={application ? "square-arrow-right-up" : "play"} label={application ? text("Open", "打开") : text("Run", "运行")} />
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={onManage} className={item}>
                <MenuRow glyph={application ? "widget-2" : "box"}
                  label={application ? text("View in Applications", "在应用中查看") : text("View in Programs", "在程序中查看")} />
              </DropdownMenuItem>
              <DropdownMenuSeparator className={MENU_SEPARATOR} />
              <DropdownMenuItem onSelect={onUnpin} className={item}>
                <MenuRow glyph="pin" label={text("Unpin", "取消固定")} />
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </span>
      ) : null}
      <span className={sidebarNavIconClass} aria-hidden="true">
        <ProgramIcon entry={entry} iconName={iconName} iconRef={iconRef} />
      </span>
      <span className="sidebar-nav-text relative flex min-w-0 items-center" data-flip={`label:${entry.key}`}>
        <span className="sidebar-nav-label title-fade min-w-0 flex-1 overflow-hidden whitespace-nowrap leading-[20px]">{entry.label}</span>
        <button
          type="button"
          onPointerDown={(event) => event.stopPropagation()}
          onClick={(event) => {
            event.stopPropagation();
            if (menu.open) menu.close();
            else menu.show(event, []);
          }}
          aria-label={text(`Options for ${entry.label}`, `${entry.label} 的操作`)}
          aria-haspopup="menu"
          aria-expanded={menu.open}
          data-state={menu.open ? "open" : "closed"}
          className={cn(styles.programMenu, `ui-list-item-action absolute top-1/2 flex size-(--ui-list-action-size) -translate-y-1/2
            items-center justify-center text-text-muted
            opacity-0 pointer-events-none transition-[opacity,background-color,color] duration-150 ease-out
            group-hover:opacity-100 group-hover:pointer-events-auto
            focus-visible:opacity-100 focus-visible:pointer-events-auto focus-visible:outline-none
            data-[state=open]:opacity-100 data-[state=open]:pointer-events-auto
            data-[state=open]:bg-bg-selected data-[state=open]:text-text-bright
            hover:bg-bg-selected hover:text-text-bright`)}
        >
          <MoreHorizontal size={SIDEBAR_ROW_ACTION_ICON} aria-hidden="true" />
        </button>
      </span>
    </div>
  );
}
