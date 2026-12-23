"use client";

/**
 * The Tasks page's Inbox: what always-on Agents and scheduled task runs left
 * for the user, across every conversation. "Waiting for your decision" holds
 * approval reports (they stay until the user writes in that conversation);
 * "New" holds findings, finished work and scheduled results (they stay until
 * the conversation is opened). A row's icon says where it came from: the
 * Agent's avatar, or the calendar for a scheduled task. Open goes to the
 * conversation, where the report is a message.
 */
import { useMemo, useState } from "react";
import { CalendarDays, ChevronRight } from "lucide-react";
import { InboxIcon, RefreshCwIcon } from "@/components/animated-icons";
import { AgentAvatarById } from "@/components/agents/agent-avatar";
import { reportKindTag } from "@/components/agents/always-on-labels";
import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { ManageEmptyState, ManagePage, ManageRow, ManageSubnav, ManageSummary, managePageStyles as shared } from "@/components/ui/manage-page";
import { groupPending, openPendingItem, type PendingItem } from "@/lib/agents/pending-inbox";
import { useTranslation } from "@/lib/i18n";
import { pendingWhen } from "./inbox-format";
import type { TasksHeader } from "./tasks-tabs";

type InboxFilter = "all" | "approval" | "finding" | "done";

function kindBadgeVariant(kind: PendingItem["kind"]): BadgeVariant {
  if (kind === "approval") return "warning";
  if (kind === "done") return "success";
  return "muted";
}

export function TasksInbox({
  header,
  items,
  onRefresh,
  refreshing = false,
}: {
  header: TasksHeader;
  items: PendingItem[];
  onRefresh?: () => void;
  refreshing?: boolean;
}) {
  const { text } = useTranslation();
  const [filter, setFilter] = useState<InboxFilter>("all");

  const counts = useMemo(() => ({
    all: items.length,
    approval: items.filter((item) => item.kind === "approval").length,
    finding: items.filter((item) => item.kind === "finding").length,
    done: items.filter((item) => item.kind === "done").length,
  }), [items]);

  const filtered = useMemo(
    () => (filter === "all" ? items : items.filter((item) => item.kind === filter)),
    [items, filter],
  );
  const { decide, news } = groupPending(filtered);

  const row = (item: PendingItem) => {
    const primaryTitle = item.task_id && item.task_title ? item.task_title : item.title;
    const secondaryTitle = item.task_id && item.task_title && item.title && item.title !== item.task_title
      ? item.title
      : "";
    return (
      <ManageRow
        key={`${item.session_id}:${item.report_id}`}
        icon={item.task_id
          ? <CalendarDays size={16} aria-label={text("Scheduled task", "定时任务")} />
          : <AgentAvatarById agentId={item.agent_id} size={16} />}
        name={primaryTitle}
        meta={(
          <Badge variant={kindBadgeVariant(item.kind)} dot={item.kind === "approval"}>
            {reportKindTag(item.kind, text)}
          </Badge>
        )}
        description={[
          item.task_id ? text("Scheduled task", "定时任务") : item.agent_name,
          secondaryTitle,
          item.body.split("\n")[0],
          pendingWhen(item.at, text),
        ].filter(Boolean).join(" · ")}
        onClick={() => openPendingItem(item)}
        actions={<ChevronRight size={14} aria-hidden className="text-text-muted" />}
      />
    );
  };
  const group = (name: string, rows: PendingItem[]) => rows.length > 0 && (
    <section className="mb-[16px]">
      <h2 className={shared.sectionHeader}><span>{name}</span><span>{rows.length}</span></h2>
      {rows.map(row)}
    </section>
  );

  return (
    <ManagePage>
      {header({
        toolbar: items.length > 0
          ? <ManageSummary>{text(`${items.length} need you`, `${items.length} 项等你处理`)}</ManageSummary>
          : undefined,
        actions: onRefresh ? [
          {
            label: text("Refresh", "刷新"),
            onClick: onRefresh,
            icon: RefreshCwIcon,
            iconOnly: true,
            disabled: refreshing,
          },
        ] : undefined,
      })}
      {items.length > 0 && (
        <ManageSubnav
          tabs={[
            { id: "all", label: text("All", "全部"), count: counts.all },
            { id: "approval", label: text("Decisions", "待决定"), count: counts.approval },
            { id: "finding", label: text("Findings", "发现"), count: counts.finding },
            { id: "done", label: text("Finished", "已完成"), count: counts.done },
          ]}
          activeTab={filter}
          onTabChange={(id) => setFilter(id as InboxFilter)}
          ariaLabel={text("Inbox filters", "收件箱筛选")}
          panelId="tasks-inbox-panel"
        />
      )}
      <main id="tasks-inbox-panel" className={shared.body}>
        {items.length === 0 ? (
          <ManageEmptyState
            icon={<InboxIcon size={20} />}
            title={text("Nothing waiting", "没有等你处理的事")}
            description={text(
              "Decisions and findings from always-on Agents and scheduled tasks show up here until you deal with them.",
              "常驻 Agent 和定时任务要你决定的事和新发现会列在这里，处理完或看过就消失。",
            )}
          />
        ) : filtered.length === 0 ? (
          <ManageEmptyState
            compact
            icon={<InboxIcon size={20} />}
            title={text("Nothing in this filter", "此分类下没有待办")}
            description={text("Try switching back to All to see every waiting report.", "切换回“全部”查看所有待处理报告。")}
          />
        ) : (
          <>
            {group(text("Waiting for your decision", "等你决定"), decide)}
            {group(text("New", "新发现"), news)}
          </>
        )}
      </main>
    </ManagePage>
  );
}
