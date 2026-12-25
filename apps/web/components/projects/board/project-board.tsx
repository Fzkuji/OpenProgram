"use client";

/**
 * The Board tab of a project: its tasks in four columns, the work on them and
 * its results. Every window of the project reads the board again when the
 * Worker says it changed (`project_board`, lib/query-client.ts).
 */
import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ListChecks, MoreHorizontal, Plus, Sparkles } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { pushPath } from "@/lib/nav/shallow-nav";
import { HttpError } from "@/lib/net/fetch-client";
import {
  BOARD_COLUMNS, boardAction, columnTitle, matchesBoardSearch, moneyText, moveTarget, projectBoardKey, readBoard, refusalText,
  type Board, type BoardTask, type TaskAction,
} from "@/lib/projects/project-board";
import { resultsText } from "@/lib/worktrees/worktree-model";
import { BoardCard } from "./board-card";
import { LimitsDialog, PlanDialog, TaskDialog, TextDialog } from "./board-dialogs";
import { TaskDetails } from "./task-details";

const ITEM = `${itemCls(false)} ${MENU_ITEM_STATES}`;
const DONE_SHOWN = 10;

type Asked =
  | { kind: "add" } | { kind: "plan" } | { kind: "limits" } | { kind: "stop_all" }
  | { kind: "edit" | "send_back" | "split" | "delete" | "details"; task: string }
  | { kind: "conflict"; task: string; message: string };

export function ProjectBoard({ projectId, query = "" }: { projectId: string; query?: string }) {
  const { text } = useTranslation();
  const client = useQueryClient();
  const { data: board, error, refetch, isFetching } = useQuery({ queryKey: projectBoardKey(projectId), queryFn: () => readBoard(projectId) });
  const [asked, setAsked] = useState<Asked | null>(null);
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const [allDone, setAllDone] = useState(false);
  const [removedOpen, setRemovedOpen] = useState(false);
  const titles = useMemo(() => new Map((board?.items ?? []).map((task) => [task.id, task.title])), [board]);

  if (!board) {
    return error ? (
      <ManageEmptyState
        icon={<ListChecks size={24} aria-hidden="true" />}
        title={text("The board could not be read", "没能读取看板")}
        description={refusalText(error, text)}
        action={<Button type="button" variant="elevated" size="sm" disabled={isFetching} onClick={() => void refetch()}>{text("Retry", "重试")}</Button>}
      />
    ) : <DelayedLoading loading rows={4} className="max-w-2xl px-6 py-4" />;
  }

  const openConversation = (sessionId: string | null | undefined) => { if (sessionId) pushPath(`/s/${encodeURIComponent(sessionId)}`); };
  /** One change; the board is read again whatever came of it. */
  const act = async (action: string, body: object = {}) => {
    try {
      return await boardAction(projectId, action, body);
    } finally {
      await client.invalidateQueries({ queryKey: projectBoardKey(projectId) });
    }
  };
  /** A change from a button: its card is busy meanwhile, and a refusal is said in a toast. */
  const change = async (task: BoardTask | null, action: string, body: object = {}) => {
    const key = task?.id ?? "";
    setBusy((now) => new Set(now).add(key));
    try {
      return await act(action, task ? { item_id: task.id, ...body } : body);
    } catch (failure) {
      const message = refusalText(failure, text);
      if (task && failure instanceof HttpError && failure.code === "merge_conflict") setAsked({ kind: "conflict", task: task.id, message });
      else showToast(message, { tone: "error", duration: 8000 });
      return null;
    } finally {
      setBusy((now) => { const left = new Set(now); left.delete(key); return left; });
    }
  };
  const onAction = async (task: BoardTask, action: TaskAction) => {
    switch (action) {
      case "open": openConversation(task.session_id); return;
      case "edit": case "send_back": case "split": case "delete": setAsked({ kind: action, task: task.id }); return;
      case "accept_unmerged": await change(task, "accept", { merge: false }); return;
      case "move_up": case "move_down": {
        const before = moveTarget(board.items, task.id, action === "move_up" ? -1 : 1);
        if (before !== undefined) await change(task, "move", { before_id: before });
        return;
      }
      case "remove":
        if (asked?.kind === "details") setAsked(null);
        if (await change(task, "remove")) {
          showToast(text(`Removed “${task.title}”`, `已移除“${task.title}”`), {
            duration: 8000, action: { label: text("Undo", "撤销"), run: () => { void change(task, "restore"); } },
          });
        }
        return;
      case "accept": {
        if (!await change(task, action)) return;
        // Read again by now, with what of the worktree is not in the project.
        const accepted = client.getQueryData<Board>(projectBoardKey(projectId))?.items.find((one) => one.id === task.id);
        const results = resultsText(accepted?.changes ?? {}, text);
        if (results) showToast(results, { tone: "warn", duration: 12000 });
        return;
      }
      default: await change(task, action);
    }
  };

  const shown = board.items.filter((task) => matchesBoardSearch(task, query));
  const removed = shown.filter((task) => task.group === "removed");
  const live = board.items.filter((task) => task.group !== "removed");
  const canStart = live.some((task) => task.state === "ready");
  const runs = board.running > 0 || live.some((task) => task.state === "queued") || Boolean(board.coordinator?.working);
  const { limits } = board;
  const about = asked && "task" in asked ? board.items.find((task) => task.id === asked.task) : undefined;
  const close = () => setAsked(null);
  const buttons = (prominent: boolean) => (
    <>
      <Button type="button" size="sm" variant={prominent ? "default" : "elevated"} onClick={() => setAsked({ kind: "add" })}>
        <Plus aria-hidden="true" />{text("Add task", "添加任务")}
      </Button>
      <Button type="button" size="sm" variant="elevated" onClick={() => setAsked({ kind: "plan" })}>
        <Sparkles aria-hidden="true" />{text("Plan with an agent", "让 Agent 规划")}
      </Button>
    </>
  );
  const menu = (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button type="button" size="icon-sm" variant="ghost" data-tip={text("Board options", "看板选项")} aria-label={text("Board options", "看板选项")}>
          <MoreHorizontal aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className={`${MENU_PANEL} min-w-[200px]`}>
        <DropdownMenuItem className={ITEM} disabled={!canStart} onSelect={() => void change(null, "start_ready")}>
          <MenuRow label={text("Start every ready task", "启动全部可以开始的任务")} />
        </DropdownMenuItem>
        <DropdownMenuItem className={ITEM} disabled={!runs} onSelect={() => setAsked({ kind: "stop_all" })}>
          <MenuRow label={text("Stop everything", "全部停止")} />
        </DropdownMenuItem>
        <DropdownMenuItem className={ITEM} onSelect={() => setAsked({ kind: "limits" })}><MenuRow label={text("Limits…", "限制…")} /></DropdownMenuItem>
        {board.coordinator && (
          <DropdownMenuItem className={ITEM} onSelect={() => void change(null, "unfollow")}>
            <MenuRow label={text("End the coordination", "结束协调")} />
          </DropdownMenuItem>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-6 pt-5 pb-8 max-[760px]:px-4">
      {(live.length > 0 || board.coordinator) && (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-fs-sm text-text-secondary" aria-live="polite">
            {[
              text(`${board.running} of ${limits.max_parallel} running`, `运行中 ${board.running}/${limits.max_parallel}`),
              (board.spent_usd > 0 || limits.budget_usd) && (limits.budget_usd
                ? text(`${moneyText(board.spent_usd)} of ${moneyText(limits.budget_usd)} spent`, `已花费 ${moneyText(board.spent_usd)}，上限 ${moneyText(limits.budget_usd)}`)
                : text(`${moneyText(board.spent_usd)} spent`, `已花费 ${moneyText(board.spent_usd)}`)),
              limits.auto_start && text("ready tasks start by themselves", "自动启动可以开始的任务"),
            ].filter(Boolean).join(" · ")}
          </p>
          <div className="flex flex-wrap items-center gap-2">
            {board.coordinator && (
              <Button type="button" size="sm" variant="ghost" onClick={() => openConversation(board.coordinator?.session_id)}>
                {board.coordinator.working ? text("Coordinator is working", "协调 Agent 工作中") : text("Open the coordinator", "打开协调会话")}
              </Button>
            )}
            {buttons(false)}
            {menu}
          </div>
        </div>
      )}
      {board.held === "budget" && live.length > 0 && (
        <div role="status" className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-muted p-3 text-fs-base">
          <span>{text("The cost limit is reached. Nothing more starts.", "已达到费用上限，不再启动任务。")}</span>
          <Button type="button" size="sm" variant="elevated" onClick={() => setAsked({ kind: "limits" })}>{text("Change the limit", "修改上限")}</Button>
        </div>
      )}
      {live.length === 0 && (
        <ManageEmptyState
          icon={<ListChecks size={24} aria-hidden="true" />}
          title={board.coordinator ? text("The agent is planning", "Agent 正在规划") : text("No tasks on this board yet", "看板上还没有任务")}
          description={board.coordinator
            ? text("Its tasks appear here as it adds them.", "它添加的任务会出现在这里。")
            : text("A board holds the tasks of a larger piece of work. Each one runs in a conversation of its own, several at a time, and waits for you to accept its result.",
              "看板用来安排一项较大的工作。每个任务在自己的会话中运行，可以同时进行多个，结果由你验收。")}
          action={<div className="flex flex-wrap items-center justify-center gap-2">{buttons(true)}</div>}
        />
      )}
      {live.length > 0 && shown.length === 0 && (
        <ManageEmptyState compact dense title={text("No task matches the search.", "没有匹配的任务。")} description={text("Try another word.", "换一个词试试。")} />
      )}
      {live.length > 0 && shown.length > 0 && (
        <div className="grid grid-cols-1 items-start gap-4 min-[761px]:grid-cols-2 min-[1200px]:grid-cols-4">
          {BOARD_COLUMNS.map((group) => {
            const tasks = shown.filter((task) => task.group === group);
            const last = group === "done" && !allDone && tasks.length > DONE_SHOWN ? tasks.slice(-DONE_SHOWN) : tasks;
            return (
              <section key={group} aria-label={columnTitle(group, text)}
                className={tasks.length ? "flex min-w-0 flex-col gap-2" : "flex min-w-0 flex-col gap-2 max-[760px]:hidden"}>
                <h3 className="flex items-center gap-2 px-1 text-fs-sm font-medium">
                  {columnTitle(group, text)}<span className="font-normal text-text-secondary">{tasks.length}</span>
                </h3>
                <ul className="flex flex-col gap-2">
                  {last.map((task) => (
                    <BoardCard
                      key={task.id}
                      task={task}
                      titles={titles}
                      busy={busy.has(task.id)}
                      onOpen={() => setAsked({ kind: "details", task: task.id })}
                      onAction={(action) => void onAction(task, action)}
                      onDropBefore={group === "todo" ? (dropped) => {
                        const moved = board.items.find((one) => one.id === dropped && one.group === "todo");
                        if (moved) void change(moved, "move", { before_id: task.id });
                      } : undefined}
                    />
                  ))}
                </ul>
                {last.length < tasks.length && (
                  <Button type="button" variant="ghost" size="sm" onClick={() => setAllDone(true)}>
                    {text(`Show ${tasks.length - last.length} earlier`, `显示更早的 ${tasks.length - last.length} 个`)}
                  </Button>
                )}
              </section>
            );
          })}
        </div>
      )}
      {removed.length > 0 && (
        <section className="flex flex-col gap-2">
          <Button type="button" variant="ghost" size="sm" className="self-start" aria-expanded={removedOpen} onClick={() => setRemovedOpen((open) => !open)}>
            {text(`Removed (${removed.length})`, `已移除（${removed.length}）`)}
          </Button>
          <MotionDrawer open={removedOpen}>
            <ul className="grid grid-cols-1 gap-2 min-[761px]:grid-cols-2 min-[1200px]:grid-cols-4">
              {removed.map((task) => (
                <BoardCard key={task.id} task={task} titles={titles} busy={busy.has(task.id)}
                  onOpen={() => setAsked({ kind: "details", task: task.id })} onAction={(action) => void onAction(task, action)} />
              ))}
            </ul>
          </MotionDrawer>
        </section>
      )}
      <BoardDialogs board={board} asked={asked} about={about} busy={busy} titles={titles} close={close} ask={setAsked} act={act}
        change={change} onAction={onAction} openConversation={openConversation} />
    </div>
  );
}

function BoardDialogs({ board, asked, about, busy, titles, close, ask, act, change, onAction, openConversation }: {
  board: Board;
  asked: Asked | null;
  about: BoardTask | undefined;
  busy: ReadonlySet<string>;
  titles: ReadonlyMap<string, string>;
  close: () => void;
  ask: (asked: Asked) => void;
  act: (action: string, body?: object) => Promise<{ item_id: string | null; session_id: string | null }>;
  change: (task: BoardTask | null, action: string, body?: object) => Promise<unknown>;
  onAction: (task: BoardTask, action: TaskAction) => Promise<void>;
  openConversation: (sessionId: string | null | undefined) => void;
}) {
  const { text } = useTranslation();
  if (!asked) return null;
  if (asked.kind === "add") {
    return (
      <TaskDialog board={board} task={null} onClose={close} onSave={async (fields, start) => {
        const added = await act("add", fields);
        if (start) await change(board.items.find((task) => task.id === added.item_id) ?? ({ id: added.item_id } as BoardTask), "start");
      }} />
    );
  }
  if (asked.kind === "plan") {
    return (
      <PlanDialog board={board} onClose={close} onPlan={async (goal, agent) => {
        const { session_id } = await act("plan", { goal, agent });
        showToast(text("An agent is planning the work", "Agent 正在规划工作"), {
          duration: 8000, action: { label: text("Open", "打开"), run: () => openConversation(session_id) },
        });
      }} />
    );
  }
  if (asked.kind === "limits") return <LimitsDialog limits={board.limits} onClose={close} onSave={(limits) => act("settings", limits)} />;
  if (asked.kind === "stop_all") {
    return (
      <ConfirmDialog
        title={text("Stop everything on the board?", "停止看板上的全部工作？")}
        description={text("Running and queued tasks and the coordinating agent stop, and ready tasks no longer start by themselves. What has been done stays, and each task can go on later.",
          "运行中和排队的任务以及协调 Agent 都会停止，也不再自动启动任务。已完成的内容保留，每个任务之后都可以继续。")}
        confirmLabel={text("Stop everything", "全部停止")}
        onCancel={close}
        onConfirm={() => { close(); void change(null, "stop_all"); }}
      />
    );
  }
  // The task may have been deleted in another window meanwhile.
  if (!about) return null;
  if (asked.kind === "details") {
    return (
      <TaskDetails projectId={board.project.id} task={about} titles={titles} busy={busy.has(about.id)} onClose={close}
        onAction={(action) => {
          if (action === "open") close();
          void onAction(about, action);
        }} />
    );
  }
  if (asked.kind === "edit") return <TaskDialog board={board} task={about} onClose={close} onSave={(fields) => act("edit", { item_id: about.id, ...fields })} />;
  if (asked.kind === "send_back") {
    return (
      <TextDialog title={text("Send back", "退回")} description={about.title} label={text("What is missing", "还缺什么")}
        placeholder={text("Its agent goes on with this in the same conversation.", "Agent 会在同一会话中按此继续。")}
        submitLabel={text("Send back", "退回")} onClose={close} onSubmit={(note) => act("send_back", { item_id: about.id, note })} />
    );
  }
  if (asked.kind === "split") {
    return (
      <TextDialog title={text("Split into parts", "拆分任务")} description={about.title} label={text("Parts, one per line", "每行一个部分")}
        submitLabel={text("Split", "拆分")} onClose={close} onSubmit={(parts) => act("split", { item_id: about.id, parts: parts.split("\n") })} />
    );
  }
  if (asked.kind === "delete") {
    return (
      <ConfirmDialog destructive title={text(`Delete “${about.title}” for good?`, `永久删除“${about.title}”？`)}
        description={text("The task, its result and its history are deleted. Its conversation stays. This cannot be undone.", "任务、结果和历史会被删除，会话保留。此操作无法撤销。")}
        confirmLabel={text("Delete", "删除")} onCancel={close} onConfirm={() => { close(); void change(about, "delete"); }} />
    );
  }
  const resolve = text("The project has changed since you started. Merge its current branch into your branch, resolve the conflicts and check the result.",
    "你开始后项目已有新的改动。请把项目当前分支合并到你的分支，解决冲突并检查结果。");
  return (
    <ConfirmDialog
      title={text("The changes conflict with the project", "改动与项目冲突")}
      description={<span className="break-words whitespace-pre-wrap">{text("Nothing was merged. ", "没有合并任何内容。")}{asked.kind === "conflict" ? asked.message : ""}</span>}
      confirmLabel={text("Let its agent resolve it", "让它的 Agent 解决")}
      alternateLabel={text("Accept without merging", "验收但不合并")}
      onAlternate={() => { close(); void change(about, "accept", { merge: false }); }}
      onCancel={close}
      onConfirm={() => { close(); ask({ kind: "details", task: about.id }); void change(about, "send_back", { note: resolve }); }}
    />
  );
}
