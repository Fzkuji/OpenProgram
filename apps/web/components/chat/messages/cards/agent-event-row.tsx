"use client";

/**
 * One-line rows for what agents pass to each other (styles in
 * agent-event-row.css). A background-agent notice draws one row per
 * finished agent ("Scout 已完成，结果交回主 agent", "分支「X」回复了"),
 * a message delivered to a branch draws one row there ("主对话发来消息"),
 * and so does a message or reply another conversation's agent sent, and
 * one that was given back because it could not be delivered.
 * None is something the user typed, so none is a user bubble.
 * Opening a row shows the reply, the task, or the message it carried; a
 * find match inside a closed row opens it.
 */
import { useEffect, useState } from "react";
import { ArrowUpRight, ChevronRight } from "lucide-react";

import type { ChatMsg, NoticeItem } from "@/lib/session-store";
import { SolarIcon, type SolarIconName } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { hasPrimaryModifier } from "@/lib/shortcut-keys";
import { cn } from "@/lib/utils";
import {
  MAIN_CONVERSATION,
  noticeDetail,
  type Receipt,
} from "@/lib/chat/transcript/agent-notices";
import { onFindReveal } from "@/lib/chat/transcript/conversation-find";
import { openSessionAtBranch } from "@/lib/runtime-bridge/session/conversations";

import { renderMarkdown, useMarkdownReady } from "../bubbles/markdown";
import { useRowSessionId } from "../list/transcript-view-scope";
import { ConversationOpenTip } from "./conversation-open-tip";

interface PeerJumpTarget {
  sessionId: string;
  headId?: string;
}

function parsePeerTarget(
  address: string | undefined,
  currentSessionId: string | null | undefined,
): PeerJumpTarget | null {
  if (!address || !currentSessionId) return null;
  const [rawSid, rawHead] = address.split(":");
  const targetSid = (rawSid || "").trim();
  if (!targetSid || targetSid === currentSessionId) return null;
  const head = (rawHead || "").trim();
  return {
    sessionId: targetSid,
    headId: head && head !== "?" ? head : undefined,
  };
}

const STOPPED_REASONS = new Set([
  "user",
  "timeout",
  "spend cap",
  "idle limit",
  "cost limit",
  "token limit",
]);

function AgentEventRow({
  msgId,
  findId,
  icon,
  label,
  detail,
  failed = false,
  tone,
  jumpTarget = null,
  currentSessionId,
}: {
  msgId: string;
  /** The stored message this row is part of, as find names it. */
  findId: string;
  icon: SolarIconName;
  label: string;
  detail: string;
  failed?: boolean;
  tone?: "warn" | "muted";
  jumpTarget?: PeerJumpTarget | null;
  currentSessionId?: string | null;
}) {
  useMarkdownReady();
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  useEffect(() => (detail ? onFindReveal(findId, () => setOpen(true)) : undefined), [findId, detail]);
  const head = (
    <>
      <SolarIcon name={icon} size={14} motionPreset="none" />
      <span className="agent-event-label">{label}</span>
    </>
  );
  return (
    <div
      className="message agent-event"
      data-msg-id={msgId}
      data-failed={failed ? "1" : "0"}
      data-tone={tone}
    >
      <div className="agent-event-bar">
        {detail ? (
          <button
            type="button"
            className="agent-event-head"
            aria-expanded={open}
            onClick={() => setOpen(!open)}
          >
            {head}
            <ChevronRight
              size={14}
              className={cn("op-disclosure-chev shrink-0", open && "rotate-90")}
              aria-hidden="true"
            />
          </button>
        ) : (
          <div className="agent-event-head">{head}</div>
        )}
        {jumpTarget ? (
          <HoverTip label={<ConversationOpenTip title={text("Open conversation", "打开对话")} />}>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              className="agent-event-jump text-text-muted hover:text-text-primary"
              aria-label={text("Open conversation", "打开对话")}
              onClick={(e) => {
                e.stopPropagation();
                void openSessionAtBranch(jumpTarget.sessionId, jumpTarget.headId, {
                  currentSessionId,
                  split: hasPrimaryModifier(e),
                });
              }}
            >
              <ArrowUpRight size={12} aria-hidden="true" />
            </Button>
          </HoverTip>
        ) : null}
      </div>
      {detail ? (
        <MotionDrawer open={open}>
          <div
            className="agent-event-detail chat-text"
            dangerouslySetInnerHTML={{ __html: renderMarkdown(detail) }}
          />
        </MotionDrawer>
      ) : null}
    </div>
  );
}

function shortAddress(address: string): string {
  const [sid, head] = address.split(":");
  return head && head !== "?" ? `${sid.slice(0, 8)}:${head.slice(0, 8)}` : sid.slice(0, 17);
}

export function AgentNoticeRows({ msg, items }: { msg: ChatMsg; items: NoticeItem[] }) {
  const { text } = useTranslation();
  const sessionId = useRowSessionId();
  return (
    <>
      {items.map((item, i) => {
        const name = item.name || (item.kind === "report" || item.kind === "stalled" ? "" : shortAddress(item.address));
        const elsewhere = !!sessionId && !!item.address && item.address.split(":")[0] !== sessionId;
        const stopped = item.status === "stopped" || (!!item.reason && STOPPED_REASONS.has(item.reason));
        let label: string;
        let icon: SolarIconName;
        let tone: "warn" | "muted" | undefined;
        if (stopped) {
          const subjectEn = !name
            ? "A sub-agent"
            : item.kind === "reply" && !elsewhere
              ? `Branch “${name}”`
              : `“${name}”`;
          const subjectZh = !name
            ? "子 Agent"
            : item.kind === "reply" && !elsewhere
              ? `分支「${name}」`
              : `「${name}」`;
          switch (item.reason) {
            case "timeout":
              icon = "clock-circle";
              tone = "warn";
              label = text(`${subjectEn} stopped (time limit)`, `${subjectZh}因超时停止`);
              break;
            case "spend cap":
            case "cost limit":
              icon = "stop";
              tone = "warn";
              label = text(`${subjectEn} stopped (spend cap)`, `${subjectZh}因达到花费上限停止`);
              break;
            case "token limit":
              icon = "stop";
              tone = "warn";
              label = text(`${subjectEn} stopped (token limit)`, `${subjectZh}因达到 Token 上限停止`);
              break;
            case "idle limit":
              icon = "clock-circle";
              tone = "warn";
              label = text(`${subjectEn} stopped (idle limit)`, `${subjectZh}因空闲过久停止`);
              break;
            case "user":
            default:
              icon = "stop";
              tone = "muted";
              label = text(`${subjectEn} was stopped`, `${subjectZh}已停止`);
              break;
          }
        } else if (item.kind === "report") {
          icon = item.failed ? "danger-triangle" : "ghost";
          const who = name || text("A sub-agent", "子 Agent");
          label = item.failed
            ? text(`${who} failed; the error went back to the Agent`, `${who} 失败了，错误交回主 Agent`)
            : text(`${who} finished; its report went back to the Agent`, `${who} 已完成，结果交回主 Agent`);
        } else if (item.kind === "reply") {
          icon = item.failed ? "danger-triangle" : "chat-round-dots";
          // An address in another conversation is that conversation's agent, not a branch here.
          if (elsewhere) {
            label = item.failed
              ? text(`“${name}” failed to reply`, `「${name}」回复失败`)
              : text(`“${name}” replied`, `「${name}」回复了`);
          } else {
            label = item.failed
              ? text(`Branch “${name}” failed to reply`, `分支「${name}」回复失败`)
              : text(`Branch “${name}” replied`, `分支「${name}」回复了`);
          }
        } else if (item.kind === "returned") {
          icon = "danger-triangle";
          label = text(item.message ?? item.line, item.message_zh ?? item.message ?? item.line);
        } else if (item.kind === "stalled") {
          icon = "danger-triangle";
          tone = "warn";
          const who = name || text("A sub-agent", "子 Agent");
          label = text(`${who} has stalled; it is still running`, `${who} 停滞了，仍在运行`);
        } else {
          icon = "check-circle";
          label = elsewhere
            ? text(`“${name}” is idle`, `「${name}」空闲了`)
            : text(`Branch “${name}” is idle`, `分支「${name}」空闲了`);
        }
        return (
          <AgentEventRow
            key={`${msg.id}:${i}`}
            msgId={i === 0 ? msg.id : `${msg.id}:${i}`}
            findId={msg.id}
            icon={icon}
            label={label}
            detail={noticeDetail(msg.content || "", items, i)}
            failed={item.failed}
            tone={tone}
            jumpTarget={elsewhere ? parsePeerTarget(item.address, sessionId) : null}
            currentSessionId={sessionId}
          />
        );
      })}
    </>
  );
}

export function ReceivedMessageRow({
  msg,
  receipt,
  steered = false,
  sessionIdOverride,
}: {
  msg: ChatMsg;
  receipt: Receipt;
  steered?: boolean;
  sessionIdOverride?: string;
}) {
  const { text } = useTranslation();
  const sessionId = useRowSessionId(sessionIdOverride);
  const isSteer = Boolean(steered || msg.steering);
  const task = receipt.kind === "task";
  let label: string;
  let icon: SolarIconName;
  if (isSteer) {
    icon = "forward";
    if (receipt.from === MAIN_CONVERSATION) {
      label = text("Steered by the main conversation", "主对话中途引导");
    } else if (receipt.from) {
      label = text(`Steered by “${receipt.from}”`, `「${receipt.from}」中途引导`);
    } else {
      label = text("Steered by another Agent", "其他 Agent 中途引导");
    }
  } else if (receipt.kind === "reply") {
    icon = "chat-round-dots";
    label = receipt.from
      ? text(`“${receipt.from}” replied`, `「${receipt.from}」回复了`)
      : text("Received a reply", "收到回复");
  } else if (receipt.from === MAIN_CONVERSATION) {
    icon = task ? "checklist" : "plain-2";
    label = task
      ? text("Task from the main conversation", "主对话派来任务")
      : text("Message from the main conversation", "主对话发来消息");
  } else if (receipt.from) {
    icon = task ? "checklist" : "plain-2";
    label = task
      ? text(`Task from “${receipt.from}”`, `「${receipt.from}」派来任务`)
      : text(`Message from “${receipt.from}”`, `「${receipt.from}」发来消息`);
  } else {
    icon = task ? "checklist" : "plain-2";
    label = task ? text("Received a task", "收到任务") : text("Received a message", "收到消息");
  }
  return (
    <AgentEventRow
      msgId={msg.id}
      findId={msg.id}
      icon={icon}
      label={label}
      detail={receipt.body.trim()}
      jumpTarget={parsePeerTarget(receipt.address, sessionId)}
      currentSessionId={sessionId}
    />
  );
}
