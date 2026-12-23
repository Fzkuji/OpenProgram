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

import { useSyncExternalStore } from "react";

import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import { hasPrimaryModifier } from "@/lib/shortcut-keys";
import { runtimeState } from "@/lib/runtime-bridge/state";
import { openSessionAtBranch } from "@/lib/runtime-bridge/session/conversations";

interface SpawnedBranch {
  root_id?: string;
  caller_id: string;
  caller_head_id?: string | null;
  caller_session_id?: string | null;
  back_target?: string | null;
  first_reply?: string | null;
  label?: string | null;
}

// The session load installs an immutable branch descriptor before publishing
// its rows through applyReadToView. That commit also covers split views and
// unchanged branch listings. A branches-updated event can precede the read.
export function useSpawnedBranch(sessionId: string | null): SpawnedBranch | null {
  return useSyncExternalStore(useSessionStore.subscribe, () => {
    if (!sessionId) return null;
    const conv = runtimeState.conversations[sessionId] as { spawned_branch?: SpawnedBranch | null } | undefined;
    const branch = conv?.spawned_branch;
    return branch && branch.caller_id !== "ROOT" ? branch : null;
  }, () => null);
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
      runtimeState._pendingExpandAttach = {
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
          ? text("Back to source conversation", "返回源会话")
          : text("Back to main conversation", "返回主对话")}
      </Button>
    </div>
  );
}
