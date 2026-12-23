"use client";

import { useEffect } from "react";
import { Plus } from "lucide-react";
import { ProjectIcon } from "@/components/projects/project-icon";
import { SolarIcon } from "@/components/solar-icons";
import { MachineIcon } from "@/components/machines/machine-icon";
import { LOCAL_ID, ensureMachines, findMachine, useMachines } from "@/lib/machines/store";
import { activateOnKey } from "@/lib/utils";
import { useTranslation } from "@/lib/i18n";
import { keyFocus, sidebarNavIconClass, sidebarNavItemClass, sidebarProjectActionClass, SIDEBAR_ROW_ACTION_ICON } from "../nav-classes";
import styles from "../sidebar.module.css";
import type { ActivityState } from "./activity";
import { GROUP_FIGURES_CLASS, GroupFigures } from "./state-dot";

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
 * at the row's end, as a chat row shows its agent: the machine's icon (14px)
 * with its connection dot, then its name in small muted text, at most 60%
 * of the row. It stays in view while the buttons show, moved left to stand beside
 * them. Chat rows never show a machine. */
export function ProjectGroupHeader({
  name, parent,
  path,
  machineId,
  machineName,
  collapsed,
  onToggle,
  onNewSession,
  newSessionTitle,
  dragProps,
  onMove,
  reorderHint,
  icon, logoUrl, menuTrigger, menuOpen = false, count, running = 0, attention = 0, state,
}: {
  name: string;
  /** The folder it is in, when another project here has the same name. */
  parent?: string;
  path: string;
  /** The machine the folder is on; nothing is shown for this computer. */
  machineId?: string;
  /** What to call it where Settings does not list it. */
  machineName?: string;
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
  /** The project's chats, loaded or not. */
  count?: number;
  /** Running and needs-you counts among the project's chats. */
  running?: number;
  attention?: number;
  /** The state that speaks for them, as a chat's own mark shows it. */
  state?: ActivityState;
  /** The project menu is open: the name fades early (list-row.css) and
   *  the + stays shown, as on hover. */
  menuOpen?: boolean;
}) {
  const { t } = useTranslation();
  const stateWord: Record<ActivityState, string> = {
    needs_input: t("sidebar.needs_input"), working: t("sidebar.running"), failed: t("sidebar.failed"), unread: t("sidebar.unread"),
  };
  const hasFallbackState = !attention && !running && (state === "failed" || state === "unread");
  const showFigures = Boolean(attention || running || hasFallbackState || count);
  const remote = !!machineId && machineId !== LOCAL_ID;
  const machines = useMachines((s) => s.items);
  const machine = remote ? findMachine(machines, machineId) : null;
  useEffect(() => {
    if (remote) void ensureMachines();
  }, [remote]);
  return (
    <div
      {...dragProps}
      {...keyFocus}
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
      {/* Beside a machine the name ends before the buttons, so it keeps the plain fade. */}
      <span className={"sidebar-nav-label min-w-0 flex-1 overflow-hidden whitespace-nowrap leading-[20px] title-fade" + (remote ? "" : " title-fade-two")}>{name}{parent ? <span className="ml-[6px] font-normal text-text-muted">{parent}</span> : null}</span>
      {remote ? (
        // Small and muted, like a chat row's agent mark, but it never hides:
        // the row is acted on while hovered, and that is when the machine
        // matters. It moves left by the width of the + and the ⋯ on hover,
        // on focus and while the menu is open, and stands beside them.
        <span
          className="ml-[6px] flex min-w-0 max-w-[60%] shrink-0 items-center gap-[4px] text-fs-xs leading-[16px] text-text-muted
            transition-[margin] duration-150 group-hover:mr-[var(--project-actions-w)] group-data-[key-focus]:mr-[var(--project-actions-w)]"
          style={{
            "--project-actions-w": "calc(2 * var(--ui-list-action-size) + 6px)",
            ...(menuOpen ? { marginRight: "var(--project-actions-w)" } : null),
          } as React.CSSProperties}
          data-tip={machine?.name ?? machineName ?? machineId}
          data-project-machine={machineId}
        >
          <MachineIcon machine={machine} size={14} />
          <span className="truncate">{machine?.name ?? machineName ?? machineId}</span>
        </span>
      ) : null}
      {showFigures ? (
        // What goes on in the project and how many chats it has; they step aside for the buttons.
        <span
          data-flip-end=""
          className={GROUP_FIGURES_CLASS + " transition-opacity duration-150 group-hover:opacity-0 group-data-[key-focus]:opacity-0"}
          style={menuOpen ? { opacity: 0 } : undefined}
        >
          <GroupFigures
            attention={attention}
            running={running}
            state={state}
            stateLabel={state ? stateWord[state] : undefined}
            attrPrefix="project"
          />
          {count ? <span data-project-count="">{count}</span> : null}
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
          className={sidebarProjectActionClass + " text-text-muted opacity-0 pointer-events-none transition-opacity duration-150 group-hover:opacity-100 group-hover:pointer-events-auto focus-visible:opacity-100 focus-visible:pointer-events-auto focus-visible:outline-none group-data-[menu-open]:opacity-100 group-data-[menu-open]:pointer-events-auto group-data-[key-focus]:opacity-100 group-data-[key-focus]:pointer-events-auto hover:text-text-bright"}
        >
          <Plus size={SIDEBAR_ROW_ACTION_ICON} strokeWidth={2} />
        </button>
        {menuTrigger}
      </div>
    </div>
  );
}
