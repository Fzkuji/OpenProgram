/**
 * The board of a project (openprogram/interfaces/server/routes/project_board.py):
 * its tasks, their states in words, what can be done in each, and the requests.
 */
import { HttpError, jsonFetch } from "../net/fetch-client.ts";

export type BoardGroup = "todo" | "working" | "attention" | "done" | "removed";
export type BoardState =
  | "ready" | "waiting" | "queued" | "split" | "sent_back" | "starting" | "working" | "claimed" | "needs_input" | "review"
  | "failed" | "stopped" | "interrupted" | "budget" | "not_started" | "conversation_deleted" | "blocked" | "done" | "removed";

export interface BoardChanges {
  files?: number;
  names?: string[];
  commits?: number;
  branch?: string;
  worktree_status?: string;
  /** What Git ignores that was in the worktree when it was removed, and where it is now (`resultsText`). */
  results?: string[];
  results_at?: string | null;
  results_in_trash?: string[];
}
export interface BoardTask {
  id: string;
  title: string;
  description: string;
  state: BoardState;
  group: BoardGroup;
  agent: string;
  worktree: boolean;
  depends_on: string[];
  waiting_for: string[];
  parent_id: string | null;
  parts: { done: number; total: number } | null;
  session_id: string | null;
  agent_name: string | null;
  owner: string | null;
  started_at: number | null;
  ended_at: number | null;
  problem_text: string;
  problem_text_zh?: string;
  changes: BoardChanges | null;
  result: string;
  cost_usd: number;
  from_agent: boolean;
}
export interface BoardLimits { max_parallel: number; budget_usd: number | null; auto_start: boolean; agent_accepts: boolean }
export interface Board {
  project: { id: string; name: string; path: string; worktrees: boolean };
  items: BoardTask[];
  limits: BoardLimits;
  spent_usd: number;
  running: number;
  held: "budget" | "parallel" | null;
  coordinator: { session_id: string; working: boolean } | null;
}
export interface BoardAgent { id: string; name: string; kind: "agent" | "outside" }
export interface BoardEvent { kind: string; note: string; at: number }
export type BoardAnswer = { item_id: string | null; session_id: string | null };
type Text = (en: string, zh: string) => string;

/** What a refusal says, in the language of the page when the board says it in both. */
export function refusalText(failure: unknown, text: Text): string {
  const said = failure instanceof Error ? failure.message : String(failure);
  if (!(failure instanceof HttpError) || !failure.body) return said;
  try {
    const chinese = (JSON.parse(failure.body) as { message_zh?: unknown }).message_zh;
    return typeof chinese === "string" && chinese ? text(said, chinese) : said;
  } catch {
    return said; // a proxy's page, not the board's answer
  }
}

/** Why a task did not go on, in the language of the page. */
export const problemText = (task: BoardTask, text: Text): string => task.problem_text && text(task.problem_text, task.problem_text_zh || task.problem_text);

export const BOARD_COLUMNS: readonly BoardGroup[] = ["todo", "working", "attention", "done"];

export const projectBoardKey = (projectId: string) => ["project-board", projectId] as const;
const path = (projectId: string, rest = "") => `/api/projects/${encodeURIComponent(projectId)}/board${rest}`;
export const readBoard = (projectId: string) => jsonFetch<Board>(path(projectId), { cache: "no-store" });
export const readBoardAgents = async (projectId: string) =>
  (await jsonFetch<{ agents: BoardAgent[] }>(path(projectId, "/agents"), { cache: "no-store" })).agents;
export const readBoardHistory = async (projectId: string, taskId: string) =>
  (await jsonFetch<{ events: BoardEvent[] }>(path(projectId, `/tasks/${encodeURIComponent(taskId)}/history`), { cache: "no-store" })).events;
export const boardAction = (projectId: string, action: string, body: object = {}) =>
  jsonFetch<BoardAnswer>(path(projectId, `/${action}`), { method: "POST", body: JSON.stringify(body) });

export function columnTitle(group: BoardGroup, text: Text): string {
  switch (group) {
    case "todo": return text("To do", "待办");
    case "working": return text("Working", "进行中");
    case "attention": return text("Needs you", "需要你处理");
    case "done": return text("Done", "已完成");
    case "removed": return text("Removed", "已移除");
  }
}

export function stateLabel(state: BoardState, text: Text): string {
  switch (state) {
    case "ready": return text("Ready", "可以开始");
    case "waiting": return text("Waits for other tasks", "等待其他任务");
    case "queued": return text("Queued", "排队中");
    case "split": return text("In parts", "已拆分");
    case "sent_back": return text("Sent back", "已退回");
    case "starting": return text("Starting", "正在启动");
    case "working": return text("Working", "进行中");
    case "claimed": return text("Claimed by a worker", "已被执行者领取");
    case "needs_input": return text("Waits for your answer", "等待你的回答");
    case "review": return text("To review", "待验收");
    case "failed": return text("Failed", "失败");
    case "stopped": return text("Stopped", "已停止");
    case "interrupted": return text("Interrupted", "已中断");
    case "budget": return text("Cost limit reached", "已达费用上限");
    case "not_started": return text("Could not start", "未能启动");
    case "conversation_deleted": return text("Conversation deleted", "会话已删除");
    case "blocked": return text("Blocked", "受阻");
    case "done": return text("Done", "已完成");
    case "removed": return text("Removed", "已移除");
  }
}

/** The tone of a state's badge; none for a state its column already says. */
export function stateTone(state: BoardState): "muted" | "accent" | "warning" | "destructive" | "success" | null {
  switch (state) {
    case "ready": case "working": case "done": case "removed": return null;
    case "review": return "accent";
    case "needs_input": case "stopped": case "interrupted": case "budget": case "blocked": return "warning";
    case "failed": case "not_started": case "conversation_deleted": return "destructive";
    default: return "muted";
  }
}

export type TaskAction =
  | "accept" | "accept_unmerged" | "send_back" | "continue" | "start" | "stop" | "open" | "edit" | "split" | "complete" | "reopen"
  | "remove" | "restore" | "delete" | "move_up" | "move_down";

const CAN_START: ReadonlySet<BoardState> = new Set([
  "ready", "sent_back", "stopped", "interrupted", "failed", "budget", "not_started", "conversation_deleted", "blocked"]);
const CAN_CONTINUE: ReadonlySet<BoardState> = new Set(["stopped", "interrupted", "failed", "budget", "blocked"]);
const AT_WORK: ReadonlySet<BoardState> = new Set(["starting", "working", "needs_input", "claimed"]);

/** Whether accepting merges something into the project. */
export const mergesOnAccept = (task: BoardTask): boolean =>
  task.changes?.worktree_status === "active" && Boolean(task.changes.files || task.changes.commits);

/** What a person can do with a task: the buttons of its card, and the rest for its menu. */
export function taskActions(task: BoardTask): { shown: TaskAction[]; more: TaskAction[] } {
  const { state } = task;
  if (state === "removed") return { shown: ["restore"], more: ["delete"] };
  const shown: TaskAction[] = [];
  const more: TaskAction[] = [];
  if (state === "review") {
    shown.push("accept", "send_back");
    if (mergesOnAccept(task)) more.push("accept_unmerged");
  } else if (AT_WORK.has(state) || state === "queued") shown.push("stop");
  else if (CAN_CONTINUE.has(state) && task.session_id) { shown.push("continue"); more.push("start"); }
  else if (CAN_START.has(state)) shown.push("start");
  if (task.session_id) (state === "needs_input" ? shown : more).push("open");
  if (!AT_WORK.has(state) && state !== "done") more.push("edit");
  if (task.group === "todo") more.push("move_up", "move_down");
  if (["ready", "waiting", "queued", "split", "blocked"].includes(state)) more.push("split");
  if (CAN_START.has(state)) more.push("complete");
  if (state === "done" && !task.parts) more.push("reopen");
  if (!AT_WORK.has(state)) more.push("remove");
  return { shown, more };
}

export function actionLabel(action: TaskAction, task: BoardTask, text: Text): string {
  switch (action) {
    case "accept": return mergesOnAccept(task) ? text("Accept and merge", "验收并合并") : text("Accept", "验收");
    case "accept_unmerged": return text("Accept without merging", "验收但不合并");
    case "send_back": return text("Send back", "退回");
    case "continue": return text("Go on", "继续");
    case "start": return task.state === "ready" || task.state === "sent_back" ? text("Start", "开始") : text("Start again", "重新开始");
    case "stop": return task.state === "queued" ? text("Take out of the queue", "移出队列") : text("Stop", "停止");
    case "open": return text("Open conversation", "打开会话");
    case "edit": return text("Edit", "编辑");
    case "split": return text("Split into parts", "拆分");
    case "complete": return text("Mark as done", "标记为已完成");
    case "reopen": return text("Reopen", "重新打开");
    case "remove": return text("Remove", "移除");
    case "restore": return text("Restore", "恢复");
    case "delete": return text("Delete for good", "永久删除");
    case "move_up": return text("Move up", "上移");
    case "move_down": return text("Move down", "下移");
  }
}

/** The task it is put before when it moves one place within its column, or null for the end;
 *  undefined when there is no place in that direction. */
export function moveTarget(items: readonly BoardTask[], taskId: string, direction: -1 | 1): string | null | undefined {
  const column = items.filter((task) => task.group === "todo");
  const at = column.findIndex((task) => task.id === taskId);
  if (at < 0 || !column[at + direction]) return undefined;
  if (direction < 0) return column[at - 1]!.id;
  return column[at + 2]?.id ?? null;
}

/** The tasks a task may wait for: not itself, a part of it, or one that already waits for it. A split
 *  task waits for its parts, so a part cannot wait for its whole, nor for what waits for that. */
export function possibleDependencies(items: readonly BoardTask[], task: BoardTask | null): BoardTask[] {
  const blocked = new Set<string>();
  if (task) {
    blocked.add(task.id);
    for (let grew = true; grew;) {
      grew = false;
      const wholes = new Set(items.filter((one) => one.parent_id && blocked.has(one.id)).map((one) => one.parent_id));
      for (const other of items) {
        if (!blocked.has(other.id) && (other.parent_id === task.id || wholes.has(other.id) || other.depends_on.some((id) => blocked.has(id)))) {
          blocked.add(other.id);
          grew = true;
        }
      }
    }
  }
  return items.filter((other) => !blocked.has(other.id) && other.state !== "removed" && (other.state !== "done" || task?.depends_on.includes(other.id)));
}

export const matchesBoardSearch = (task: BoardTask, query: string): boolean => {
  const term = query.trim().toLowerCase();
  return !term || `${task.title}\n${task.description}\n${task.agent_name ?? task.agent}\n${task.id}`.toLowerCase().includes(term);
};

export const moneyText = (amount: number): string => `$${amount.toFixed(2)}`;
