/** Small pure helpers shared by the timeline subcomponents. */

import type { CommitItem, CommitMeta } from "./types";
import { sendRuntimeCommand } from "@/lib/runtime-bridge/session/session-load";

export function fmtRelTime(ts: number, text?: (en: string, zh: string) => string): string {
  const tr = text ?? ((en: string) => en);
  const now = Date.now() / 1000;
  const d = Math.max(0, now - ts);
  if (d < 60) {
    const n = Math.round(d);
    return tr(`${n}s ago`, `${n} 秒前`);
  }
  if (d < 3600) {
    const n = Math.round(d / 60);
    return tr(`${n}m ago`, `${n} 分钟前`);
  }
  if (d < 86400) {
    const n = Math.round(d / 3600);
    return tr(`${n}h ago`, `${n} 小时前`);
  }
  const n = Math.round(d / 86400);
  return tr(`${n}d ago`, `${n} 天前`);
}

/** Fire-and-forget WS send. No-op if the socket isn't connected;
 *  the caller re-fires on reconnect via the auto-refresh path. */
export function wsSend(obj: unknown): boolean {
  return sendRuntimeCommand(obj);
}

/** How many items are in each state. */
export function countStates(items: CommitItem[]): Map<CommitItem["state"], number> {
  const counts = new Map<CommitItem["state"], number>();
  for (const item of items) counts.set(item.state, (counts.get(item.state) ?? 0) + 1);
  return counts;
}

/** Bucket requests sharing a turn_group_id into one row. Preserves
 *  the order requests arrive in (newest-first per backend); attempts
 *  inside a group are sorted oldest→newest so the switcher numbers
 *  ascend chronologically. */
export function groupCommits(
  commits: CommitMeta[],
): Array<{ id: string; attempts: CommitMeta[] }> {
  const out: Array<{ id: string; attempts: CommitMeta[] }> = [];
  const idx = new Map<string, number>();
  for (const c of commits) {
    let i = idx.get(c.turn_group_id);
    if (i === undefined) {
      i = out.length;
      idx.set(c.turn_group_id, i);
      out.push({ id: c.turn_group_id, attempts: [] });
    }
    out[i].attempts.push(c);
  }
  for (const g of out) g.attempts.sort((a, b) => a.created_at - b.created_at);
  return out;
}
