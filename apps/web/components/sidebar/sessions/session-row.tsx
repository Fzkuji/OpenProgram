"use client";

import { memo, useContext, useMemo } from "react";
import { useTranslation } from "@/lib/i18n";
import { LOCAL_ID } from "@/lib/machines/store";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { activityTs } from "@/lib/session-store/conversation-views";
import type { ConvSummary } from "@/lib/session-store/types";
import { ConvRow, type ConvRowActivity } from "./conv-item";
import { labelFor, type LegacyConv } from "./helpers";
import { projectKeeper } from "@/lib/projects/machine-sections";
import { exportConversation, type ExportFormat } from "@/lib/chat/export-conversation";
import { saveAsRoutine } from "@/lib/routines/menu-actions";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { ListContext, type MoveTarget } from "./list-context";

/** A project's chats move to every project but their own that the same OpenProgram keeps. */
const otherProjects = new WeakMap<readonly MoveTarget[], Map<string, MoveTarget[]>>();
function projectsBut(projects: readonly MoveTarget[], home: string, keeper: string): MoveTarget[] {
  let byHome = otherProjects.get(projects);
  if (!byHome) otherProjects.set(projects, byHome = new Map());
  const key = `${keeper}\n${home}`;
  let others = byHome.get(key);
  if (!others) byHome.set(key, others = projects.filter(({ id }) => id !== home && projectKeeper(id) === keeper));
  return others;
}

/** Where a selection can go together: nowhere when more than one OpenProgram keeps its chats. */
function projectsForAll(projects: readonly MoveTarget[], keepers: readonly string[]): MoveTarget[] {
  const [keeper, ...others] = new Set(keepers);
  return others.length ? [] : projects.filter(({ id }) => projectKeeper(id) === keeper);
}

/** One conversation of the list: its row, with what the list knows about it. */
export const SessionRow = memo(function SessionRow({ conv: row }: { conv: ConvSummary }) {
  const { t, locale } = useTranslation();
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
    onExport: (format: ExportFormat) => exportConversation(id, format),
    onShare: () => openShareDialog({ kind: "conversation", sessionId: id }),
    onSaveRoutine: () => saveAsRoutine(id),
    onDelete: () => actions.remove(id),
  }), [actions, id]);
  const running = list.running.has(id);
  const home = list.projectOf(id);
  const selected = selection.ids.includes(id);
  let activity: ConvRowActivity | undefined;
  if (list.activityAt !== null) {
    activity = {
      project: home?.name,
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
        projects: list.projects && projectsForAll(list.projects, selection.ids.map(list.keeperOf)),
        onMoveToProject: actions.moveSelectionToProject,
        onMoveToGroup: actions.moveSelectionToGroup,
        onArchive: actions.archiveSelection,
        onDelete: actions.removeSelection,
        onClear: actions.clearSelection,
      } : undefined}
      running={running}
      groups={list.groups as string[]}
      projects={list.projects && projectsBut(list.projects, home?.id ?? "", list.keeperOf(id))}
      dragProps={conv.pinned ? undefined : list.dragProps?.(id, home?.id ?? "")}
      activity={activity}
      machineId={(list.rowMachines || conv.pinned) && conv.machine_id && conv.machine_id !== LOCAL_ID ? conv.machine_id : undefined}
      machineName={home?.machine_name}
      {...handlers}
    />
  );
});
