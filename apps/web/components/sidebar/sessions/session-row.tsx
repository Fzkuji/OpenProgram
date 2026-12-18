"use client";

import { memo, useContext, useMemo } from "react";
import { useTranslation } from "@/lib/i18n";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { activityTs } from "@/lib/session-store/conversation-views";
import type { ConvSummary } from "@/lib/session-store/types";
import { activityState, type ActivityState } from "./activity";
import { ConvRow, type ConvRowActivity } from "./conv-item";
import { labelFor, type LegacyConv } from "./helpers";
import { ListContext, type NamedProject } from "./list-context";

/** A project's chats move to every project but their own. */
const otherProjects = new WeakMap<readonly NamedProject[], Map<string, NamedProject[]>>();
function projectsBut(projects: readonly NamedProject[], home: string): NamedProject[] {
  let byHome = otherProjects.get(projects);
  if (!byHome) otherProjects.set(projects, byHome = new Map());
  let others = byHome.get(home);
  if (!others) byHome.set(home, others = projects.filter((project) => project.id !== home));
  return others;
}

/** One conversation of the list: its row, with what the list knows about it. */
export const SessionRow = memo(function SessionRow({ conv: row }: { conv: ConvSummary }) {
  const { t, text, locale } = useTranslation();
  const list = useContext(ListContext);
  const { actions, selection } = list;
  const conv = row as LegacyConv;
  const { id } = conv;
  const handlers = useMemo(() => ({
    onClick: (event?: React.MouseEvent<HTMLElement>) => actions.click(id, event),
    onOpenInNewTab: () => actions.openInNewTab(id),
    onRename: (title: string) => actions.rename(id, title),
    onAutoRename: () => actions.autoRename(id),
    onTogglePin: () => actions.togglePin(id),
    onToggleArchive: () => actions.toggleArchive(id),
    onMoveToGroup: (group: string) => actions.moveToGroup(id, group),
    onMoveToProject: (projectId: string) => actions.moveToProject(id, projectId),
    onCopyLink: () => actions.copyLink(id),
    onExport: (format: "md" | "html") => actions.exportAs(id, format),
    onDelete: () => actions.remove(id),
  }), [actions, id]);
  const running = list.running.has(id);
  const home = list.projectOf(id);
  const selected = selection.ids.includes(id);
  let activity: ConvRowActivity | undefined;
  if (list.activityAt !== null) {
    const state = activityState(conv, running);
    const words: Partial<Record<ActivityState, string>> = {
      needs_input: text("Needs input", "等待输入"),
      failed: text("Failed", "运行失败"),
      working: text("Running", "运行中"),
    };
    const word = state && words[state];
    activity = {
      project: home?.name,
      status: word ? { label: word, tone: state } : undefined,
      time: formatRelativeTime(activityTs(conv), locale === "zh" ? "zh" : "en", list.activityAt),
    };
  }
  return (
    <ConvRow
      conv={conv}
      label={labelFor(conv, t("sidebar.untitled"))}
      active={id === list.currentId}
      selected={selected}
      bulk={selected && selection.ids.length > 1 ? {
        count: selection.ids.length,
        projects: list.projects as NamedProject[] | undefined,
        onMoveToProject: actions.moveSelectionToProject,
        onMoveToGroup: actions.moveSelectionToGroup,
        onArchive: actions.archiveSelection,
        onDelete: actions.removeSelection,
        onClear: actions.clearSelection,
      } : undefined}
      running={running}
      groups={list.groups as string[]}
      projects={list.projects && projectsBut(list.projects, home?.id ?? "")}
      dragProps={list.dragProps?.(id, home?.id ?? "")}
      activity={activity}
      {...handlers}
    />
  );
});
