/**
 * The continuation of a reply a usage limit ended
 * (`openprogram/runtime/conversation/limit_continuation.py`): whether the
 * conversation goes on by itself after the reset, and the line that says so.
 */
import { jsonFetch } from "@/lib/net/fetch-client";
import { clockLabel, type Text } from "@/lib/models/provider-state";

export type LimitContinuationState = "waiting" | "cancelled" | "off" | "stopped" | "expired" | "failed" | "not_continued";

export interface LimitContinuationView {
  reply_id: string;
  state: LimitContinuationState;
  /** Unix seconds. */
  resets_at: number;
  continues_at: number;
  /** Continuations in a row that led to this reply. */
  count: number;
  max_in_a_row: number;
  /** With `not_continued`: who goes on with it instead. */
  why?: "helper" | "check_in" | "one_shot";
}

const url = (sessionId: string) => `/api/sessions/${encodeURIComponent(sessionId)}/limit-continuation`;

export async function fetchLimitContinuation(sessionId: string, replyId: string): Promise<LimitContinuationView | null> {
  const { continuation } = await jsonFetch<{ continuation: LimitContinuationView | null }>(
    `${url(sessionId)}?reply_id=${encodeURIComponent(replyId)}`,
  );
  return continuation;
}

export async function changeLimitContinuation(
  sessionId: string, replyId: string, action: "cancel" | "continue",
): Promise<void> {
  await jsonFetch(url(sessionId), { method: "POST", body: JSON.stringify({ reply_id: replyId, action }) });
}

/** The line under the reset time and the one button beside it, which a turn
 *  something else goes on with does not have. `now` is Unix seconds. */
export function limitContinuationText(
  view: LimitContinuationView, text: Text, now: number = Date.now() / 1000,
): { line: string; action?: "cancel" | "continue"; label?: string } {
  if (view.state === "not_continued") {
    return { line: {
      helper: text(
        "A sub-agent does not continue by itself; the agent that started it was told about the limit",
        "子 Agent 不会自动继续；启动它的 Agent 已收到限制信息",
      ),
      check_in: text("The next check-in goes on with this", "下一次检查会接着处理"),
      one_shot: text(
        "A single run from the command line does not continue by itself; send a message to go on",
        "命令行的单次运行不会自动继续；发送消息即可接着进行",
      ),
    }[view.why ?? "one_shot"] };
  }
  const at = clockLabel(view.continues_at, text, now);
  if (view.state === "waiting") {
    const ordinal = view.count > 0 ? ` (${view.count + 1}/${view.max_in_a_row})` : "";
    return {
      line: view.continues_at > now
        ? text(`Continues automatically at ${at}${ordinal}`, `${at} 自动继续${ordinal}`)
        : text("Continuing automatically", "正在自动继续"),
      action: "cancel",
      label: text("Cancel", "取消"),
    };
  }
  const reset = view.resets_at <= now;
  const label = reset ? text("Continue now", "现在继续") : text("Continue after the reset", "重置后继续");
  const line = {
    cancelled: text("Automatic continuation cancelled", "已取消自动继续"),
    off: text("Automatic continuation is off in Settings", "设置中已关闭自动继续"),
    stopped: text(
      `Stopped after ${view.max_in_a_row} automatic continuations in a row`,
      `已连续自动继续 ${view.max_in_a_row} 次，不再自动继续`,
    ),
    expired: text("The limit reset while OpenProgram was not running", "限制重置时 OpenProgram 没有运行"),
    failed: text("The conversation could not be continued automatically", "未能自动继续对话"),
  }[view.state];
  return { line, action: "continue", label };
}
