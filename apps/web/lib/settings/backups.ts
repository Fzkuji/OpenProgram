/** What /api/backups answers, and waiting for the restore that a restarted Worker carries out. */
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
  error?: string;
  /** The archive of the state before the restore. */
  safety?: string;
  /** After a failure: everything is as it was. */
  previous_state?: boolean;
}

export interface BackupsReply {
  backups: Backup[];
  directory: string;
  automatic: "off" | "daily" | "weekly";
  automatic_kept: number;
  pending_restore: string | null;
  last_restore: RestoreResult | null;
}

export const backupDownloadUrl = (name: string) => `${BACKUPS_URL}/${encodeURIComponent(name)}/download`;

const LOOK_MS = 1500;
/** A large archive takes minutes to unpack and check. */
const WAIT_MS = 20 * 60_000;

/** The outcome of restore `id`; null when none came in time. The Worker is
 *  away for part of the wait, so a read that fails is only tried again. */
export async function waitForRestore(
  id: string,
  { lookMs = LOOK_MS, waitMs = WAIT_MS }: { lookMs?: number; waitMs?: number } = {},
): Promise<RestoreResult | null> {
  const until = Date.now() + waitMs;
  while (Date.now() < until) {
    await new Promise((resolve) => setTimeout(resolve, lookMs));
    try {
      const response = await fetch(BACKUPS_URL, { cache: "no-store" });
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
  const reason = result.error ?? "";
  return result.previous_state === false
    ? text(
      `The restore failed and the earlier state could not be put back whole. It is in the backup ${result.safety ?? ""}. ${reason}`,
      `恢复失败，之前的状态未能完整还原，它保存在备份 ${result.safety ?? ""} 里。${reason}`,
    )
    : text(`The restore failed. Nothing was changed. ${reason}`, `恢复失败，内容没有改变。${reason}`);
}
