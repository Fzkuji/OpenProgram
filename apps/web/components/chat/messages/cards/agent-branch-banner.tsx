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

import { useEffect, useState } from "react";

import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { runtimeState } from "@/lib/runtime-bridge/state";
import { openSessionAtBranch } from "@/lib/runtime-bridge/session/conversations";

interface GraphRow {
  id: string;
  role?: string;
  display?: string;
  function?: string;
  source?: string;
  predecessor?: string | null;
  caller?: string | null;
  created_at?: number;
  covers_ids?: unknown;
  spawn_remote_session?: string | null;
  spawned_from?: { label?: string | null; session_id?: string | null };
  branch_name?: string;
}

interface BannerInfo {
  name: string;
  backTarget: string;
  callerSessionId?: string;
  /** The agent's first reply — the id the sub-agent timeline row carries. */
  firstReply: string;
  /** The reply that dispatched the spawn — the bubble the reload
   *  scrolls to before opening its execution strip. */
  spawnCaller: string;
}

/** A row that continues a conversation chain (not execution machinery). */
function isConvRow(n: GraphRow): boolean {
  if (n.display === "root" || n.display === "runtime") return false;
  if (n.function) return false;
  if (Array.isArray(n.covers_ids)) return false;
  return n.role === "user" || n.role === "assistant";
}

interface SpawnedBranch {
  root_id?: string;
  caller_id: string;
  caller_head_id?: string | null;
  caller_session_id?: string | null;
  back_target?: string | null;
  first_reply?: string | null;
  label?: string | null;
}

function computeBanner(sessionId: string | null): BannerInfo | null {
  if (!sessionId) return null;
  const conv = runtimeState.conversations[sessionId] as
    | { graph?: GraphRow[]; head_id?: string; spawned_branch?: SpawnedBranch | null }
    | undefined;
  // The server names the branch with every session load; a bounded load
  // ships no graph to work it out from.
  const spawned = conv?.spawned_branch;
  if (spawned !== undefined) {
    if (!spawned || spawned.caller_id === "ROOT") return null;
    const callerSessionId =
      spawned.caller_session_id && spawned.caller_session_id !== sessionId
        ? spawned.caller_session_id
        : undefined;
    const rawBack = spawned.back_target || spawned.caller_head_id || spawned.caller_id || "";
    const backTarget = rawBack !== "ROOT" ? rawBack : "";
    if (!backTarget && !callerSessionId) return null;
    return {
      name:
        spawned.label?.trim() ||
        (spawned.root_id ? spawned.root_id.slice(0, 8) : "") ||
        (spawned.caller_id ? spawned.caller_id.slice(0, 8) : ""),
      backTarget,
      callerSessionId,
      firstReply: spawned.first_reply || "",
      spawnCaller: spawned.caller_id,
    };
  }
  const graph = conv?.graph;
  if (!Array.isArray(graph) || !graph.length) return null;
  const rows = (runtimeState._branchesByConv[sessionId] as
    | { head_msg_id?: string; name?: string; active?: boolean }[]
    | undefined) || [];
  const head = rows.find((b) => b.active)?.head_msg_id || conv?.head_id || "";
  if (!head) return null;
  const byId: Record<string, GraphRow> = Object.create(null);
  graph.forEach((n) => { byId[n.id] = n; });
  // Walk to the active branch's root.
  let cur = byId[head];
  const seen = new Set<string>();
  while (cur && cur.predecessor && byId[cur.predecessor]
      && !seen.has(cur.id)) {
    seen.add(cur.id);
    cur = byId[cur.predecessor];
  }
  if (!cur || cur.source !== "agent_spawn" || !cur.caller || cur.caller === "ROOT") return null;
  const remoteSession = cur.spawned_from?.session_id || cur.spawn_remote_session;
  if (remoteSession && remoteSession !== sessionId) {
    const name =
      rows.find((b) => b.head_msg_id === head)?.name?.trim()
      || (cur.spawned_from?.label || "").trim()
      || cur.branch_name?.trim()
      || cur.id.slice(0, 8);
    return {
      name,
      backTarget: cur.caller,
      callerSessionId: remoteSession,
      firstReply: "",
      spawnCaller: cur.caller,
    };
  }
  // The way back: from the spawning turn, follow the newest
  // conversation child down to that branch's tip.
  let back = byId[cur.caller];
  if (!back) return null;
  const hop = new Set<string>();
  for (;;) {
    hop.add(back.id);
    let next: GraphRow | null = null;
    for (const n of graph) {
      if (n.predecessor !== back.id || !isConvRow(n) || hop.has(n.id)) continue;
      if (!next || (n.created_at || 0) > (next.created_at || 0)) next = n;
    }
    if (!next) break;
    back = next;
  }
  const name =
    rows.find((b) => b.head_msg_id === head)?.name?.trim()
    || (cur.spawned_from?.label || "").trim()
    || cur.branch_name?.trim()
    || cur.id.slice(0, 8);
  const firstReply =
    graph.find((n) => n.predecessor === cur.id
      && n.role === "assistant" && isConvRow(n))?.id || "";
  return { name, backTarget: back.id, firstReply, spawnCaller: cur.caller };
}

export function AgentBranchBanner({ sessionId: explicitSessionId }: { sessionId?: string | null } = {}) {
  const { text } = useTranslation();
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  const sessionId = explicitSessionId === undefined ? currentSessionId : explicitSessionId;
  const [info, setInfo] = useState<BannerInfo | null>(null);
  useEffect(() => {
    const refresh = () => setInfo(computeBanner(sessionId));
    refresh();
    window.addEventListener("branches-updated", refresh);
    return () => window.removeEventListener("branches-updated", refresh);
  }, [sessionId]);
  if (!info || !sessionId) return null;
  const goBack = (e: React.MouseEvent) => {
    // Reopen and highlight the original sub-agent timeline row after reload.
    if (!info.callerSessionId && info.firstReply) {
      runtimeState._pendingExpandAttach = {
        head: info.firstReply,
        anchor: info.spawnCaller,
      };
    }
    const targetSid = info.callerSessionId || sessionId;
    void openSessionAtBranch(targetSid, info.backTarget || undefined, {
      currentSessionId: sessionId,
      split: e.metaKey || e.ctrlKey,
    });
  };
  return (
    <div className="agent-branch-banner">
      <span className="agent-branch-banner-label">
        {text("Viewing sub-agent branch", "正在查看子 agent 分支")}
        {" · "}
        {info.name}
      </span>
      <button type="button" className="agent-branch-banner-back"
        onClick={goBack}>
        {info.callerSessionId
          ? text("Back to source conversation", "返回源会话")
          : text("Back to main conversation", "返回主对话")}
      </button>
    </div>
  );
}
