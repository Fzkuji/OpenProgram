/** The commands one repeats in a project, and the one that prepares a new
 *  worktree of it (openprogram/host/project_commands.py, `/api/project-commands`). */
import { HttpError, jsonFetch } from "../net/fetch-client";

/** What a request is about: the conversation's folder, or the project's while the chat was not sent yet. */
export type FolderTarget = { session_id?: string; project_id?: string };

export type CommandRun = {
  /** The managed process. */
  id: string;
  session_id: string;
  name: string;
  /** `unknown`: the process that watched it ended first. */
  status: "running" | "passed" | "failed" | "stopped" | "unknown";
  command: string;
  exit_code: number | null;
  started_at: number;
  ended_at: number | null;
  last_line: string;
  /** The web page it serves, or "". */
  page: string;
};

export type ProjectCommand = {
  name: string;
  kind: "start" | "test" | "build" | "check" | "other";
  command: string;
  folder: string;
  /** That folder below the project's; "" for the project's own. */
  below?: string;
  /** The file that offers it; "" for one the person added. */
  source: string;
  own: boolean;
  /** Its last run in this folder; null when there is none, or it ended more than a day ago. */
  run: CommandRun | null;
};

export type Preparation = {
  /** What runs; "" when the person said that this project needs nothing. */
  command: string;
  /** Set by the person rather than offered. */
  own: boolean;
  /** It runs by itself in every new worktree. */
  for_new: boolean;
  offer: string;
  source: string;
  /** This folder has not been prepared. */
  due: boolean;
  run: CommandRun | null;
};

export type ProjectCommands = {
  /** "" when the project is on another machine. */
  folder: string;
  worktree: boolean;
  commands: ProjectCommand[];
  prepare: Preparation | null;
  hidden: string[];
};

/** The name of the preparation among the runs of a folder. */
export const PREPARE = "@prepare";
export const COMMANDS_TOPIC = "project_commands";

type Text = (en: string, zh: string) => string;

const query = (target: FolderTarget) =>
  new URLSearchParams(Object.entries(target).filter((entry): entry is [string, string] => Boolean(entry[1]))).toString();

export const readProjectCommands = (target: FolderTarget) =>
  jsonFetch<ProjectCommands>(`/api/project-commands?${query(target)}`, { cache: "no-store" });

const change = <T = ProjectCommands>(target: FolderTarget, body: Record<string, unknown>) =>
  jsonFetch<T>("/api/project-commands", { method: "POST", body: JSON.stringify({ ...target, ...body }) });

export const runCommand = (target: FolderTarget, name: string, install = false) =>
  change<ProjectCommands & { run: CommandRun }>(target, { action: "run", name, install });
export const stopCommand = (target: FolderTarget, name: string) => change(target, { action: "stop", name });
export const saveCommand = (target: FolderTarget, command: { name: string; command: string; folder?: string; replaces?: string }) =>
  change(target, { action: "save", ...command });
export const removeCommand = (target: FolderTarget, name: string) => change(target, { action: "remove", name });
/** `prepare: null` goes back to what the project's files offer, "" says that nothing is needed. */
export const setCommands = (target: FolderTarget, settings: { prepare?: string | null; prepare_new?: boolean; hidden?: string[] }) =>
  change(target, { action: "settings", ...settings });

/** The text that asks the agent about the last run of a command, with the end of its output. */
export const askAbout = async (target: FolderTarget, name: string, chinese: boolean) =>
  (await change<{ question: string }>(target, { action: "question", name, language: chinese ? "zh" : "en" })).question;

export const nameOf = (name: string, text: Text) => (name === PREPARE ? text("Prepare", "准备") : name);

/** How a run stands, in a few words. */
export function runWords(run: CommandRun, text: Text): string {
  switch (run.status) {
    case "running": return text("Running", "运行中");
    case "passed": return text("Passed", "已通过");
    case "failed": return run.exit_code == null ? text("Failed", "失败") : text(`Failed (exit code ${run.exit_code})`, `失败（退出码 ${run.exit_code}）`);
    case "stopped": return text("Stopped", "已停止");
    default: return text("Its end was not seen", "未能得知其结束状态");
  }
}

/** Why a request was refused, in the language of the interface. */
export function commandErrorText(failure: unknown, text: Text): string {
  const message = failure instanceof Error ? failure.message : String(failure);
  if (!(failure instanceof HttpError)) return message;
  let detail = "";
  try { detail = String((JSON.parse(failure.body ?? "") as { detail?: unknown }).detail ?? ""); } catch { /* no reason came with it */ }
  switch (failure.code) {
    case "other_machine": return text(message, "项目的命令在这台电脑上运行，而这个项目在另一台机器上。");
    case "folder_missing": return text(message, `文件夹 ${detail} 不存在。`);
    case "command_failed": return text(message, `命令无法启动：${detail}`);
    case "port_taken": return text(message, `端口 ${detail} 已被其他程序占用，而这个配置不允许使用其他端口。`);
    case "not_found": return text(message, detail ? `项目中没有名为 ${nameOf(detail, text)} 的命令。` : "这次运行的输出已不再保留，请重新运行命令。");
    default: return failure.status === 403
      ? text("Only the owner of this computer can use the project's commands.", "只有这台电脑的所有者可以使用项目的命令。") : message;
  }
}
