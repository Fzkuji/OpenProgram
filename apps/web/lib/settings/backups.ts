/** What /api/backups answers, what the page says of a backup being made or ended, and
 *  waiting for the restore that a restarted Worker carries out. */
import { isDesktopOwnerAuth } from "@/lib/net/auth/owner-auth-bootstrap";
import { recoverOwnerAuth } from "@/lib/net/auth/owner-auth-recovery";
import { BACKUPS_URL } from "./settings-urls";

export interface Backup {
  name: string;
  size: number;
  /** Unix seconds. */
  created_at: number;
  kind: "manual" | "auto" | "with-keys" | "pre-restore" | "uploaded";
}

export interface RestoreResult {
  id: string;
  archive?: string;
  ok: boolean;
  /** "interrupted" when the Worker ended during it. */
  code?: string;
  error?: string;
  /** The archive of the state before the restore. */
  safety?: string;
  /** After a failure: everything is as it was. */
  previous_state?: boolean;
  /** Unix seconds. */
  finished_at?: number;
}

/** The backup being made now. `phase` and its bytes are known once its process answers. */
export interface RunningBackup {
  kind: Backup["kind"];
  /** Unix seconds. */
  started_at: number;
  phase?: "writing" | "checking";
  done?: number;
  total?: number;
}

/** How the last backup ended that was made here or by schedule. */
export interface LastBackup {
  kind: Backup["kind"];
  started_at: number;
  /** null when OpenProgram stopped in the middle. */
  finished_at: number | null;
  ok: boolean;
  name?: string;
  size?: number;
  code?: string;
  error?: string;
}

export interface BackupsReply {
  backups: Backup[];
  directory: string;
  /** Why the backups folder cannot be read. */
  folder_error?: string | null;
  running?: RunningBackup | null;
  last_backup?: LastBackup | null;
  automatic: "off" | "daily" | "weekly";
  automatic_kept: number;
  pending_restore: string | null;
  last_restore: RestoreResult | null;
}

export const backupDownloadUrl = (name: string) => `${BACKUPS_URL}/${encodeURIComponent(name)}/download`;

type Text = (en: string, zh: string) => string;

/** 0 to 100, or null while the size is not known yet. */
export function backupPercent(running: RunningBackup): number | null {
  if (!running.phase || !running.total) return null;
  return Math.min(100, Math.floor(100 * (running.done ?? 0) / running.total));
}

export function runningBackupText(running: RunningBackup, text: Text): string {
  const percent = backupPercent(running);
  const whose = running.kind === "auto" ? text("Automatic backup: ", "自动备份：") : "";
  if (percent === null) return whose + text("reading what there is…", "正在读取内容…");
  return whose + (running.phase === "checking"
    ? text(`checking the file, ${percent}%`, `正在检查文件，${percent}%`)
    : text(`writing, ${percent}%`, `正在写入，${percent}%`));
}

/** Why there is no backup, by the code of /api/backups; `error` is what the Worker said. */
export function backupFailureText(code: string | undefined, error: string, directory: string, text: Text): string {
  switch (code) {
    case "disk_full": return text(
      `The disk that holds the backups is full (${directory}). Free some space or delete older backups, then try again.`,
      `保存备份的磁盘已满（${directory}）。请释放空间或删除较早的备份，然后重试。`);
    case "folder_missing": return text(
      `The backups folder does not exist or cannot be reached: ${directory}`, `备份目录不存在或无法访问：${directory}`);
    case "not_writable": return text(
      `OpenProgram may not write to the backups folder: ${directory}`, `OpenProgram 没有写入备份目录的权限：${directory}`);
    case "source": return text(error, `有文件无法读取。${error}`);
    case "busy": return text("Another backup or restore is running.", "另一个备份或恢复正在进行。");
    case "cancelled": return text("It was cancelled.", "已取消。");
    case "interrupted": return text("OpenProgram stopped before it was finished.", "OpenProgram 在完成之前停止了。");
    case "crashed": return text(
      "The process that makes the backup ended before it was finished. The log says more.",
      "创建备份的进程提前结束，详情见日志。");
    default: return error;
  }
}

/** Whether somebody has to do something about it. */
export const isBackupProblem = (last: LastBackup) =>
  !last.ok && last.code !== "cancelled" && last.code !== "interrupted";

const LOOK_MS = 1500;
/** A large archive takes minutes to unpack and check. */
const WAIT_MS = 20 * 60_000;

/** The outcome of restore `id`; null when none came in time, "signed-out" when
 *  this browser is refused. A Worker restores before it answers and makes a new
 *  owner token when it starts, which only the App can fetch: the restore has
 *  ended then, and the page cannot read how. The Worker is away for part of the
 *  wait, so a read that fails otherwise is only tried again. */
export async function waitForRestore(
  id: string,
  { lookMs = LOOK_MS, waitMs = WAIT_MS }: { lookMs?: number; waitMs?: number } = {},
): Promise<RestoreResult | "signed-out" | null> {
  const until = Date.now() + waitMs;
  while (Date.now() < until) {
    await new Promise((resolve) => setTimeout(resolve, lookMs));
    try {
      const response = await fetch(BACKUPS_URL, { cache: "no-store" });
      if (response.status === 401 && !(await recoverOwnerAuth()) && !isDesktopOwnerAuth()) return "signed-out";
      if (!response.ok) continue;
      const { last_restore: last } = await response.json() as BackupsReply;
      if (last?.id === id) return last;
    } catch {
      // The Worker is restarting.
    }
  }
  return null;
}

/** The sentence for a restore that did not succeed. */
export function restoreOutcome(result: RestoreResult | null, text: (en: string, zh: string) => string): string {
  if (!result) {
    return text(
      "The restore gave no result in time. Restart OpenProgram and look at this page again.",
      "没有在时限内得到恢复结果，请重启 OpenProgram 后再查看本页。",
    );
  }
  const reason = result.code === "interrupted"
    ? text("OpenProgram stopped before the restore was finished. Restore it again.", "恢复完成之前 OpenProgram 停止了，请重新恢复。")
    : result.error ?? "";
  return result.previous_state === false
    ? text(
      `The restore failed and the earlier state could not be put back whole. It is in the backup ${result.safety ?? ""}. ${reason}`,
      `恢复失败，之前的状态未能完整还原，它保存在备份 ${result.safety ?? ""} 里。${reason}`,
    )
    : text(`The restore failed. Nothing was changed. ${reason}`, `恢复失败，内容没有改变。${reason}`);
}
