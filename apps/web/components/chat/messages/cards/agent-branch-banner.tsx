"use client";

/**
 * "You are on a sub-agent's branch" banner.
 *
 * Shown at the top of the transcript whenever the ACTIVE branch's root
 * is a spawn root (`source=agent_spawn`) — i.e. the user took over a
 * sub-agent's conversation (attach-card Switch, DAG agent badge). The
 * attach card that jumped here lives on the MAIN branch's transcript,
 * so once you're on the agent branch there is no card to click — this
 * banner is the way back: one click checks out the tip of the branch
 * the agent was spawned from.
 */

import { useConversationDetails, type SpawnedBranch } from "@/lib/chat/conversation-details";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import { hasPrimaryModifier } from "@/lib/shortcut-keys";
import { rowToShow } from "@/lib/chat/history/row-to-show";
import { openSessionAtBranch } from "@/lib/runtime-bridge/session/conversations";

export function useSpawnedBranch(sessionId: string | null): SpawnedBranch | null {
  const branch = useConversationDetails((s) => (sessionId ? s.details[sessionId]?.spawned_branch : undefined));
  return branch && branch.caller_id !== "ROOT" ? branch : null;
}

export function AgentBranchBanner({ sessionId: explicitSessionId }: { sessionId?: string | null } = {}) {
  const { text } = useTranslation();
  const sessionId = useSessionStore((s) => explicitSessionId === undefined ? s.currentSessionId : explicitSessionId);
  const branch = useSpawnedBranch(sessionId);
  if (!branch || !sessionId) return null;
  const callerSessionId = branch.caller_session_id && branch.caller_session_id !== sessionId
    ? branch.caller_session_id : undefined;
  const backTarget = branch.back_target || branch.caller_head_id || branch.caller_id;
  const target = backTarget && backTarget !== "ROOT" ? backTarget : undefined;
  if (!target && !callerSessionId) return null;
  const name = branch.label?.trim() || (branch.root_id || branch.caller_id).slice(0, 8);
  const goBack = (e: React.MouseEvent) => {
    // Reopen and highlight the original sub-agent timeline row after reload.
    if (!callerSessionId && branch.first_reply) {
      rowToShow.subAgent = {
        head: branch.first_reply,
        anchor: branch.caller_id,
      };
    }
    const targetSid = callerSessionId || sessionId;
    void openSessionAtBranch(targetSid, target, {
      currentSessionId: sessionId,
      split: hasPrimaryModifier(e),
    });
  };
  return (
    <div className="agent-branch-banner">
      <span className="agent-branch-banner-label">
        {text("Viewing sub-agent branch", "正在查看子 Agent 分支")}
        {" · "}
        {name}
      </span>
      <Button type="button" variant="elevated" size="xs" onClick={goBack}>
        {callerSessionId
          ? text("Back to source conversation", "返回源对话")
          : text("Back to main conversation", "返回主对话")}
      </Button>
    </div>
  );
}
