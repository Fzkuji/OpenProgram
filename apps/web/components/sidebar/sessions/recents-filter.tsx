"use client";

/**
 * RecentsFilter — the sliders-icon dropdown on the "Recents" header.
 *
 * Replicates Claude.ai/code's filter menu: a CASCADING menu where each
 * row shows its current value + a ▸ chevron and opens a flyout
 * sub-menu to the right. Built on Radix `DropdownMenu`
 * (Root / Sub / SubTrigger / SubContent / Item) — the same nested-menu
 * primitive Claude uses (`role="menuitem" aria-haspopup="menu"`).
 *
 * Rows mirror Claude exactly:
 *   Status · Project · Environment · Last activity
 *   ──────────────── (separator)
 *   Group by · Sort by
 *
 * Status / Last activity are applied by the sidebar today; Project /
 * Environment are wired to the view-pref store but have a single "All"
 * option until a backend supplies the lists (the UI is complete and
 * ready — the filtering hook just needs real data).
 *
 * View prefs persist per-browser via `useRecentsView` / `setRecentsView`
 * (lib/recents-view.ts).
 */

import { Fragment, useMemo, useRef, useState } from "react";
import { ChevronRight } from "lucide-react";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { CHECK_SLOT_PAD, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MachineGroupLabel } from "@/components/machines/machine-group-label";
import { useMachines } from "@/lib/machines/store";
import { machineSections } from "@/lib/projects/machine-sections";
import type { MoveTarget } from "./list-context";
import { cn } from "@/lib/utils";
import { useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import { conversationTotals } from "@/lib/session-store/conversation-views";
import { GalleryVerticalEndIcon, type AnimatedNavIconHandle } from "@/components/animated-icons";
import { HEADER_ACTION_BUTTON } from "./activity-header";
import {
  useRecentsView,
  setRecentsView,
  DEFAULT_RECENTS_VIEW,
  type RecentsShow,
  type RecentsStatus,
  type RecentsGroupBy,
  type RecentsSort,
  type RecentsActivity,
  type RecentsSource,
} from "@/lib/prefs/recents-view";
import { MenuCheck } from "@/components/ui/menu/menu-check";

// Panel chrome = the canonical MENU_PANEL (the exact same frame as the
// topbar dropdowns and the Recents ⋮ context menu — one shared style so
// every menu in the app reads identically). Portal/layer/motion come from
// the shared `@/components/ui/dropdown-menu` wrapper.
const surface = MENU_PANEL + " text-text-primary";

// A cascading row (SubTrigger / flyout Item) on the shared `itemCls`
// (32px tall · 13px) so these match the context-menu + topbar rows.
const rowCls =
  itemCls(false) +
  " select-none outline-none data-[state=open]:bg-accent" +
  " data-[state=open]:text-text-bright data-[highlighted]:bg-accent" +
  " data-[highlighted]:text-text-bright";

export function RecentsFilter({
  projects = [],
  parents,
  onCollapseAllProjects,
  onExpandRecentProjects,
  onArchiveOldChats,
}: {
  projects?: readonly MoveTarget[];
  /** The parent folder that tells a project from its like on the same computer. */
  parents?: ReadonlyMap<string, string>;
  onCollapseAllProjects?: () => void;
  onExpandRecentProjects?: () => void;
  onArchiveOldChats?: () => void;
} = {}) {
  const { t, text } = useTranslation();
  const view = useRecentsView();
  const [open, setOpen] = useState(false);
  const iconRef = useRef<AnimatedNavIconHandle>(null);

  const loadedArchived = useSessionStore((s) => conversationTotals(s.conversations).archived);
  const storeArchivedCount = useSessionStore((s) => s.archivedCount);
  const archivedLoaded = useSessionStore((s) => s.archivedLoaded);
  const machines = useMachines((s) => s.items);
  const projectOptions = useMemo<Option<string>[]>(() => {
    const parentOf = (id: string) => parents?.get(id) ?? "";
    const sorted = [...projects].sort((a, b) => a.name.localeCompare(b.name) || parentOf(a.id).localeCompare(parentOf(b.id)));
    const sections = machineSections(sorted, machines.map((machine) => machine.id));
    return [
      ["all", t("sidebar.all_projects")],
      ...(sections ?? [{ machine: "", members: sorted }]).flatMap(({ machine, name, members }) => members.map(
        ({ id, name: own }, index): Option<string> => [
          id, parentOf(id) ? `${parentOf(id)} / ${own}` : own,
          index || !machine ? undefined : <MachineGroupLabel id={machine} name={name} />,
        ])),
    ];
  }, [projects, parents, machines, t]);

  const archivedCount = archivedLoaded ? loadedArchived : Math.max(storeArchivedCount, loadedArchived);

  // A filter that hides conversations lights the trigger so it is visible
  // without opening the menu. Grouping and sort order only arrange the list,
  // so they leave it the same grey as the bell beside it. Status is hidden
  // and inactive in Project grouping mode, so ignore stale status values there.
  const active =
    (view.groupBy !== "project" && view.status !== DEFAULT_RECENTS_VIEW.status) ||
    view.project !== DEFAULT_RECENTS_VIEW.project ||
    view.source !== DEFAULT_RECENTS_VIEW.source ||
    view.lastActivity !== DEFAULT_RECENTS_VIEW.lastActivity ||
    view.show !== DEFAULT_RECENTS_VIEW.show;

  return (
    <DropdownMenu open={open} onOpenChange={setOpen}>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={t("sidebar.filter")}
          data-tip={t("sidebar.filter")}
          onClick={(e) => e.stopPropagation()}
          onMouseEnter={() => iconRef.current?.startAnimation?.()}
          onMouseLeave={() => iconRef.current?.stopAnimation?.()}
          className={
            HEADER_ACTION_BUTTON +
            // Stay lit while the menu is open — driven off the component's
            // own `open` state (reliable base utilities) rather than a
            // data-[state] Tailwind variant, which didn't generate here.
            (open ? " bg-bg-hover" : "") +
            (open || active
              ? " text-text-secondary"
              : " text-text-muted")
          }
        >
          <GalleryVerticalEndIcon ref={iconRef} size={16} aria-hidden="true" />
        </button>
      </DropdownMenuTrigger>

      <DropdownMenuContent
        align="end"
        sideOffset={6}
        className={surface + " min-w-[176px]"}
        onClick={(e) => e.stopPropagation()}
      >
        <Row<RecentsShow>
          label={text("Show", "显示")}
          value={view.show}
          options={[
            ["all", t("sidebar.filter_all")],
            ["running", t("sidebar.running")],
            ["attention", text("Needs you", "需要处理")],
            ["unread", t("sidebar.unread")],
          ]}
          onPick={(show) => setRecentsView({ show })}
        />
        {view.groupBy !== "project" && <Row<RecentsStatus>
          label={t("sidebar.status")}
          value={view.status}
          options={[
            ["active", t("sidebar.status_active")],
            ["archived", t("sidebar.status_archived")],
            ["all", t("sidebar.status_all")],
          ]}
          counts={{ archived: archivedCount }}
          onPick={(status) => setRecentsView({ status })}
        />}
        <Row<string>
          label={t("sidebar.project")}
          value={view.project}
          options={projectOptions}
          onPick={(project) => setRecentsView({ project })}
        />
        <Row<RecentsSource>
          label={text("Source", "来源")}
          value={view.source}
          options={[
            ["all", t("sidebar.filter_all")],
            ["openprogram", "OpenProgram"],
            ["external", text("External agents", "外部 Agent")],
            ["channel", text("Channels", "消息渠道")],
          ]}
          onPick={(source) => setRecentsView({ source })}
        />
        <Row<RecentsActivity>
          label={t("sidebar.last_activity")}
          value={view.lastActivity}
          options={[
            ["all", t("sidebar.activity_all")],
            ["1d", t("sidebar.activity_1d")],
            ["7d", t("sidebar.activity_7d")],
            ["30d", t("sidebar.activity_30d")],
          ]}
          onPick={(lastActivity) => setRecentsView({ lastActivity })}
        />

        <DropdownMenuSeparator className={MENU_SEPARATOR} />

        <Row<RecentsGroupBy>
          label={t("sidebar.group_by")}
          value={view.groupBy}
          options={[
            ["none", t("sidebar.group_date")],
            ["project", t("sidebar.group_project")],
            ["state", t("sidebar.group_state")],
            ["flat", t("sidebar.group_none")],
          ]}
          // "None" (flat) sits last, set off by a divider — like Claude.
          separateLast
          onPick={(groupBy) =>
            setRecentsView(groupBy === "project" ? { groupBy, status: DEFAULT_RECENTS_VIEW.status } : { groupBy })
          }
        />
        <Row<RecentsSort>
          label={text("Chat order", "聊天排序")}
          value={view.sort}
          options={[
            ["title", t("sidebar.sort_title")],
            ["created", t("sidebar.sort_created")],
            ["recency", t("sidebar.sort_recency")],
          ]}
          onPick={(sort) => setRecentsView({ sort, sortDirection: sort === "title" ? "asc" : view.sortDirection })}
        />
        <Row<"asc" | "desc">
          label={text("Chat direction", "聊天排序方向")}
          value={view.sortDirection}
          options={[["desc", text("Newest first / Z–A", "新到旧 / Z–A")], ["asc", text("Oldest first / A–Z", "旧到新 / A–Z")]]}
          onPick={(sortDirection) => setRecentsView({ sortDirection })}
        />
        {view.groupBy === "project" ? <Row
          label={text("Project order", "项目排序")}
          value={view.projectSort}
          options={[["recency", text("Recent activity first", "最近活动优先")], ["oldest", text("Oldest activity first", "最早活动优先")], ["name", text("Name", "名称")], ["manual", text("Manual", "手动")]]}
          onPick={(projectSort) => setRecentsView({ projectSort })}
        /> : null}
        {view.groupBy === "project" && (onCollapseAllProjects || onExpandRecentProjects) ? (
          <>
            <DropdownMenuSeparator className={MENU_SEPARATOR} />
            {onExpandRecentProjects ? (
              <DropdownMenuItem onSelect={onExpandRecentProjects} className={rowCls}>
                <MenuRow glyph="folder-open" label={text("Expand recent projects", "仅展开近期活跃项目")} />
              </DropdownMenuItem>
            ) : null}
            {onCollapseAllProjects ? (
              <DropdownMenuItem onSelect={onCollapseAllProjects} className={rowCls}>
                <MenuRow glyph="folder" label={text("Collapse all projects", "折叠全部项目")} />
              </DropdownMenuItem>
            ) : null}
          </>
        ) : null}
        {onArchiveOldChats ? (
          <>
            <DropdownMenuSeparator className={MENU_SEPARATOR} />
            <DropdownMenuItem onSelect={onArchiveOldChats} className={rowCls}>
              <MenuRow glyph="archive" label={text("Archive old chats…", "归档旧会话…")} />
            </DropdownMenuItem>
          </>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** A value, its label, and what stands over it as the first of a group. */
type Option<T extends string> = [value: T, label: string, heading?: React.ReactNode];

/** One cascading row: ``label   <currentValue> ›`` that opens a flyout
 *  of options with an amber check on the selected one. A single-option
 *  row (Project / Environment until backed) still opens — the flyout
 *  just shows the one choice, keeping the layout consistent and ready
 *  for more options later. */
function Row<T extends string>({
  label,
  value,
  options,
  onPick,
  separateLast,
  counts,
}: {
  label: string;
  value: T;
  options: Option<T>[];
  onPick: (v: T) => void;
  /** Optional per-option count badge (e.g. how many archived sessions). */
  counts?: Partial<Record<T, number>>;
  /** Render a divider before the last option (e.g. "None" in Group by). */
  separateLast?: boolean;
}) {
  const current = options.find(([v]) => v === value)?.[1] ?? "";
  return (
    <DropdownMenuSub>
      <DropdownMenuSubTrigger className={cn(rowCls, "gap-3")}>
        <span className="flex-1 whitespace-nowrap text-left">{label}</span>
        <span className="max-w-[160px] truncate text-text-muted">{current}</span>
        <ChevronRight size={14} className="shrink-0 text-text-muted" />
      </DropdownMenuSubTrigger>
      <DropdownMenuSubContent className={surface + " min-w-[160px]"} sideOffset={8} alignOffset={-4}>
        {options.map(([val, optLabel, heading], i) => {
          const selected = val === value;
          const divider = separateLast && i === options.length - 1;
          return (
            <Fragment key={val}>
              {divider ? (
                <DropdownMenuSeparator className={MENU_SEPARATOR} />
              ) : null}
              {heading}
              <DropdownMenuItem onSelect={() => onPick(val)} className={rowCls}>
                <span className="flex-1 text-left">{optLabel}</span>
                {counts?.[val] ? (
                  <span className="shrink-0 text-text-muted">
                    {counts[val]}
                  </span>
                ) : null}
                {selected ? (
                  <MenuCheck />
                ) : (
                  <span className={CHECK_SLOT_PAD} />
                )}
              </DropdownMenuItem>
            </Fragment>
          );
        })}
      </DropdownMenuSubContent>
    </DropdownMenuSub>
  );
}
