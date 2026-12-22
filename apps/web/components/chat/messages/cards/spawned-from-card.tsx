"use client";

/**
 * SpawnedFromCard — rendered above a sub-branch's first user msg.
 *
 * Mirror of the main-lane ``AttachCard``: where AttachCard says
 * "this turn spawned the listfn branch", SpawnedFromCard says
 * "this branch was spawned from <main turn>". Clicking Switch
 * checks out the caller turn so the user can jump back to the
 * branch that started this one.
 *
 * On the sub-agent branch the head is on, the AgentBranchBanner already
 * names the agent and leads back; the card would repeat it, so it stays
 * out.
 */
import { useRef } from "react";

import type { ChatMsg } from "@/lib/session-store";

import { selectRow, useSessionStore } from "@/lib/session-store";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { platformKeyCaps } from "@/lib/shortcut-keys";
import { runtimeState } from "@/lib/runtime-bridge/state";
import { openSessionAtBranch } from "@/lib/runtime-bridge/session/conversations";
import {
  type AnimatedNavIconHandle,
  ArrowUpRightIcon,
} from "@/components/animated-icons";
import { useRowSessionId } from "../list/transcript-view-scope";

export function SpawnedFromCard({ msg }: { msg: ChatMsg }) {
  const sessionId = useRowSessionId();
  const { text } = useTranslation();
  const switchIconRef = useRef<AnimatedNavIconHandle>(null);
  const sf = msg.spawnedFrom;
  const callerSessionId = sf?.sessionId && sf.sessionId !== sessionId ? sf.sessionId : undefined;
  const callerSessionTitle = useSessionStore(
    (s) => (callerSessionId ? s.conversations[callerSessionId]?.title : undefined) || "",
  );
  if (!sf || !sf.callerId || sf.callerId === "ROOT") return null;
  const onBranch = sessionId && (runtimeState.conversations[sessionId] as
    | { spawned_branch?: { root_id?: string } | null }
    | undefined)?.spawned_branch?.root_id === msg.id;
  if (onBranch) return null;

  const crossSession = Boolean(callerSessionId);
  const label = sf.label || callerSessionTitle || sf.callerId.slice(0, 8);

  function switchBack(e?: React.MouseEvent) {
    if (!sf || !sf.callerId || sf.callerId === "ROOT") return;
    const targetSid = callerSessionId || sessionId;
    if (!targetSid) return;
    if (!crossSession && sessionId) {
      const state = useSessionStore.getState();
      const firstReply = (state.messageOrder[sessionId] || [])
        .map((id) => selectRow(sessionId, id)(state))
        .find((row) => row?.role === "assistant" && row.calledBy === msg.id)?.id;
      if (firstReply) {
        runtimeState._pendingExpandAttach = {
          head: firstReply,
          anchor: sf.callerId,
        };
      }
    }
    const spawned = !crossSession && sessionId
      ? (runtimeState.conversations[sessionId] as
        | { spawned_branch?: { root_id?: string; back_target?: string } | null }
        | undefined)?.spawned_branch
      : null;
    const target = spawned?.root_id === msg.id && spawned.back_target
      ? spawned.back_target
      : sf.callerId;
    void openSessionAtBranch(targetSid, target, {
      currentSessionId: sessionId,
      split: Boolean(e?.metaKey || e?.ctrlKey),
    });
  }

  return (
    <div className="attach-row" data-spawned-root={msg.id}>
      <div className="attach-card" data-spawned-from={sf.callerId} data-peer-session-id={callerSessionId}>
        <div className="attach-card-header">
          <div className="attach-card-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor"
                 strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <polyline points="20 7 14 13 20 19" />
              <line x1="4" y1="5" x2="12" y2="5" />
              <line x1="4" y1="19" x2="12" y2="19" />
            </svg>
          </div>
          <div className="attach-card-meta">
            <div className="attach-card-label">
              {text("Spawned from:", "创建自：")} <span className="attach-card-source">{label}</span>
            </div>
            <div className="attach-card-sub">
              {crossSession
                ? text(
                    `started from session ${callerSessionTitle || callerSessionId}`,
                    `由会话 ${callerSessionTitle || callerSessionId} 创建`,
                  )
                : text(
                    "this branch was started by a task() call on another turn",
                    "这个分支由另一个回合中的 task() 调用创建",
                  )}
            </div>
          </div>
          <HoverTip
            label={
              crossSession ? (
                <TipBody
                  title={text("Open source conversation", "打开源会话")}
                  detail={text(`${platformKeyCaps("⌘")}-click to open in split view`, `按住 ${platformKeyCaps("⌘")} 点击以分屏打开`)}
                />
              ) : (
                text("Switch back to the calling turn", "切回调用它的回合")
              )
            }
          >
            <button
              type="button"
              className="attach-card-open"
              onClick={switchBack}
              onMouseEnter={() => switchIconRef.current?.startAnimation?.()}
              onMouseLeave={() => switchIconRef.current?.stopAnimation?.()}
              aria-label={
                crossSession
                  ? text("Open source conversation", "打开源会话")
                  : text("Switch back to the calling turn", "切回调用它的回合")
              }
            >
              {crossSession ? text("Open", "打开") : text("Switch", "切换")}
              <ArrowUpRightIcon ref={switchIconRef} size={14} />
            </button>
          </HoverTip>
        </div>
      </div>
    </div>
  );
}
