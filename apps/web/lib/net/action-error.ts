import { showToast } from "@/lib/format-utils/toast";
import { isWsRequestPending } from "@/lib/net/ws/ws-request";
import { missedSinceLoad } from "@/lib/net/ws/missed-since-load";
import { DISK_FULL_EVENT } from "@/lib/settings/disk-full";

export interface ActionErrorNotice {
  action: string;
  code: string;
  en: string;
  zh: string;
  requestId?: string;
  sessionId?: string;
  retryable: boolean;
}

function safeMetadata(value: unknown): string | undefined {
  if (typeof value !== "string" || !value) return undefined;
  const chars = [...value];
  if (chars.length > 128) return undefined;
  if (chars.some((char) => char !== " " && /[\p{C}\p{Z}]/u.test(char))) {
    return undefined;
  }
  return value;
}

/** Normalize current and legacy command failures without exposing wire text. */
export function operationErrorNotice(
  data?: Record<string, unknown>,
): ActionErrorNotice {
  const action = safeMetadata(data?.action) ?? "?";
  const wireCode = typeof data?.code === "string" && data.code
    ? data.code
    : undefined;
  // Before action_error codes existed, the only code-less producer was the
  // unknown-action fallback. Keep that meaning while old servers are in use.
  const code = wireCode ?? "unknown_action";
  const requestId = safeMetadata(data?.request_id);
  const sessionId = safeMetadata(data?.session_id);
  const retryable = data?.retryable === true;
  if (code === "unknown_action") {
    return {
      action,
      code,
      en: `Unknown action ${action} — no backend handler`,
      zh: `未知操作 ${action} — 后端没有对应处理器`,
      requestId,
      sessionId,
      retryable,
    };
  }
  if (code === "disk_full") {
    window.dispatchEvent(new CustomEvent(DISK_FULL_EVENT));
    return {
      action,
      code,
      en: "The disk is full, so this could not be saved. Free some space, then try again.",
      zh: "磁盘已满，未能保存。请先释放空间，然后重试。",
      requestId,
      sessionId,
      retryable,
    };
  }
  if (code === "conversation_not_converted" || code === "conversation_converting") {
    const later = code === "conversation_converting";
    return {
      action,
      code,
      en: later ? "This conversation is still being converted. Try again in a moment."
        : "This conversation is from an earlier version and could not be converted.",
      zh: later ? "这条对话还在转换，请稍后再试。" : "这条对话来自早期版本，无法转换。",
      requestId,
      sessionId,
      retryable,
    };
  }
  return {
    action,
    code,
    en: `Action ${action} failed`,
    zh: `操作 ${action} 失败`,
    requestId,
    sessionId,
    retryable,
  };
}

export function consumeOperationError(
  data: Record<string, unknown> | undefined,
  translate: (...variants: string[]) => string,
): ActionErrorNotice {
  const notice = operationErrorNotice(data);
  console.error(
    "[useWS] backend action failed:",
    notice.action,
    notice.code,
  );
  showToast(translate(notice.en, notice.zh), { tone: "error" });
  return notice;
}

/** Consume command-error frames at the WebSocket dispatch boundary. */
export function consumeCommandErrorFrame(
  frame: { type?: string; error?: unknown; data?: Record<string, unknown> },
  translate: (...variants: string[]) => string,
): boolean {
  // The refusal of access names the command at the top of the frame.
  const forbidden = frame.type === "error" && frame.error === "forbidden" && frame.data === undefined;
  if (!forbidden && frame.type !== "operation_error" && frame.type !== "action_error") {
    return false;
  }
  const data = forbidden ? { ...(frame as Record<string, unknown>), code: "forbidden" } as Record<string, unknown> : frame.data;
  // wsRequest owns correlated failures.  The global dispatcher must leave
  // those frames available to the request listener and avoid a duplicate
  // toast; uncorrelated errors remain user-visible here.
  if (isWsRequestPending(data?.request_id, data?.action)) return false;
  // The waiting send took the answer to its own transmission already
  // (settleSendAnswer). Any other is about a send that has ended.
  if (data?.action === "chat") return true;
  // A read the page sent by itself (loading a conversation, listing
  // branches, replaying a run) is not something the user did: its failure
  // is logged and the page keeps what it shows; the next read tries again.
  const action = typeof data?.action === "string" ? data.action : "";
  if (isBackgroundAction(action)) {
    // A computer on a version without `changes_since` cannot tell what the
    // page missed: everything is read again now instead of after the wait.
    if (action === "changes_since") missedSinceLoad(null);
    const notice = operationErrorNotice(data);
    console.warn("[useWS] background read failed:", notice.action, notice.code);
    return true;
  }
  consumeOperationError(data, translate);
  return true;
}

const BACKGROUND_ACTIONS = new Set([
  "changes_since",
  "execution.replay",
  "mark_session_read",
  "project_file_operation_status",
  "reminder_shown",
  "set_attended",
  "set_window_hidden",
  "turn_operation_status",
  "webtab_closed",
  "webtab_register",
  "webtab_result",
]);

/** Actions the page sends on its own to read or report state, never as
 *  the user's own request. */
export function isBackgroundAction(action: string): boolean {
  return BACKGROUND_ACTIONS.has(action) || /^(list|get|load|read|subscribe)_/.test(action);
}

export const actionErrorNotice = operationErrorNotice;
export const consumeActionError = consumeOperationError;
