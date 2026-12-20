"use client";

import type { ReactNode } from "react";
import { ChevronRight, MoreHorizontal } from "lucide-react";

import { SolarIcon } from "@/components/solar-icons/solar-icon";
import { DropdownMenu, DropdownMenuContent, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import { activateOnKey } from "@/lib/utils";
import { keyFocus, sidebarNavIconClass, sidebarNavItemClass, sidebarProjectActionClass, SIDEBAR_ROW_ACTION_ICON } from "../nav-classes";
import styles from "../sidebar.module.css";
import { useSidebarMenu } from "../use-sidebar-menu";
import { StateDot } from "./state-dot";

export interface GroupHeadingProps {
  /** The computer the group is of, for what looks for it in the page. */
  machineId?: string;
  icon: ReactNode;
  /** The icon's key, when it stands elsewhere in another form of the sidebar (moves.tsx). */
  iconFlip?: string;
  name: string;
  /** Its chats, loaded or not; of them, those that run and those that need the user. */
  count: number;
  running: number;
  attention: number;
  /** In place of those figures: it cannot be reached. */
  away?: ReactNode;
  collapsed: boolean;
  onToggle: () => void;
  /** The items of its ⋯ menu, which takes the count's place under the pointer. */
  menuItems?: ReactNode;
}

/**
 * The heading of a group of the list, the pinned things' and each computer's
 * alike: one row of the list's own height, the same folded, open, hovered and
 * focused. Narrow it is written as a project's row is (sidebar.module.css
 * .lane). The icon, the name and the fold chevron, and at the end, over its
 * projects' counts, what goes on in it and how many chats it has. The whole
 * row folds it. A new chat starts in a project, so it is the projects that
 * have a ＋.
 */
export function GroupHeading({ machineId, icon, iconFlip, name, count, running, attention, away, collapsed, onToggle, menuItems }: GroupHeadingProps) {
  const { text } = useTranslation();
  const menu = useSidebarMenu();
  const figure = (key: "running" | "attention", value: number, tip: string) => value ? (
    // The name comes first: too narrow for both, the line over the list has the figures.
    <span className="flex shrink-0 items-center gap-[4px] @max-[239px]:hidden" data-tip={tip} {...{ [`data-machine-${key}`]: value }}>
      <StateDot state={key === "running" ? "working" : "needs_input"} size={7} />{value}
    </span>
  ) : null;
  const row = (
    <div
      role="button"
      tabIndex={0}
      aria-expanded={!collapsed}
      data-group-heading=""
      data-flip={`heading:${machineId ?? "pinned"}`}
      data-machine-section={machineId}
      // Its name shows beside it only when the row has cut it off.
      onPointerEnter={(event) => {
        const label = event.currentTarget.querySelector<HTMLElement>("[data-group-name]")!;
        if (label.scrollWidth > label.clientWidth) event.currentTarget.dataset.tip = name;
        else delete event.currentTarget.dataset.tip;
      }}
      onClick={onToggle}
      onContextMenu={menuItems ? (event) => menu.show(event, []) : undefined}
      onKeyDown={(event) => { if (event.target === event.currentTarget) activateOnKey(onToggle)(event); }}
      data-menu-open={menu.open ? "" : undefined}
      {...keyFocus}
      data-menu-host=""
      className={sidebarNavItemClass + " relative select-none"}
    >
      {menuItems ? (
        <DropdownMenuTrigger asChild>
          <span aria-hidden="true" tabIndex={-1} className="pointer-events-none absolute size-0" style={menu.at} />
        </DropdownMenuTrigger>
      ) : null}
      <span className={sidebarNavIconClass} {...(iconFlip ? { "data-flip": iconFlip, "data-flip-carry": "over" } : null)}>{icon}</span>
      <span className="flex min-w-0 flex-1 items-center gap-[6px]">
        <span data-group-name="" className="truncate font-medium leading-[20px] text-text-primary">{name}</span>
        <ChevronRight
          size={14}
          aria-hidden="true"
          data-group-chevron=""
          className="shrink-0 text-text-muted"
          style={{
            transform: collapsed ? "none" : "rotate(90deg)",
            transition: "transform var(--motion-disclosure-open) var(--ease-disclosure), opacity var(--motion-fast) var(--ease-standard)",
          }}
        />
      </span>
      <span data-flip-end="" className="flex shrink-0 items-center gap-[8px] text-fs-xs leading-[16px] tabular-nums text-text-muted">
        {away ?? <>
          {figure("attention", attention, text(`${attention} need you`, `${attention} 个需要处理`))}
          {figure("running", running, text(`${running} running`, `${running} 个运行中`))}
        </>}
        <span className="relative">
          <span data-group-count="" className={menuItems
            ? "transition-opacity duration-150 group-hover:opacity-0 group-data-[key-focus]:opacity-0 group-data-[menu-open]:opacity-0" : undefined}>{count}</span>
          {menuItems ? (
            <button
              type="button"
              aria-label={text(`Options for ${name}`, `${name} 的选项`)}
              aria-haspopup="menu"
              aria-expanded={menu.open}
              onPointerDown={(event) => event.stopPropagation()}
              onClick={(event) => {
                event.stopPropagation();
                if (menu.open) menu.close();
                else menu.show(event, []);
              }}
              className={sidebarProjectActionClass + " " + styles.machineMenu
                + " opacity-0 transition-opacity duration-150 focus:opacity-100 group-hover:opacity-100 group-data-[key-focus]:opacity-100 group-data-[menu-open]:opacity-100 hover:text-text-bright"}
            >
              <MoreHorizontal size={SIDEBAR_ROW_ACTION_ICON} aria-hidden="true" />
            </button>
          ) : null}
        </span>
      </span>
    </div>
  );
  return menuItems ? (
    <DropdownMenu open={menu.open} onOpenChange={menu.onOpenChange} modal={false}>
      {row}
      <DropdownMenuContent align="start" side="bottom" sideOffset={4} onCloseAutoFocus={(event) => event.preventDefault()}
        onClick={(event) => event.stopPropagation()} className={MENU_PANEL + " min-w-[180px] text-text-primary"}>
        {menuItems}
      </DropdownMenuContent>
    </DropdownMenu>
  ) : row;
}

/** The heading of what is pinned: chats, projects and whole computers. */
export function PinnedHeading(props: Pick<GroupHeadingProps, "count" | "running" | "attention" | "collapsed" | "onToggle">) {
  const { text } = useTranslation();
  return <GroupHeading {...props} name={text("Pinned", "置顶")} icon={<SolarIcon name="pin" size={18} motionPreset="none" aria-hidden="true" />} />;
}
