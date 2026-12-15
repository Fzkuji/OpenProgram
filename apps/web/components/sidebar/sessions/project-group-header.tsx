"use client";

import { useEffect } from "react";
import { Plus } from "lucide-react";
import { ProjectIcon } from "@/components/projects/project-icon";
import { SolarIcon } from "@/components/solar-icons";
import { MachineIcon } from "@/components/machines/machine-icon";
import { LOCAL_ID, ensureMachines, findMachine, useMachines } from "@/lib/machines/store";
import { activateOnKey } from "@/lib/utils";
import { sidebarNavIconClass, sidebarNavItemClass, sidebarProjectActionClass, SIDEBAR_ROW_ACTION_ICON } from "../nav-classes";
import styles from "../sidebar.module.css";

/* ---- project group header (Group-by → Project mode) --------------
 * The EXACT nav-row recipe the Functions/Chats links use: `ui-list-item`
 * box (32px) via sidebarNavItemClass, a folder in the standard 16px
 * icon slot that is open while the group is expanded and closed while it
 * is collapsed (the row's only expand/collapse cue), normal-weight label
 * — plus the new-session ＋ and the options ⋯ at the row end, the same
 * size and right edge as a chat row's ⋯. At rest the name runs to the row's
 * end like a chat title; the buttons lie over that end and appear on hover,
 * when the row has focus or while its menu is open, and then the name's
 * fade, as on a chat title, starts early enough to pass under both. The project's path lives in the
 * row's title tooltip. A project on another machine shows that machine
 * right of its name: the machine's icon with its connection dot, then its
 * name in small muted text. Chat rows never show a machine. */
export function ProjectGroupHeader({
  name,
  path,
  machineId,
  collapsed,
  onToggle,
  onNewSession,
  newSessionTitle,
  dragProps,
  onMove,
  reorderHint,
  icon, logoUrl, menuTrigger, menuOpen = false,
}: {
  name: string;
  path: string;
  /** The machine the folder is on; nothing is shown for this computer. */
  machineId?: string;
  collapsed: boolean;
  onToggle: () => void;
  onNewSession: () => void;
  newSessionTitle: string;
  dragProps: React.HTMLAttributes<HTMLDivElement>;
  onMove: (direction: -1 | 1) => void;
  reorderHint: string;
  icon?: string;
  logoUrl?: string;
  menuTrigger: React.ReactNode;
  /** The project menu is open: the name fades early (list-row.css) and
   *  the + stays shown, as on hover. */
  menuOpen?: boolean;
}) {
  const remote = !!machineId && machineId !== LOCAL_ID;
  const machines = useMachines((s) => s.items);
  const machine = remote ? findMachine(machines, machineId) : null;
  useEffect(() => {
    if (remote) void ensureMachines();
  }, [remote]);
  return (
    <div
      {...dragProps}
      className={sidebarNavItemClass + " " + styles.projectHeader + " " + styles.reflow
        + " relative"
        + " select-none cursor-grab active:cursor-grabbing"}
      data-project-header=""
      data-menu-open={menuOpen ? "" : undefined}
      role="button"
      tabIndex={0}
      aria-expanded={!collapsed}
      title={[path, reorderHint].filter(Boolean).join("\n")}
      aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
      onClick={(event) => {
        dragProps.onClick?.(event);
        if (!event.defaultPrevented) onToggle();
      }}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.altKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
          event.preventDefault();
          onMove(event.key === "ArrowUp" ? -1 : 1);
        } else activateOnKey(onToggle)(event);
      }}
    >
      <span className={sidebarNavIconClass}>
        {/* The folder opens and closes with the group — the only
            expand/collapse cue on the row. A custom icon or AI logo stays as set. */}
        <ProjectIcon
          logoUrl={logoUrl}
          icon={icon}
          size={20}
          radius="sm"
          open={!collapsed}
          fallback={<SolarIcon name={collapsed ? "folder" : "folder-open"} size={20} motionPreset="none" className="text-[var(--folder-color)]" aria-hidden="true" />}
        />
      </span>
      {/* Like a chat title: no ellipsis, the end fades out, and while the
          buttons show the fade starts earlier so the name passes under both. */}
      <span className="sidebar-nav-label min-w-0 flex-1 overflow-hidden whitespace-nowrap leading-[20px] title-fade title-fade-two">{name}</span>
      {remote ? (
        <span className="flex min-w-0 max-w-[45%] shrink items-center gap-[4px] text-fs-xs text-text-muted" data-project-machine={machineId}>
          <MachineIcon machine={machine} size={20} />
          <span className="truncate">{machine?.name ?? machineId}</span>
        </span>
      ) : null}
      {/* The buttons sit 4px inside the visible row edge, aligned with chat
          and pinned rows' ⋯. */}
      <div className="ui-list-item-action-slot absolute top-1/2 flex -translate-y-1/2 items-center gap-[2px]">
        <button
          type="button"
          title={newSessionTitle}
          aria-label={newSessionTitle}
          onClick={(e) => {
            e.stopPropagation();
            onNewSession();
          }}
          className={sidebarProjectActionClass + " text-text-muted opacity-0 transition-opacity duration-150 group-hover:opacity-100 focus:opacity-100 group-data-[menu-open]:opacity-100 hover:text-text-bright"}
        >
          <Plus size={SIDEBAR_ROW_ACTION_ICON} strokeWidth={2} />
        </button>
        {menuTrigger}
      </div>
    </div>
  );
}
