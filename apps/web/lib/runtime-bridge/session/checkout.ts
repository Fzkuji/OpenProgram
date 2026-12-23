/** Switching a conversation to another branch over the page's socket. */
import { pendingBranchSettings } from "@/lib/agents/branch-settings";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { requestSessionLoad } from "./session-load";

/** Move the conversation to `headMsgId`. Resolves to the server's answer;
 *  a refusal is the caller's to show. The answer itself switches the page
 *  (`onBranchCheckedOut`), so one that comes late does too. */
export async function checkoutBranch(
  sessionId: string, headMsgId: string, branchId?: string,
): Promise<{ ok: boolean; code?: string }> {
  await pendingBranchSettings(sessionId);
  const reply = await wsRequest<{ ok?: boolean; code?: string; error_code?: string }>(
    "checkout_branch",
    { session_id: sessionId, head_msg_id: headMsgId, ...(branchId ? { branch_id: branchId } : {}) },
    "branch_checked_out", { requestId: true }, 8000);
  // Without an answer only a read tells which branch is shown.
  if (!reply) requestSessionLoad({ action: "load_session", session_id: sessionId }, true);
  return { ok: !!reply?.ok, code: reply?.code ?? reply?.error_code };
}

/** `checkoutBranch` for a click whose place shows no refusal of its own. */
export async function switchBranch(sessionId: string, headMsgId: string, branchId?: string): Promise<boolean> {
  const { ok } = await checkoutBranch(sessionId, headMsgId, branchId);
  if (!ok) showToast(translateText("Could not switch branches.", "切换分支失败。"), { tone: "error" });
  return ok;
}
