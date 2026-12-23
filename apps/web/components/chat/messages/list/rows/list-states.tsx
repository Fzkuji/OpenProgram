"use client";

/** The list's non-message states: the pending-reply indicator, the
 *  loading skeleton. */
import { MachineIcon, useMachineName } from "@/components/machines/machine-icon";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import { LOCAL_ID, findMachine, useMachines } from "@/lib/machines/store";
import { useSessionStore } from "@/lib/session-store";
import { OperationDivider, ThinkingStatus } from "../../execution/thinking-status";
import { useLayoutEffect, useState } from "react";
import { notePendingIndicator } from "@/lib/session-store/messages/message-arrivals";
import { MessageTimestamp } from "../../bubbles/message-actions";

/** Pin `#chatArea` to the bottom as `#chatMessages` grows, unless the
 *  user has scrolled up. Observes the container rather than threading a
 *  dependency through, so both new bubbles and streamed text deltas
 *  keep the viewport at the bottom.
 *
 *  Also runs KaTeX over freshly-streamed bubbles. ``renderMd`` only
 *  parses markdown-it; it leaves ``\[ ... \]`` / ``$$...$$`` deltas
 *  raw, marked with a ``.md-rendered`` span. The legacy
 *  ``renderMathInChat`` (called by ``scrollToBottom`` in the legacy
 *  path) is what actually swaps math delimiters for KaTeX HTML. The
 *  React message-list never calls ``scrollToBottom`` so streaming
 *  bubbles stayed unrendered until something else (the next send,
 *  page refresh, ...) triggered the legacy hook. Fire it on every
 *  container resize so React-side updates show math live.
 *
 *  ``newTurnSeed`` (the final message ID; unchanged by older pages) marks a new turn.
 *  Following it is conditional: a reader parked at the bottom is carried
 *  along, a reader who scrolled up to re-read something keeps their
 *  place. Their own send always follows — that is an explicit gesture,
 *  not something arriving at them.
 */
/** Breathing "<Agent> is thinking…" indicator shown between a user
 *  msg and the (yet-to-arrive) assistant reply (or an assistant
 *  bubble that exists but is still empty).
 *
 *  Once the bubble has ANY content (text, thinking, tool, runtime
 *  child), that bubble's own streaming UI takes over and this is
 *  hidden by ``MessageList``.
 */
export function PendingReplyIndicator({ timestamp }: { timestamp?: number }) {
  const [fallbackTimestamp] = useState(() => Date.now());
  // The reply row that takes this place goes on with the appear animation
  // from where this one is (message-arrivals.ts), instead of starting over.
  useLayoutEffect(() => {
    notePendingIndicator(true);
    return () => notePendingIndicator(false);
  }, []);
  return (
    <div className="message assistant pending-standalone">
      <div
        className="pending-body"
        /* Short, discrete turn status ("thinking…") — the one thing in
           the transcript worth announcing. Streaming token deltas are
           deliberately left silent (see assistant-bubble). */
        role="status"
        aria-live="polite"
      >
        <ThinkingStatus />
        <MessageTimestamp timestamp={timestamp ?? fallbackTimestamp} />
      </div>
      {/* The reply that takes this place is drawn with its action row from
          its first frame; the same row holds the place here, unseen, so the
          swap moves nothing. */}
      <div className="message-actions-footer" aria-hidden="true">
        <div className="message-actions">
          <MessageTimestamp timestamp={timestamp ?? fallbackTimestamp} />
        </div>
      </div>
    </div>
  );
}

/** The running operation that is not a reply, named in the indicator's
 *  place: "Compacting context…" while /compact runs or a turn compacts.
 *  It comes from the branch's running task, so a reload shows it again;
 *  the composer's Stop stops it. */
export function OperationStatusIndicator({ label }: { label: string; timestamp?: number }) {
  return (
    <div className="message compaction-row" data-operation-status>
      <OperationDivider label={label} />
    </div>
  );
}

/** Stands in for a conversation whose messages are on their way: what is being
 *  waited for, and the line of it the list already has, over a claude.ai-style
 *  skeleton (a user bubble, then shorter and shorter bars). The words come in
 *  after a moment (transcript.css), so a quick read shows none. */
export function TranscriptSkeleton({ sessionId }: { sessionId: string | null }) {
  return (
    <div className="transcript-skeleton">
      {sessionId ? <TranscriptOnItsWay sessionId={sessionId} /> : null}
      <SkeletonBlocks />
    </div>
  );
}

/** In the place of a transcript that cannot be shown: the conversation is from
 *  an earlier version and stays in the form that version wrote. */
export function NotConverted({ reason }: { reason: string }) {
  const { text } = useTranslation();
  return (
    <div className="transcript-on-its-way" role="status">
      <span>{text(
        "This conversation is from an earlier version and could not be brought into the present form. Its files are kept unchanged.",
        "这条对话来自早期版本，无法转换为现在的格式，原文件保持不变。",
      )}</span>
      <p>{text(`Reason: ${reason}`, `原因：${reason}`)}</p>
    </div>
  );
}

function TranscriptOnItsWay({ sessionId }: { sessionId: string }) {
  const { text } = useTranslation();
  const nameOf = useMachineName();
  const preview = useSessionStore((s) => s.conversations[sessionId]?.preview?.trim());
  const machineId = useSessionStore((s) => s.conversations[sessionId]?.machine_id) || LOCAL_ID;
  const failed = useSessionStore((s) => ["error", "disconnected"].includes(s.transcriptReadStatus[sessionId] ?? ""));
  const machine = useMachines((s) => findMachine(s.items, machineId));
  const from = machineId === LOCAL_ID ? "" : nameOf(machine, machineId);
  return (
    <div className="transcript-on-its-way" role="status">
      <span>
        {from ? <MachineIcon machine={machine} /> : null}
        {failed
          ? from ? text(`${from} has not answered. Trying again…`, `${from} 还没有回应，正在重试…`)
            : text("The messages have not arrived. Trying again…", "消息还没有读到，正在重试…")
          : from ? text(`Loading messages from ${from}…`, `正在从 ${from} 读取消息…`)
            : text("Loading messages…", "正在读取消息…")}
        <Spinner className="size-3" />
      </span>
      {preview ? <p>{preview}</p> : null}
    </div>
  );
}

function SkeletonBlocks() {
  return (
    <div className="skeleton-blocks" aria-hidden="true">
      <div className="skeleton-bubble" />
      <div className="skeleton-bar" style={{ width: "88%" }} />
      <div className="skeleton-bar" style={{ width: "95%" }} />
      <div className="skeleton-bar" style={{ width: "72%" }} />
      <div className="skeleton-bar" style={{ width: "90%" }} />
      <div className="skeleton-bar" style={{ width: "58%" }} />
      <div className="skeleton-bar" style={{ width: "34%" }} />
    </div>
  );
}
