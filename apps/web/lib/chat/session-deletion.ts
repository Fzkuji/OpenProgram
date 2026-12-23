import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { getSocket } from "@/lib/runtime-bridge/state";

interface DeleteWait {
  owner: WebSocket;
  controller: AbortController;
  commit: () => void;
}
const pending = new Map<string, DeleteWait>();

/** Either the requesting socket's receipt or the Worker's broadcast confirms
 *  a committed deletion. The other frame must not navigate a second time. */
export function confirmSessionDeletion(sessionId: string, source: WebSocket): boolean {
  const wait = pending.get(sessionId);
  if (!wait || wait.owner !== source || getSocket() !== source) return false;
  pending.delete(sessionId);
  wait.controller.abort();
  wait.commit();
  return true;
}

interface DeleteReply {
  session_id: string;
  status: "deleted" | "failed" | "error";
  error_code?: string;
}

/** A destructive request is sent once. A timeout cannot tell us whether the
 *  Worker deleted the session, so a later broadcast can still reconcile it. */
export async function requestSessionDeletion(sessionId: string, commit: () => void): Promise<void> {
  if (pending.has(sessionId)) return;
  const owner = getSocket();
  if (!owner || owner.readyState !== WebSocket.OPEN) {
    showToast(translateText("Connect before deleting this conversation.", "请先连接，再删除会话。"),
      { tone: "error", sessionId });
    return;
  }
  const wait = { owner, controller: new AbortController(), commit };
  pending.set(sessionId, wait);
  const result = await wsRequest<DeleteReply>(
    "delete_session", { session_id: sessionId }, "session_delete_result",
    (data) => data.session_id === sessionId && (data.status === "deleted" || data.status === "failed"),
    20_000, { requestId: true, signal: wait.controller.signal },
  ).catch(() => null);
  if (pending.get(sessionId) !== wait) return;
  if (result?.status === "deleted" && confirmSessionDeletion(sessionId, owner)) return;
  pending.delete(sessionId);
  if (!result || owner !== getSocket() || (result.status === "error" && result.error_code !== "forbidden")) {
    showToast(translateText(
      "Deletion not confirmed. Check the conversation list after reconnecting.",
      "未确认是否已删除。重新连接后请查看会话列表。",
    ), { tone: "warn", sessionId });
  } else {
    showToast(result.error_code === "forbidden"
      ? translateText("You do not have permission to delete this conversation.", "你没有删除该会话的权限。")
      : translateText("Could not delete this conversation.", "会话删除失败。"),
    { tone: "error", sessionId });
  }
}
