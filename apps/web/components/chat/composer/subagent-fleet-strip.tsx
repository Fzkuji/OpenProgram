"use client";

/**
 * Sticky active sub-agent fleet strip mounted above the composer.
 *
 * Completely invisible (returns `null`, 0 DOM height) whenever no sub-agents
 * or background agent jobs are actively running in the current session. When
 * 1+ sub-agents are live, renders a compact collapsible `MotionDrawer` strip
 * with active count, each agent's role/name, orbiting live indicator
 * (`StepOrbit`), live `doing` status, click-to-inspect/jump, and cancel.
 */
import { useMemo, useState, type MouseEvent } from "react";
import { ArrowUpRight, ChevronRight, Square } from "lucide-react";

import { BotGlyph } from "@/components/avatar/bot/bot-glyph";
import { ShimmerText } from "@/components/chat/messages/execution/shimmer-text";
import { StepOrbit } from "@/components/chat/messages/execution/step-orbit";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { HoverTip } from "@/components/ui/tooltip";
import { useToolPreparing } from "@/lib/chat/tool-preparing";
import { loadSubAgentTranscript, subAgentChatKey } from "@/lib/chat/transcript/sub-agent-transcripts";
import { useNow } from "@/lib/clock/use-now";
import { sendExecutionCancel } from "@/lib/execution/cancel-execution";
import { ELAPSED_CADENCE, formatElapsed } from "@/lib/format-utils/elapsed";
import { useTranslation } from "@/lib/i18n";
import { subAgentShape } from "@/lib/runtime-bridge/dag/render/agent-look";
import { checkoutBranch } from "@/lib/runtime-bridge/session/checkout";
import * as conversationsModule from "@/lib/runtime-bridge/session/conversations";
import { sendRuntimeCommand } from "@/lib/runtime-bridge/session/session-load";
import { useSessionStore } from "@/lib/session-store";
import { cn } from "@/lib/utils";

import {
  collectActiveSubAgents,
  subAgentFleetStatusText,
  type ActiveSubAgent,
} from "./subagent-fleet-model";

function cssEscape(value: string): string {
  return typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(value) : value;
}

function flashElement(el: HTMLElement): void {
  el.scrollIntoView?.({ behavior: "smooth", block: "center" });
  el.classList.add("dag-flash");
  window.setTimeout(() => el.classList.remove("dag-flash"), 1400);
}

function nextFrame(): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, 16);
  });
}

async function waitForStepElement(headSelector: string, msgSelector: string, maxAttempts = 16): Promise<HTMLElement | null> {
  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    await nextFrame();
    const found = (headSelector ? document.querySelector<HTMLElement>(headSelector) : null)
      ?? document.querySelector<HTMLElement>(msgSelector);
    if (found) return found;
  }
  return null;
}

/** Reveal and inspect an active sub-agent in the transcript, or open its branch. */
export async function inspectActiveSubAgent(
  agent: ActiveSubAgent,
  currentSessionId: string,
  event?: { metaKey?: boolean; ctrlKey?: boolean },
): Promise<void> {
  if (typeof document !== "undefined" && agent.targetSessionId === currentSessionId) {
    const headSelector = agent.headId
      ? `.tl-step[data-head-id="${cssEscape(agent.headId)}"]`
      : "";
    const msgSelector = `.tl-step[data-msg-id="${cssEscape(agent.cardId)}"]`;
    const anchorSelector = `[data-msg-id="${cssEscape(agent.anchorId)}"], [data-msg-ids~="${cssEscape(agent.anchorId)}"]`;

    let stepEl = (headSelector ? document.querySelector<HTMLElement>(headSelector) : null)
      ?? document.querySelector<HTMLElement>(msgSelector);

    if (!stepEl && agent.headId) {
      const strip = document.querySelector<HTMLElement>(`.tl[data-subagent-heads~="${cssEscape(agent.headId)}"]`);
      if (strip?.getAttribute("data-open") === "0") {
        strip.querySelector<HTMLElement>(".tl-toggle")?.click();
        // Collapsed execution strips mount children asynchronously via React + MotionDrawer.
        stepEl = await waitForStepElement(headSelector, msgSelector);
      } else {
        stepEl = (headSelector ? document.querySelector<HTMLElement>(headSelector) : null)
          ?? document.querySelector<HTMLElement>(msgSelector);
      }
    }

    if (stepEl) {
      const headBtn = stepEl.querySelector<HTMLElement>('.tl-step-head[aria-expanded="false"]');
      headBtn?.click();
      flashElement(stepEl);
      return;
    }

    const anchorEl = document.querySelector<HTMLElement>(anchorSelector);
    if (anchorEl) {
      flashElement(anchorEl);
      return;
    }
  }

  // Fallback when the sub-agent's transcript lives in another session or off-window branch.
  if (!agent.targetSessionId) return;
  const target = (await loadSubAgentTranscript(agent.targetSessionId, agent.key, {
    jobId: agent.jobId || undefined,
    headId: agent.headId || undefined,
  })) || agent.headId;
  if (
    agent.targetSessionId !== currentSessionId
    && "openSessionAtBranch" in conversationsModule
    && typeof conversationsModule.openSessionAtBranch === "function"
  ) {
    await conversationsModule.openSessionAtBranch(agent.targetSessionId, target || undefined, {
      currentSessionId,
      split: Boolean(event?.metaKey || event?.ctrlKey),
    });
    return;
  }
  if (target) {
    await checkoutBranch(agent.targetSessionId, target);
  }
}

function FleetAgentRow({
  agent,
  sessionId,
}: {
  agent: ActiveSubAgent;
  sessionId: string;
}) {
  const { text } = useTranslation();
  const cancelling = agent.status === "cancelling";
  const running = !cancelling;
  const chatKey = agent.targetSessionId ? subAgentChatKey(agent.targetSessionId, agent.key) : "";
  const replyId = useSessionStore((state) =>
    running && chatKey ? state.messageOrder[chatKey]?.at(-1) : undefined,
  );
  const preparing = useToolPreparing(
    agent.targetSessionId || undefined,
    replyId,
    running && Boolean(agent.targetSessionId && replyId),
    true,
  );
  const reply = useSessionStore((state) =>
    running && chatKey && replyId ? state.rowsByView[chatKey]?.[replyId] : undefined,
  );
  const liveStatus = subAgentFleetStatusText(agent, {
    blocks: reply?.blocks,
    retry: reply?.retryStatus,
    preparing,
    text,
  });
  const nowMs = useNow(running && agent.startedAtMs !== null ? ELAPSED_CADENCE : null, agent.startedAtMs ?? 0);
  const elapsed = running && agent.startedAtMs !== null
    ? formatElapsed(Math.max(0, nowMs - agent.startedAtMs) / 1000, text)
    : "";
  const canCancel = Boolean(agent.executionId && typeof agent.statusVersion === "number");

  function handleInspect(event: MouseEvent<HTMLButtonElement>) {
    void inspectActiveSubAgent(agent, sessionId, event);
  }

  function handleCancel(event: MouseEvent<HTMLButtonElement>) {
    event.stopPropagation();
    if (!canCancel) return;
    sendExecutionCancel(sendRuntimeCommand, agent.executionId, agent.statusVersion!);
  }

  return (
    <div
      className="flex items-center gap-1 border-t border-(--border-light) pr-1.5 first:border-t-0"
      data-fleet-agent={agent.key}
      data-status={agent.status}
    >
      <button
        type="button"
        className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 rounded-md border-0 bg-transparent px-2.5 py-1.5 text-left font-sans text-fs-xs text-text-primary hover:bg-(--bg-hover) focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-(--focus-ring)"
        onClick={handleInspect}
        aria-label={text(`Inspect ${agent.name}`, `查看 ${agent.name}`)}
      >
        <span className="relative isolate flex size-(--ui-control-inline) shrink-0 items-center justify-center rounded-sm bg-(--bg-primary) text-(--tone) [--tone:var(--accent-blue)]">
          {running ? <StepOrbit /> : null}
          <BotGlyph shape={subAgentShape(agent.name)} size={12} className="relative" aria-hidden="true" />
        </span>
        <span className="max-w-[38%] shrink-0 truncate font-medium text-text-bright">{agent.name}</span>
        <span className="min-w-0 flex-1 truncate text-text-secondary" data-fleet-doing="">
          {running ? <ShimmerText className="tl-agent-shimmer" text={liveStatus} /> : liveStatus}
        </span>
        {elapsed ? (
          <span className="shrink-0 text-fs-2xs text-text-muted">{elapsed}</span>
        ) : null}
        <ArrowUpRight size={12} className="shrink-0 text-text-muted" aria-hidden="true" />
      </button>
      {canCancel ? (
        <HoverTip label={cancelling ? text("Cancelling…", "正在取消…") : text("Cancel sub-agent", "取消子 Agent")}>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            disabled={cancelling}
            onClick={handleCancel}
            aria-label={cancelling
              ? text(`Cancelling ${agent.name}`, `正在取消 ${agent.name}`)
              : text(`Cancel ${agent.name}`, `取消 ${agent.name}`)}
          >
            <Square size={12} aria-hidden="true" />
          </Button>
        </HoverTip>
      ) : null}
    </div>
  );
}

export function SubAgentFleetStrip({ sessionId }: { sessionId: string | null }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(true);
  const order = useSessionStore((state) => (sessionId ? state.messageOrder[sessionId] : undefined));
  const rows = useSessionStore((state) => (sessionId ? state.rowsByView[sessionId] : undefined));

  const agents = useMemo(
    () => (sessionId ? collectActiveSubAgents(order, rows, sessionId) : []),
    [order, rows, sessionId],
  );

  // Completely invisible (0 DOM height) whenever no sub-agents are running.
  if (!sessionId || agents.length === 0) return null;

  const countLabel = agents.length === 1
    ? text("1 active sub-agent", "1 个运行中的子 Agent")
    : text(`${agents.length} active sub-agents`, `${agents.length} 个运行中的子 Agent`);
  const summaryNames = agents.map((a) => a.name).join(", ");

  return (
    <section
      className="mb-1.5 w-full min-w-0 overflow-hidden rounded-xl border border-(--border) bg-(--bg-primary) text-text-primary shadow-sm"
      role="region"
      aria-label={text("Active sub-agents", "运行中的子 Agent")}
      data-subagent-fleet=""
      data-active-count={agents.length}
    >
      <button
        type="button"
        className="flex w-full min-w-0 cursor-pointer items-center gap-2 border-0 bg-transparent px-2.5 py-1.5 font-sans text-fs-xs text-text-primary hover:bg-(--bg-hover) focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-(--focus-ring)"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
      >
        <span className="relative isolate flex size-(--ui-control-inline) shrink-0 items-center justify-center rounded-sm bg-(--bg-primary) text-(--tone) [--tone:var(--accent-blue)]">
          <StepOrbit />
          <BotGlyph shape={subAgentShape(agents[0].name)} size={12} className="relative" aria-hidden="true" />
        </span>
        <span className="shrink-0 font-medium text-text-bright">
          <MorphLabel text={countLabel} />
        </span>
        <Badge variant="secondary" aria-hidden="true">
          {agents.length}
        </Badge>
        {!open ? (
          <span className="min-w-0 flex-1 truncate text-left text-text-muted">{summaryNames}</span>
        ) : (
          <span className="flex-1" />
        )}
        <ChevronRight
          size={14}
          className={cn("op-disclosure-chev shrink-0 text-text-muted", open && "rotate-90")}
          aria-hidden="true"
        />
      </button>
      <MotionDrawer open={open} slidePx={4} scaleFrom={0.995}>
        <div className="flex flex-col border-t border-(--border-light)">
          {agents.map((agent) => (
            <FleetAgentRow key={agent.key} agent={agent} sessionId={sessionId} />
          ))}
        </div>
      </MotionDrawer>
    </section>
  );
}
