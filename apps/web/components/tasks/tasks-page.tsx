"use client";

/**
 * Tasks: one page for both ends of unattended work, like Codex's
 * Automations. Inbox lists what always-on Agents and scheduled task runs
 * left for the user; Scheduled lists the tasks, as a list or a calendar.
 */
import { useContext, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { QueryClientContext } from "@tanstack/react-query";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { ManagePage, ManagePageHeader, managePageStyles as shared } from "@/components/ui/manage-page";
import { ScheduledTasks } from "@/components/scheduler/scheduler-page";
import { readTasks, TASKS_KEY } from "@/components/scheduler/scheduler-reads";
import { isAbort, lastKept, readUntilAnswered } from "@/lib/abilities/kept-read";
import { usePendingInbox } from "@/lib/agents/pending-inbox";
import { useTranslation } from "@/lib/i18n";
import { TasksInbox } from "./tasks-inbox";
import { coerceTasksTab, openingTab, readRememberedTab, rememberTab, type TasksHeader, type TasksTab } from "./tasks-tabs";

export function TasksPage() {
  const { text } = useTranslation();
  const router = useRouter();
  const asked = coerceTasksTab(useSearchParams()?.get("tab"));
  const inbox = usePendingInbox();
  const queryClient = useContext(QueryClientContext);
  const [refreshingInbox, setRefreshingInbox] = useState(false);
  const [tab, setTab] = useState<TasksTab | null>(() => asked);
  const [scheduledCount, setScheduledCount] = useState<number | undefined>(() => lastKept<unknown[]>(TASKS_KEY)?.length);

  // Sync only when the URL's `?tab=` query itself changes (links, redirects, browser history).
  const [followed, setFollowed] = useState(asked);
  if (followed !== asked) {
    setFollowed(asked);
    if (asked) setTab(asked);
  }

  // Pick the opening tab once the inbox is known; never overrides a tab already chosen.
  useEffect(() => {
    if (asked || !inbox.loaded) return;
    setTab((current) => current ?? openingTab(null, inbox.items.length, readRememberedTab()));
  }, [asked, inbox.loaded, inbox.items.length]);

  // The Scheduled tab's count while the Inbox is shown.
  useEffect(() => {
    const controller = new AbortController();
    readUntilAnswered(TASKS_KEY, readTasks, controller.signal)
      .then(data => setScheduledCount((data as unknown[]).length))
      .catch(cause => { if (!isAbort(cause)) console.warn("[tasks] read failed", cause); });
    return () => controller.abort();
  }, []);

  function choose(next: string) {
    const chosen = coerceTasksTab(next);
    if (!chosen) return;
    setTab(chosen);
    rememberTab(chosen);
    if (asked !== chosen) router.replace(`/tasks?tab=${chosen}`, { scroll: false });
  }

  const header: TasksHeader = ({ toolbar, actions }) => (
    <ManagePageHeader
      title={text("Tasks", "任务")}
      tabs={[
        { id: "inbox", label: text("Inbox", "收件箱"), count: inbox.loaded ? inbox.items.length : undefined },
        { id: "scheduled", label: text("Scheduled", "定时任务"), count: scheduledCount },
      ]}
      activeTab={tab ?? undefined}
      onTabChange={choose}
      tabLabel={text("Tasks", "任务")}
      toolbar={toolbar}
      actions={actions}
    />
  );

  async function refreshInbox() {
    if (!queryClient || refreshingInbox) return;
    setRefreshingInbox(true);
    try {
      await queryClient.invalidateQueries({ queryKey: ["always-on-pending"] });
    } finally {
      setRefreshingInbox(false);
    }
  }

  if (tab === "inbox") {
    return (
      <TasksInbox
        header={header}
        items={inbox.items}
        onRefresh={() => { void refreshInbox(); }}
        refreshing={refreshingInbox}
      />
    );
  }
  if (tab === "scheduled") return <ScheduledTasks header={header} onCountChange={setScheduledCount} />;
  return (
    <ManagePage>
      {header({})}
      <main className={shared.body}>
        <DelayedLoading loading delayMs={300} rows={4} />
      </main>
    </ManagePage>
  );
}
