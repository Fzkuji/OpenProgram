"use client";

import { useEffect, useMemo, useState } from "react";
import dynamic from "next/dynamic";
import { Bell, CalendarClock, CirclePlay, Clock3, Eye, FolderInput, KeyRound, Link2, Pause, Pencil, Play, Trash2 } from "lucide-react";

import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { SearchInput } from "@/components/ui/search-input";
import { SimpleSelect } from "@/components/ui/select";
import {
  MANAGE_HEADER_SEARCH,
  ManageEmptyState,
  ManageIconButton,
  ManagePage,
  ManageRow,
  ManageSubnav,
  managePageStyles as shared,
} from "@/components/ui/manage-page";
import { Textarea } from "@/components/ui/textarea";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import type { TasksHeader } from "@/components/tasks/tasks-tabs";
import { PlusIcon, RefreshCwIcon } from "@/components/animated-icons";
import { useTranslation } from "@/lib/i18n";
import { dateText, type Text } from "@/lib/i18n/format";
import { isAbort, keep, lastKept, readKept, readUntilAnswered } from "@/lib/abilities/kept-read";
import { cn } from "@/lib/utils";
import { MEMORY_REFS_KEY, readMemoryRefs, readTasks, TASKS_KEY } from "./scheduler-reads";
import { EventAccountsDialog } from "./event-accounts-dialog";
import { EventTaskActivity } from "./event-task-activity";
import { readSources, refusalText, runNow } from "./event-task-api";
import { EventTaskFields } from "./event-task-fields";
import { eventMissing, eventWords, newEvent, type EventSources, type EventState, type TaskEvent } from "./event-task-model";
import styles from "./scheduler-page.module.css";
import {
  actionAccessibleName,
  calendarEmptyReason,
  calendarEventCount,
  calendarHiddenCounts,
  calendarWebhookCount,
  coerceSchedulerView,
  filterTasks,
  numberedTasks,
  SCHEDULER_VIEW_STORAGE_KEY,
  shouldShowSuggestions,
  taskCounts,
  formFromTask,
  taskPayload,
  taskState,
} from "./scheduler-view-model.mjs";
import { Input } from "@/components/ui/input";

// Schedule-X renders into the DOM, so the calendar never runs on the server.
const SchedulerCalendar = dynamic(() => import("./scheduler-calendar"), {
  ssr: false,
  loading: () => null,
});

type TaskType = "once" | "recurring" | "monitor" | "event" | "webhook";
type TaskFilter = "all" | TaskType;
type SchedulerView = "list" | "calendar";

function readStoredView(): SchedulerView {
  try {
    return coerceSchedulerView(window.localStorage.getItem(SCHEDULER_VIEW_STORAGE_KEY)) as SchedulerView;
  } catch {
    return "list";
  }
}

function storeView(view: SchedulerView) {
  try {
    window.localStorage.setItem(SCHEDULER_VIEW_STORAGE_KEY, view);
  } catch {
    // Storage may be blocked; the choice then lasts for this visit only.
  }
}

interface MemoryRef {
  workspace_id: string;
  memory_id: string;
  topic_path: string;
  content: string;
}

interface Task {
  id: string;
  title: string;
  type: TaskType;
  enabled: boolean;
  prompt?: string;
  command?: string;
  watch?: string;
  /** Shown to the user when it fires; with wake, the agent acts on it too. */
  reminder?: string;
  wake?: boolean;
  cron?: string;
  run_at?: string;
  /** What an event task waits for, and the state of its checks. */
  event?: TaskEvent;
  event_state?: EventState;
  /** A one-time task that has fired: how that run ended, or null when the
   *  run left no record (a reminder, or a run still going). */
  once_result?: { status: string | null };
  memory_refs: Array<Pick<MemoryRef, "workspace_id" | "memory_id">>;
}

function quietly(cause: unknown): void {
  if (!isAbort(cause)) console.warn("[scheduler] read failed", cause);
}

const EMPTY_FORM = {
  title: "",
  type: "once" as TaskType,
  prompt: "",
  reminder: "",
  command: "",
  watch: "",
  runAt: "",
  cron: "0 9 * * *",
  memoryId: "",
  event: { kind: "mail" } as TaskEvent,
  /** What an event task does: the agent works on the prompt, or the user is only told. */
  body: "prompt" as "prompt" | "reminder",
};

/** The Tasks page's Scheduled tab: every scheduled task, as a list or a calendar. */
export function ScheduledTasks({ header, onCountChange }: {
  header: TasksHeader;
  /** The task count, for the Tasks page's tab. */
  onCountChange?: (count: number) => void;
}) {
  const { text, locale } = useTranslation();
  // The kept lists draw at once and are read again behind them; until the
  // first task list arrives the panel stays empty.
  const [tasks, setTasks] = useState<Task[]>(() => lastKept<Task[]>(TASKS_KEY) ?? []);
  const [memoryRefs, setMemoryRefs] = useState<MemoryRef[]>(() => lastKept<MemoryRef[]>(MEMORY_REFS_KEY) ?? []);
  const [loading, setLoading] = useState(true);
  const [loadedOnce, setLoadedOnce] = useState(() => lastKept(TASKS_KEY) !== undefined);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<TaskFilter>("all");
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState(EMPTY_FORM);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [pageError, setPageError] = useState("");
  // A run started by hand: the task being started, then what came of it.
  const [starting, setStarting] = useState<string | null>(null);
  const [started, setStarted] = useState<{ id: string; text: string; failed: boolean } | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [view, setView] = useState<SchedulerView>("list");
  const [calendarTruncated, setCalendarTruncated] = useState(false);
  // The detail dialog keeps its task through the exit animation, like the
  // delete confirmation.
  const [detailId, setDetailId] = useState<string | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  // What event tasks can look at: read when the form or the accounts need it.
  const [sources, setSources] = useState<EventSources | null>(null);
  const [sourcesFailed, setSourcesFailed] = useState(false);
  const [sourcesRead, setSourcesRead] = useState(0);
  const [accountsOpen, setAccountsOpen] = useState(false);

  // localStorage is read after mount so the server render and the first
  // client render agree.
  useEffect(() => { setView(readStoredView()); }, []);

  function chooseView(next: SchedulerView) {
    setView(next);
    storeView(next);
  }

  function openDetail(taskId: string) {
    setDetailId(taskId);
    setDetailOpen(true);
  }

  // The Refresh button: one read, and its failure is said.
  async function reload() {
    setLoading(true);
    setPageError("");
    try {
      setTasks(await readKept(TASKS_KEY, readTasks) as Task[]);
      setLoadedOnce(true);
    } catch {
      setPageError(text("Could not load scheduled tasks", "无法加载定时任务"));
    } finally {
      setLoading(false);
    }
  }

  // A failed read keeps what is shown and is tried again quietly.
  useEffect(() => {
    const controller = new AbortController();
    readUntilAnswered(TASKS_KEY, readTasks, controller.signal)
      .then((data) => { setTasks(data as Task[]); setLoadedOnce(true); setLoading(false); })
      .catch(quietly);
    return () => controller.abort();
  }, []);
  // Only the form shows the memory a task can use.
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    readUntilAnswered(MEMORY_REFS_KEY, readMemoryRefs, controller.signal)
      .then((data) => setMemoryRefs(data as MemoryRef[]))
      .catch(quietly);
    return () => controller.abort();
  }, [open]);
  const sourcesWanted = accountsOpen || (open && form.type === "event");
  const sourcesQuestion = sourcesWanted ? `${sourcesRead} ${locale}` : null;
  const [sourcesAsked, setSourcesAsked] = useState(sourcesQuestion);
  if (sourcesAsked !== sourcesQuestion) {
    setSourcesAsked(sourcesQuestion);
    if (sourcesQuestion !== null) setSourcesFailed(false);
  }
  useEffect(() => {
    if (!sourcesWanted) return;
    const controller = new AbortController();
    readSources(locale === "zh", controller.signal).then((found) => {
      setSources(found);
      // The first look at them fills in what the form left open.
      setForm((current) => current.type === "event" && !current.event.account && !current.event.service && !current.event.channel
        && (current.event.kind === "mail" || current.event.kind === "calendar" || current.event.kind === "chat" || current.event.kind === "service")
        ? { ...current, event: { ...newEvent(current.event.kind, found), ...current.event, ...(current.event.kind === "chat" ? { channel: found.channels[0]?.channel } : {}) } } : current);
    }).catch((cause: unknown) => { if (!isAbort(cause)) { setSourcesFailed(true); console.warn("[scheduler] event sources not read", cause); } });
    return () => controller.abort();
  }, [sourcesWanted, sourcesRead, locale]);
  // A change made here is kept too, for the next visit.
  useEffect(() => {
    if (!loadedOnce) return;
    keep(TASKS_KEY, tasks);
    onCountChange?.(tasks.length);
  }, [loadedOnce, tasks, onCountChange]);

  const visible = useMemo(() => filterTasks(tasks, filter, search) as Task[], [filter, search, tasks]);
  const counts = useMemo(
    () => ({ ...taskCounts(tasks), webhook: calendarWebhookCount(tasks), event: calendarEventCount(tasks) }) as Record<TaskFilter, number>,
    [tasks],
  );

  const filters: Array<{ id: TaskFilter; label: string }> = [
    { id: "all", label: text("All tasks", "全部任务") },
    { id: "once", label: text("One-time", "一次性") },
    { id: "recurring", label: text("Recurring", "周期任务") },
    { id: "event", label: text("On events", "事件触发") },
    { id: "monitor", label: text("Monitors", "监控任务") },
    ...(counts.webhook > 0 || filter === "webhook"
      ? [{ id: "webhook" as const, label: text("Webhooks", "Webhook") }]
      : []),
  ];

  function begin(template?: Partial<typeof EMPTY_FORM>) {
    setEditingId(null);
    setForm({ ...EMPTY_FORM, ...template });
    setError("");
    setOpen(true);
  }

  // The same form edits an existing task; the server keeps its type and the
  // kind of its body, so only its title, time, prompt and memory change.
  function beginEdit(task: Task) {
    setEditingId(task.id);
    setForm({ ...EMPTY_FORM, ...(formFromTask(task) as Partial<typeof EMPTY_FORM>) });
    setError("");
    setDetailOpen(false);
    setOpen(true);
  }

  async function saveTask() {
    const existing = editingId ? tasks.find((task) => task.id === editingId) ?? null : null;
    const failed = existing ? text("Save failed", "保存失败") : text("Create failed", "创建失败");
    setSaving(true);
    setError("");
    try {
      // The task's own reference stands also while the list has not arrived.
      const selected = [...memoryRefs, ...(existing?.memory_refs ?? [])].find((ref) => ref.memory_id === form.memoryId);
      const payload = taskPayload({ ...form, title: form.title.trim() || eventTitle }, selected, existing);
      const response = await fetch(existing ? `/api/scheduler/tasks/${existing.id}` : "/api/scheduler/tasks", {
        method: existing ? "PATCH" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({})) as Task & { error?: unknown };
      if (!response.ok) {
        throw new Error(refusalText(data, locale === "zh", failed));
      }
      setTasks((current) => existing ? current.map((row) => row.id === existing.id ? data : row) : [...current, data]);
      setOpen(false);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : failed);
    } finally {
      setSaving(false);
    }
  }

  async function toggle(task: Task) {
    setPageError("");
    try {
      const response = await fetch(`/api/scheduler/tasks/${task.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !task.enabled }),
      });
      const updated = await response.json().catch(() => null) as Task | null;
      if (!response.ok || !updated) throw new Error(text("Could not update task", "无法更新任务"));
      setTasks((current) => current.map((row) => row.id === task.id ? updated : row));
    } catch (reason) {
      setPageError(reason instanceof Error ? reason.message : text("Could not update task", "无法更新任务"));
    }
  }

  async function run(task: Task) {
    setStarting(task.id);
    setStarted(null);
    try {
      await runNow(task.id, locale === "zh");
      setStarted({ id: task.id, failed: false, text: text(`“${task.title}” is running.`, `“${task.title}”已开始运行。`) });
    } catch (reason) {
      setStarted({ id: task.id, failed: true, text: `${task.title}: ${reason instanceof Error ? reason.message : String(reason)}` });
    } finally {
      setStarting(null);
    }
  }
  const startedNote = started && (
    <p className={started.failed ? styles.error : styles.calendarNote} role={started.failed ? "alert" : "status"}>{started.text}</p>
  );

  async function remove(task: Task): Promise<boolean> {
    setPageError("");
    try {
      const response = await fetch(`/api/scheduler/tasks/${task.id}`, { method: "DELETE" });
      if (!response.ok) throw new Error(text("Could not delete task", "无法删除任务"));
      setTasks((current) => current.filter((row) => row.id !== task.id));
      return true;
    } catch (reason) {
      setPageError(reason instanceof Error ? reason.message : text("Could not delete task", "无法删除任务"));
      return false;
    }
  }

  async function askDelete(task: Task) {
    if (deleting) return;
    const confirmed = await confirmAction({
      title: text("Delete scheduled task", "删除定时任务"),
      description: text(
        `“${task.title}” will stop running and be removed.`,
        `“${task.title}”将停止运行并被删除。`,
      ),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    });
    if (!confirmed) return;
    setDeleting(true);
    try {
      await remove(task);
    } finally {
      setDeleting(false);
    }
  }

  const activeCount = tasks.filter((task) => taskState(task) === "active").length;
  const filterTabs = filters.map((item) => ({ id: item.id, label: item.label, count: loadedOnce ? counts[item.id] : undefined }));
  // A reload replaces the whole list, so hold row mutations until it lands
  // instead of letting an older snapshot overwrite a newer change.
  const rowsBusy = loading || deleting;
  const detailTask = detailId ? tasks.find((task) => task.id === detailId) ?? null : null;
  const editingTask = editingId ? tasks.find((task) => task.id === editingId) ?? null : null;
  // A reference the list does not hold (yet) is named by its ID.
  const unlistedRef = editingTask?.memory_refs?.[0]?.memory_id;
  const { webhookCount, pausedCount } = calendarHiddenCounts(visible);
  const eventCount = calendarEventCount(visible);
  // An event task without a title is named after what it waits for.
  const eventTitle = form.type === "event" ? eventWords(form.event, text).slice(0, 200) : "";
  const eventReady = form.type !== "event" || (!eventMissing(form.event, text) && !!(form.body === "reminder" ? form.reminder : form.prompt).trim());
  const summaryText = loadedOnce && tasks.length > 0
    ? text(`${activeCount} of ${tasks.length} active`, `已启用 ${activeCount}/${tasks.length} 个`)
    : undefined;

  return (
    <ManagePage className={styles.view}>
        {header({
          toolbar: (
            <SearchInput
              className={MANAGE_HEADER_SEARCH}
              placeholder={text("Search tasks...", "搜索任务...")}
              value={search}
              onChange={setSearch}
            />
          ),
          actions: [
            { label: text("Refresh", "刷新"), onClick: () => void reload(), icon: RefreshCwIcon, iconOnly: true, disabled: loading },
            { label: text("Accounts for event tasks", "事件任务的账号"), onClick: () => setAccountsOpen(true), icon: <KeyRound size={16} aria-hidden />, iconOnly: true },
            { label: text("New task", "新建任务"), onClick: () => begin(), icon: PlusIcon, primary: true, disabled: !loadedOnce || loading },
          ],
        })}
        <ManageSubnav
          tabs={filterTabs}
          activeTab={filter}
          onTabChange={(id) => setFilter(id as TaskFilter)}
          summary={summaryText}
          ariaLabel={text("Task types", "任务类型")}
          panelId="scheduler-panel"
          end={(
            <ToggleGroup
              type="single" variant="segmented"
              value={view}
              onValueChange={(value) => { if (value) chooseView(value as SchedulerView); }}
              aria-label={text("Scheduled tasks view", "定时任务视图")}
            >
              <ToggleGroupItem value="list">{text("List", "列表")}</ToggleGroupItem>
              <ToggleGroupItem value="calendar">{text("Calendar", "日历")}</ToggleGroupItem>
            </ToggleGroup>
          )}
        />
        {pageError && <div className={shared.errorBar} role="alert">{pageError}</div>}
        {!detailOpen && startedNote}
        <main className="flex flex-col flex-1 min-w-0 min-h-0 overflow-hidden">
          <div
            id="scheduler-panel"
            role="tabpanel"
            aria-labelledby={`scheduler-panel-tab-${filter}`}
            className={view === "calendar" && loadedOnce
              ? "flex flex-col flex-1 min-w-0 min-h-0 gap-[8px] p-[16px_24px_24px] max-[760px]:p-[14px_16px_16px]"
              : styles.content}
          >
            {!loadedOnce ? (
              <DelayedLoading loading delayMs={300} rows={5} />
            ) : view === "calendar" ? (
              <>
                {webhookCount > 0 && (
                  <p className={styles.calendarNote} role="status">
                    {webhookCount === 1
                      ? text("1 webhook task runs when it is called, so it has no time on the calendar.", "1 个 Webhook 任务在被调用时运行，日历上没有它的时间。")
                      : text(`${webhookCount} webhook tasks run when they are called, so they have no time on the calendar.`, `${webhookCount} 个 Webhook 任务在被调用时运行，日历上没有它们的时间。`)}
                  </p>
                )}
                {eventCount > 0 && (
                  <p className={styles.calendarNote} role="status">
                    {eventCount === 1
                      ? text("1 task starts when something happens, so it has no time on the calendar.", "1 个任务由事件触发，日历上没有它的时间。")
                      : text(`${eventCount} tasks start when something happens, so they have no time on the calendar.`, `${eventCount} 个任务由事件触发，日历上没有它们的时间。`)}
                  </p>
                )}
                {pausedCount > 0 && (
                  <p className={styles.calendarNote} role="status">
                    {pausedCount === 1
                      ? text("1 paused task is hidden from the calendar until you resume it.", "1 个已暂停任务暂不显示在日历上，恢复后会重新显示。")
                      : text(`${pausedCount} paused tasks are hidden from the calendar until you resume them.`, `${pausedCount} 个已暂停任务暂不显示在日历上，恢复后会重新显示。`)}
                  </p>
                )}
                {calendarEmptyReason(tasks, visible, search) && (
                  <p className={styles.calendarNote} role="status">
                    {calendarEmptyReason(tasks, visible, search) === "search"
                      ? text("No matching tasks. Try a different search or task type.", "没有匹配的任务。换个关键词或任务类型试试。")
                      : calendarEmptyReason(tasks, visible, search) === "none"
                        ? text("No tasks yet. Click a day, or a time in the week or day view, to add a one-time task.", "还没有任务。点击某一天，或周视图、日视图里的某个时间，新建一个一次性任务。")
                        : text("No tasks of this type. Click a day to add a one-time task.", "没有此类型的任务。点击某一天可以新建一个一次性任务。")}
                  </p>
                )}
                {calendarTruncated && (
                  <p className={styles.calendarNote} role="status">
                    {text(
                      "Some frequent tasks run more often than the calendar can show here; it lists their first runs in this range.",
                      "部分任务运行过于频繁，日历在此范围内只显示它们最先的几次运行。",
                    )}
                  </p>
                )}
                <SchedulerCalendar
                  key={locale}
                  locale={locale}
                  tasks={visible}
                  onOpenTask={openDetail}
                  onCreateAt={(runAt) => begin({ type: "once", runAt })}
                  onTruncatedChange={setCalendarTruncated}
                />
              </>
            ) : visible.length > 0 ? (
              <section aria-label={text("Scheduled tasks", "定时任务")}>
                <div className={shared.sectionHeader}>
                  <span>{filterLabel(filter, text)}</span>
                  <span>{visible.length}</span>
                </div>
                <div className="flex flex-col gap-[2px]">
                  {numberedTasks(visible).map(({ task, number }: { task: Task; number: number }) => (
                    <ManageRow
                      key={task.id}
                      icon={<span className={styles.taskIndex}>{number}</span>}
                      name={task.title}
                      onClick={() => openDetail(task.id)}
                      description={(
                        <span className={`${styles.description} flex items-baseline gap-[8px] min-w-0`}>
                          <code className={styles.schedule}>{formatSchedule(task, text)}</code>
                          {(task.prompt || task.command || task.reminder) && <span>{task.prompt || task.command || task.reminder}</span>}
                        </span>
                      )}
                      meta={(
                        <>
                          <Badge variant="outline">{typeLabel(task.type, text)}</Badge>
                          {task.reminder !== undefined && (
                            <Badge variant="outline">
                              {task.wake ? text("Reminder · wakes agent", "提醒 · 唤醒 Agent") : text("Reminder", "提醒")}
                            </Badge>
                          )}
                          <Badge variant={stateBadgeVariant(taskState(task))} dot>
                            {stateLabel(taskState(task), text)}
                          </Badge>
                          {task.event_state?.error && task.enabled && <Badge variant="destructive" dot>{text("Check failed", "检查失败")}</Badge>}
                          {!!task.event_state?.waiting && task.enabled && <Badge variant="outline">{text(`${task.event_state.waiting} waiting`, `${task.event_state.waiting} 个等待中`)}</Badge>}
                          {!!task.memory_refs?.length && (
                            <span className={styles.memory}><Link2 aria-hidden />{text(`${task.memory_refs.length} memory ${task.memory_refs.length === 1 ? "reference" : "references"}`, `${task.memory_refs.length} 条记忆引用`)}</span>
                          )}
                        </>
                      )}
                      actions={(
                        <>
                          {task.event?.kind !== "chat" && (
                            <ManageIconButton
                              disabled={rowsBusy || starting !== null}
                              onClick={() => void run(task)}
                              label={actionAccessibleName(text("Run now", "立即运行"), task.title)}
                              tooltip={text("Run now", "立即运行")}
                            >
                              <CirclePlay />
                            </ManageIconButton>
                          )}
                          {!task.once_result && (
                            <ManageIconButton
                              disabled={rowsBusy}
                              onClick={() => void toggle(task)}
                              label={actionAccessibleName(task.enabled ? text("Pause", "暂停") : text("Resume", "恢复"), task.title)}
                              tooltip={task.enabled ? text("Pause", "暂停") : text("Resume", "恢复")}
                            >
                              {task.enabled ? <Pause /> : <Play />}
                            </ManageIconButton>
                          )}
                          <ManageIconButton
                            danger
                            disabled={rowsBusy}
                            onClick={() => void askDelete(task)}
                            label={actionAccessibleName(text("Delete", "删除"), task.title)}
                            tooltip={text("Delete", "删除")}
                          >
                            <Trash2 />
                          </ManageIconButton>
                        </>
                      )}
                    />
                  ))}
                </div>
              </section>
            ) : shouldShowSuggestions(tasks, filter, search) ? (
              <Suggestions onChoose={begin} text={text} />
            ) : (
              <ManageEmptyState
                compact
                icon={<CalendarClock />}
                title={search.trim() ? text("No matching tasks", "没有匹配的任务") : text("Nothing here yet", "这里还没有任务")}
                description={search.trim()
                  ? text("Try a different search or task type.", "换个关键词或任务类型试试。")
                  : text("Tasks of this type will appear here.", "此类型的任务会显示在这里。")}
              />
            )}
          </div>
        </main>

      <Dialog open={detailOpen && !!detailTask} onOpenChange={setDetailOpen}>
        <DialogContent className="flex max-h-[86vh] flex-col overflow-y-auto sm:max-w-[480px]">
          {detailTask && (
            <>
              <DialogHeader>
                <DialogTitle>{detailTask.title}</DialogTitle>
                <DialogDescription>
                  {typeLabel(detailTask.type, text)} · {stateLabel(taskState(detailTask), text)}
                </DialogDescription>
              </DialogHeader>
              <dl className={`${styles.detail} grid grid-cols-[max-content_minmax(0,_1fr)] gap-[8px_16px]`}>
                <dt>{detailTask.type === "once" ? text("Runs at", "执行时间") : detailTask.type === "webhook" || detailTask.type === "event" ? text("Runs", "运行") : text("Schedule", "计划")}</dt>
                <dd>{formatSchedule(detailTask, text)}</dd>
                {detailBody(detailTask, text).map(({ label, value, mono }) => (
                  <div key={label} className="contents">
                    <dt>{label}</dt>
                    <dd className={cn(styles.detailBody, mono && "font-mono text-fs-xs")}>{value}</dd>
                  </div>
                ))}
                {!!detailTask.memory_refs?.length && (
                  <>
                    <dt>{text("Memory", "记忆")}</dt>
                    <dd>{text(`${detailTask.memory_refs.length} memory ${detailTask.memory_refs.length === 1 ? "reference" : "references"}`, `${detailTask.memory_refs.length} 条记忆引用`)}</dd>
                  </>
                )}
              </dl>
              {detailTask.type === "event" && (
                <EventTaskActivity key={`${detailTask.id} ${locale}`} taskId={detailTask.id} enabled={detailTask.enabled} checked={detailTask.event?.kind !== "chat"} />
              )}
              {started?.id === detailTask.id && startedNote}
              <DialogFooter className="grid grid-cols-2 gap-2 sm:flex sm:flex-row sm:justify-end">
                <Button
                  variant="destructive"
                  className="sm:mr-auto"
                  disabled={rowsBusy}
                  onClick={() => { const target = detailTask; setDetailOpen(false); void askDelete(target); }}
                >
                  <Trash2 aria-hidden />{text("Delete", "删除")}
                </Button>
                {detailTask.type !== "event" && (
                  <Button variant="elevated" disabled={rowsBusy || starting !== null} onClick={() => void run(detailTask)}>
                    <CirclePlay aria-hidden />{starting === detailTask.id ? text("Starting…", "启动中…") : text("Run now", "立即运行")}
                  </Button>
                )}
                <Button variant="elevated" disabled={rowsBusy} onClick={() => beginEdit(detailTask)}>
                  <Pencil aria-hidden />{text("Edit", "编辑")}
                </Button>
                {!detailTask.once_result && (
                  <Button variant="elevated" disabled={rowsBusy} onClick={() => void toggle(detailTask)}>
                    {detailTask.enabled ? <Pause aria-hidden /> : <Play aria-hidden />}
                    {detailTask.enabled ? text("Pause", "暂停") : text("Resume", "恢复")}
                  </Button>
                )}
                <Button
                  className={detailTask.once_result ? "col-span-2 sm:col-span-1" : undefined}
                  onClick={() => setDetailOpen(false)}
                >
                  {text("Done", "完成")}
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[460px]">
          <DialogHeader>
            <DialogTitle>{editingTask ? text("Edit scheduled task", "编辑定时任务") : text("Create scheduled task", "创建定时任务")}</DialogTitle>
            <DialogDescription>{editingTask
              ? editingTask.once_result
                ? text(
                    `${typeLabel(editingTask.type, text)} task (${stateLabel(taskState(editingTask), text)}). Update the schedule to run it again, or edit its details.`,
                    `${typeLabel(editingTask.type, text)}任务（${stateLabel(taskState(editingTask), text)}）。如需重新运行请调整时间，或更新其内容。`,
                  )
                : text(
                    `${typeLabel(editingTask.type, text)} task. Changes apply from its next run.`,
                    `${typeLabel(editingTask.type, text)}任务。更改从下一次运行起生效。`,
                  )
              : text("The task runs with the current owner's permissions, frozen when it is created.", "任务按创建时冻结的当前所有者权限执行。")}</DialogDescription>
          </DialogHeader>
          <div className={`${styles.form} flex min-h-0 flex-1 flex-col gap-[13px] overflow-y-auto px-0.5 pr-1`}>
            <label>{text("Title", "标题")}<Input value={form.title} placeholder={eventTitle} onChange={(event) => setForm({ ...form, title: event.target.value })} /></label>
            {!editingTask && (
              <label>{text("Type", "类型")}<SimpleSelect label={text("Type", "类型")} className="w-full max-w-none" value={form.type} onValueChange={(value) => setForm({ ...form, type: value, cron: value === "event" ? "" : form.cron || EMPTY_FORM.cron })} options={[
                { value: "once" as TaskType, label: text("One-time", "一次性") },
                { value: "recurring" as TaskType, label: text("Recurring", "周期") },
                { value: "event" as TaskType, label: text("When something happens", "发生事件时") },
                { value: "monitor" as TaskType, label: text("Monitor", "监控") },
              ]} /></label>
            )}
            {form.type === "event" && (
              <EventTaskFields event={form.event} cron={form.cron} sources={sources} failed={sourcesFailed}
                onEvent={(event) => setForm((current) => ({ ...current, event }))} onCron={(cron) => setForm((current) => ({ ...current, cron }))}
                onSourcesChanged={() => setSourcesRead((count) => count + 1)} />
            )}
            {form.type === "event" && !editingTask && (
              <label>{text("Then", "然后")}<SimpleSelect<"prompt" | "reminder"> label={text("Then", "然后")} className="w-full max-w-none" value={form.body} onValueChange={(body) => setForm({ ...form, body })} options={[
                { value: "prompt", label: text("The agent works on it", "由 Agent 处理") },
                { value: "reminder", label: text("Only notify me", "只通知我") },
              ]} /></label>
            )}
            {form.type === "event" && !editingTask && form.body === "reminder" && (
              <label>{text("Notification", "通知内容")}<Textarea className="resize-y" rows={2} value={form.reminder} placeholder={text("What happened is added below it.", "具体事件会附在下方。")} onChange={(event) => setForm({ ...form, reminder: event.target.value })} /></label>
            )}
            {form.type === "webhook" || form.type === "event" ? null : form.type === "once" ? (
              <label>{text("Run at", "执行时间")}<Input type="datetime-local" value={form.runAt} onChange={(event) => setForm({ ...form, runAt: event.target.value })} /></label>
            ) : (
              <label>{text("Cron expression", "Cron 表达式")}<Input value={form.cron} onChange={(event) => setForm({ ...form, cron: event.target.value })} placeholder="0 9 * * 1-5" /></label>
            )}
            {(form.type === "monitor" || Boolean(editingTask?.watch)) && (
              <label>
                {text("Watch command (optional)", "监控命令（可选）")}
                <Input
                  className="font-mono"
                  value={form.watch}
                  onChange={(event) => setForm({ ...form, watch: event.target.value })}
                  placeholder={text("e.g. python -m scripts.docs_site.checklinks", "例如：python -m scripts.docs_site.checklinks")}
                />
              </label>
            )}
            {(editingTask ? typeof editingTask.prompt === "string" : form.type !== "event" || form.body === "prompt") && <>
            <label>{text("Task prompt", "任务提示")}<Textarea className="resize-y" value={form.prompt} placeholder={text("What the agent should do. /research <question> writes a report with sources.", "Agent 要做的事。/research <问题> 会写出带来源的研究报告。")} onChange={(event) => setForm({ ...form, prompt: event.target.value })} rows={4} /></label>
            <label>{text("Memory context (optional)", "记忆上下文（可选）")}<SimpleSelect label={text("Memory context", "记忆上下文")} className="w-full max-w-none" contentClassName="max-w-[min(520px,90vw)]" value={form.memoryId} onValueChange={(value) => setForm({ ...form, memoryId: value })} options={[
              { value: "", label: text("No Memory reference", "不引用记忆") },
              ...(unlistedRef && !memoryRefs.some((ref) => ref.memory_id === unlistedRef)
                ? [{ value: unlistedRef, label: text(`Memory ${unlistedRef}`, `记忆 ${unlistedRef}`) }] : []),
              ...memoryRefs.map((ref) => ({ value: ref.memory_id, label: `${ref.topic_path} · ${ref.content.slice(0, 70)}` })),
            ]} /></label>
            </>}
            {editingTask && typeof editingTask.reminder === "string" && (
              <label>
                {editingTask.wake ? text("Reminder · wakes agent", "提醒 · 唤醒 Agent") : text("Reminder", "提醒")}
                <Textarea
                  className="resize-y"
                  value={form.reminder}
                  onChange={(event) => setForm({ ...form, reminder: event.target.value })}
                  rows={4}
                />
              </label>
            )}
            {editingTask && typeof editingTask.command === "string" && (
              <label>
                {text("Command", "命令")}
                <Textarea
                  className="resize-y font-mono"
                  value={form.command}
                  onChange={(event) => setForm({ ...form, command: event.target.value })}
                  rows={4}
                />
              </label>
            )}
          </div>
          {error && <div className={styles.error} role="alert">{error}</div>}
          {!eventReady && <p className={styles.calendarNote} role="status">{eventMissing(form.event, text) || (form.body === "reminder"
            ? text("Write what the notification says.", "请填写通知内容。") : text("Write what the agent should do.", "请填写 Agent 要做什么。"))}</p>}
          <DialogFooter>
            <Button variant="elevated" onClick={() => setOpen(false)}>{text("Cancel", "取消")}</Button>
            <Button onClick={() => void saveTask()} disabled={saving || !eventReady}>{editingTask
              ? (saving ? text("Saving…", "保存中…") : text("Save", "保存"))
              : (saving ? text("Creating…", "创建中…") : text("Create", "创建"))}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <EventAccountsDialog open={accountsOpen} onOpenChange={setAccountsOpen} sources={sources} onChanged={() => setSourcesRead((count) => count + 1)} />
    </ManagePage>
  );
}

function stateLabel(state: string, text: Text) {
  if (state === "active") return text("Active", "已启用");
  if (state === "failed") return text("Failed", "失败");
  if (state === "missed") return text("Missed", "已错过");
  if (state === "ran") return text("Ran", "已运行");
  return text("Paused", "已暂停");
}

function stateBadgeVariant(state: string): BadgeVariant {
  if (state === "active") return "success";
  if (state === "failed") return "destructive";
  if (state === "missed") return "warning";
  return "muted";
}

function typeLabel(type: TaskType, text: Text) {
  if (type === "once") return text("One-time", "一次性");
  if (type === "monitor") return text("Monitor", "监控");
  if (type === "event") return text("On event", "事件触发");
  if (type === "webhook") return text("Webhook", "Webhook");
  return text("Recurring", "周期");
}

function filterLabel(filter: TaskFilter, text: Text) {
  if (filter === "all") return text("All scheduled tasks", "全部定时任务");
  if (filter === "once") return text("One-time tasks", "一次性任务");
  if (filter === "monitor") return text("Monitors", "监控任务");
  if (filter === "event") return text("Tasks that start on events", "事件触发的任务");
  if (filter === "webhook") return text("Webhook tasks", "Webhook 任务");
  return text("Recurring tasks", "周期任务");
}

// The type badge already names the kind of task; the schedule column only
// carries the time, the cron expression or the event.
function formatSchedule(task: Task, text: Text) {
  if (task.type === "once") return dateText(text, task.run_at, "full") || text("Not scheduled", "未设置时间");
  if (task.type === "webhook") return text("When called", "被调用时");
  if (task.type === "event") return eventWords(task.event, text);
  return task.cron || "";
}

// What the task does when it runs: its watch command, prompt, command or reminder.
function detailBody(task: Task, text: Text): Array<{ label: string; value: string; mono?: boolean }> {
  const rows: Array<{ label: string; value: string; mono?: boolean }> = [];
  if (task.watch) rows.push({ label: text("Watch command", "监控命令"), value: task.watch, mono: true });
  if (task.prompt) rows.push({ label: text("Prompt", "提示"), value: task.prompt });
  if (task.command) rows.push({ label: text("Command", "命令"), value: task.command, mono: true });
  if (task.reminder !== undefined) {
    rows.push({
      label: task.wake ? text("Reminder · wakes agent", "提醒 · 唤醒 Agent") : text("Reminder", "提醒"),
      value: task.reminder,
    });
  }
  return rows;
}

function Suggestions({ onChoose, text }: {
  onChoose: (template?: Partial<typeof EMPTY_FORM>) => void;
  text: Text;
}) {
  const rows = [
    { icon: <Bell />, title: text("Daily brief", "每日简报"), schedule: text("Weekdays at 8:00 AM", "工作日 8:00"), form: { type: "recurring" as TaskType, title: text("Daily brief", "每日简报"), cron: "0 8 * * 1-5", prompt: text("Summarize today's priorities.", "总结今天的优先事项。") } },
    { icon: <Clock3 />, title: text("Weekly review", "每周回顾"), schedule: text("Fridays at 4:00 PM", "周五 16:00"), form: { type: "recurring" as TaskType, title: text("Weekly review", "每周回顾"), cron: "0 16 * * 5", prompt: text("Review this week's work and open decisions.", "回顾本周工作和未决事项。") } },
    { icon: <Eye />, title: text("Follow-up monitor", "跟进监控"), schedule: text("Weekdays at 9:00 AM", "工作日 9:00"), form: { type: "monitor" as TaskType, title: text("Follow-up monitor", "跟进监控"), cron: "0 9 * * 1-5", prompt: text("Check whether the selected follow-up needs attention.", "检查选定的跟进事项是否需要处理。") } },
    { icon: <FolderInput />, title: text("Sort new files", "整理新文件"), schedule: text("When a file appears in a folder", "文件夹中出现新文件时"), form: { type: "event" as TaskType, title: text("Sort new files", "整理新文件"), cron: "", event: { kind: "folder" as const }, prompt: text("Read the new file, give it a clear name, and tell me in two sentences what it is.", "阅读新文件，为它取一个清晰的名称，并用两句话告诉我内容。") } },
  ];
  return (
    <section className="w-full max-w-[960px] m-[0_auto] p-[0_0_24px]">
      <ManageEmptyState
        compact
        icon={<CalendarClock />}
        title={text("No scheduled tasks", "还没有定时任务")}
        description={text("Run a prompt once, on a schedule, or when something happens: new mail, a new file, a changed page. Create a task or start from a suggestion.", "让提示词单次、周期运行，或在发生事件时运行：新邮件、新文件、网页变化。创建任务，或从建议开始。")}
        action={<Button onClick={() => onChoose()}><PlusIcon size={16} aria-hidden />{text("New task", "新建任务")}</Button>}
      />
      <div className={shared.sectionHeader}>
        <span>{text("Start from a suggestion", "从建议开始")}</span>
      </div>
      <div className={`${styles.suggestionList} grid grid-cols-[repeat(auto-fit,_minmax(200px,_1fr))] gap-[12px]`}>
        {rows.map((row) => (
          <article key={row.title} className={styles.suggestionRow}>
            <span className={styles.suggestionIcon} aria-hidden="true">{row.icon}</span>
            <h3>{row.title}</h3>
            <p className={styles.suggestionSchedule}>{row.schedule}</p>
            <p className={styles.suggestionPrompt}>{row.form.prompt}</p>
            <Button variant="elevated" aria-label={actionAccessibleName(text("Use", "使用"), row.title)} onClick={() => onChoose(row.form)}>{text("Use", "使用")}</Button>
          </article>
        ))}
      </div>
    </section>
  );
}
