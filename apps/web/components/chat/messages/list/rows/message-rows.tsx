"use client";

/** One transcript row: picks the bubble, card or event a message renders
 *  as, with the recyclable wrapper the virtualized list mounts. */
import { BotViewContext, TranscriptScopeContext, type TranscriptScope } from "../transcript-view-scope";
import { lazy, memo, Suspense, useContext, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { BotMessage } from "../../bubbles/bot-message";
import { selectRow, useSessionStore, type ChatMsg } from "@/lib/session-store";
import { appearProgress } from "@/lib/session-store/messages/message-arrivals";
import { holdViewBelow } from "@/lib/chat/history/history-viewport";
import { ROW_ESTIMATE_PX, getRowHeight, setRowHeight } from "@/lib/chat/history/message-window";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { onViewportMotionChange, viewportMoving } from "@/lib/tabs/canvas/rail-motion";
import { AgentNoticeRows, ReceivedMessageRow } from "../../cards/agent-event-row";
import { AssistantBubble } from "../../bubbles/assistant-bubble";
import { AttachCard } from "../../cards/attach-card";
import { PromptTurn } from "../../cards/sub-agent-prompt";
import { SubAgentStrip } from "../../execution/execution-strip";
import { StepExpansionScope } from "../../execution/step-expansion";
import { isAgentLive } from "@/lib/chat/transcript/model/row-status";
import { RuntimeBlock } from "../../runtime/runtime-block";
import { SpawnedFromCard } from "../../cards/spawned-from-card";
import { UserBubble } from "../../bubbles/user-bubble";
import { MessageTimestamp } from "../../bubbles/message-actions";
import { readReceipt, type Receipt } from "@/lib/chat/transcript/agent-notices";
import type { RowKind } from "@/lib/chat/transcript/model/wire-types.generated";
import { takenOf, useCompare } from "@/lib/chat/compare/compare-state";
import { comparisonShown } from "@/lib/chat/compare/shown";
import { SystemEventRow, CompactionCard } from "./system-event-rows";

const ComparisonColumns = lazy(() => import("../../../compare/comparison-columns").then((m) => ({ default: m.ComparisonColumns })));

/** A row mounted this soon after its message arrived still plays msgAppear. */
const APPEAR_WINDOW_MS = 1000;

interface ObservedRow {
  el: HTMLElement;
  chatKey: string;
  id: string;
  onMeasured: () => void;
  measured: number;
}

// Single shared ResizeObserver + motion-settle batcher across all mounted
// RecyclableRow slots. Avoids per-row synchronous `el.offsetHeight` forced
// layouts during tab-switch mount bursts and batches post-drag height reads
// cleanly after paint when Blink's layout tree is already clean.
const observedRows = new Map<Element, ObservedRow>();
const dirtyRows = new Set<ObservedRow>();
let sharedRowObserver: ResizeObserver | null = null;
let rowMotionSubscribed = false;
let cancelRowMotionFlush: (() => void) | null = null;

const moving = () => viewportMoving();

function recordRowHeight(
  row: ObservedRow,
  next: number,
  anchorBelow: boolean,
  notified: Set<() => void>,
): void {
  if (anchorBelow && next > 0 && row.measured > 0 && next !== row.measured) {
    holdViewBelow(row.el, next - row.measured);
  }
  if (next > 0) row.measured = next;
  if (next > 0 && setRowHeight(row.chatKey, row.id, next) === "first") {
    notified.add(row.onMeasured);
  }
}

function flushDirtyRows(): void {
  cancelRowMotionFlush = null;
  if (moving() || dirtyRows.size === 0) return;
  const rows = [...dirtyRows];
  dirtyRows.clear();
  // Read all dirty heights before any cache/React notification writes.
  const updates: Array<[ObservedRow, number]> = [];
  for (const row of rows) {
    if (!row.el.isConnected) continue;
    const h = row.el.offsetHeight;
    if (h > 0) updates.push([row, h]);
  }
  const notified = new Set<() => void>();
  for (const [row, h] of updates) {
    recordRowHeight(row, h, false, notified);
  }
  for (const fn of notified) fn();
}

function ensureRowMotionListeners(): void {
  if (rowMotionSubscribed) return;
  rowMotionSubscribed = true;
  const onMotion = () => {
    if (moving()) {
      cancelRowMotionFlush?.();
      cancelRowMotionFlush = null;
      return;
    }
    if (dirtyRows.size === 0 || cancelRowMotionFlush) return;
    cancelRowMotionFlush = afterNextPaint(flushDirtyRows);
  };
  onViewportMotionChange(onMotion);
}

function getSharedRowObserver(): ResizeObserver | null {
  if (typeof ResizeObserver === "undefined") return null;
  if (sharedRowObserver) return sharedRowObserver;
  sharedRowObserver = new ResizeObserver((entries) => {
    // While a rail or canvas pane is moving, skip per-row height reads and
    // holdViewBelow (which reads getBoundingClientRect and mutates scrollTop,
    // fighting native overflow-anchor: auto under data-width-settling).
    if (moving()) {
      for (const entry of entries) {
        const row = observedRows.get(entry.target);
        if (row) dirtyRows.add(row);
      }
      return;
    }
    const updates: Array<[ObservedRow, number]> = [];
    for (const entry of entries) {
      const row = observedRows.get(entry.target);
      if (!row) continue;
      dirtyRows.delete(row);
      const borderBlock = entry.borderBoxSize?.[0]?.blockSize;
      const contentHeight = entry.contentRect?.height;
      const next = typeof borderBlock === "number"
        ? Math.round(borderBlock)
        : typeof contentHeight === "number" && contentHeight > 0
          ? Math.round(contentHeight)
          : row.el.offsetHeight;
      if (next > 0) updates.push([row, next]);
    }
    const notified = new Set<() => void>();
    for (const [row, next] of updates) {
      recordRowHeight(row, next, true, notified);
    }
    for (const fn of notified) fn();
  });
  return sharedRowObserver;
}

/** msgAppear, part of it already played by the indicator this row replaces. */
function appearStyle(played: number | null): CSSProperties | undefined {
  return played ? { "--appear-delay": `-${played}ms` } as CSSProperties : undefined;
}

/** msgAppear delay + cached intrinsic block-size fallback so an off-screen
 *  live slot skipped under `content-visibility: auto` never falls back to 0px
 *  before its first layout. */
function liveSlotStyle(
  played: number | null,
  cachedHeight: number | undefined,
): CSSProperties | undefined {
  const hasHeight = cachedHeight != null && cachedHeight > 0;
  if (!played && !hasHeight) return undefined;
  const style: CSSProperties & { "--appear-delay"?: string } = {};
  if (played) style["--appear-delay"] = `-${played}ms`;
  if (hasHeight) style.containIntrinsicBlockSize = `auto ${cachedHeight}px`;
  return style;
}

/** The receipt a delivered message shows. The server decided the row is
 *  one; a delivery written without its receipt line shows just the body. */
function receiptOf(msg: ChatMsg): Receipt {
  const content = msg.content || "";
  return readReceipt(content) ?? { kind: "message", from: "", address: "", body: content };
}

/** One branch per row kind the server sends, and per local row kind. */
function dispatch(kind: RowKind, msg: ChatMsg, scope: TranscriptScope): ReactNode {
  const sessionId = scope.sessionId ?? undefined;
  const viewKey = scope.viewKey ?? undefined;
  switch (kind) {
    case "silent":
      return null;
    case "user":
      if (!scope.embedded && msg.origin === "agent_delivery") {
        return <ReceivedMessageRow msg={msg} receipt={receiptOf(msg)} sessionIdOverride={sessionId} />;
      }
      return scope.embedded ? <PromptTurn msg={msg} /> : <UserBubble msg={msg} sessionIdOverride={sessionId} />;
    case "received_message":
      return scope.embedded ? <PromptTurn msg={msg} /> : <ReceivedMessageRow msg={msg} receipt={receiptOf(msg)} sessionIdOverride={sessionId} />;
    case "spawned_root":
      return scope.embedded ? <PromptTurn msg={msg} /> : (
        <>
          <SpawnedFromCard msg={msg} />
          {msg.origin === "agent_delivery" || readReceipt(msg.content || "") !== null
            ? <ReceivedMessageRow msg={msg} receipt={receiptOf(msg)} sessionIdOverride={sessionId} />
            : <UserBubble msg={msg} sessionIdOverride={sessionId} />}
        </>
      );
    case "agent_notice":
      return scope.embedded ? <PromptTurn msg={msg} /> : <AgentNoticeRows msg={msg} items={msg.notice ?? []} />;
    case "assistant":
      // A goal check whose verdict landed before the server's row did stays hidden too.
      if (msg.goalVerification) return null;
      return <AssistantBubble msg={msg} sessionIdOverride={sessionId} viewKey={viewKey} embedded={scope.embedded} />;
    case "function_run":
      // 手动函数运行（fn-form / /run）：RuntimeBlock 内部已统一为
      // 时间线组件（根行 + 递归子树，子节点逐层展开）。
      return (
        <div className="runtime-card-host">
          <RuntimeBlock msg={msg} sessionIdOverride={sessionId} />
        </div>
      );
    case "sub_agent_step":
      // A sub-agent of this conversation draws as a step wherever it was
      // started from; only a reference to something else keeps the card.
      return (
        <div className="message assistant" data-msg-id={msg.id}>
          <div className="chat-stream-body">
            <StepExpansionScope view={viewKey} row={msg.id}>
              <SubAgentStrip cards={[msg]} streaming={isAgentLive(msg.attach?.status)} expansionId="subagents" />
            </StepExpansionScope>
          </div>
        </div>
      );
    case "external_reference":
      return (
        <div className="attach-row" data-msg-id={msg.id}>
          <AttachCard msg={msg} />
        </div>
      );
    case "compaction_card":
      return <CompactionCard msg={msg} />;
    case "system_event":
      return <SystemEventRow msg={msg} />;
    case "system_text":
      return (
        <div className="message system" data-msg-id={msg.id}>
          {msg.content}
          <div className="message-actions-footer">
            <div className="message-actions">
              <MessageTimestamp timestamp={msg.timestamp} />
            </div>
          </div>
        </div>
      );
  }
  const unknown: never = kind;
  return unknown;
}

/** A reply drawn as a column of the comparison above it is not drawn again under it. */
function useDrawnAsColumn(msg: ChatMsg | undefined, scope: TranscriptScope): boolean {
  const isReply = !scope.embedded && msg?.rowKind === "assistant";
  // One that a restart cut off and a new turn continues belongs to the message of its first part.
  const begun = useSessionStore(selectRow(scope.viewKey, isReply ? msg.continues?.[0] : null));
  const asked = useSessionStore(selectRow(scope.viewKey, isReply ? (begun ?? msg).calledBy : null));
  const chosen = useCompare((s) => (asked?.compare ? s.shown[asked.id] : undefined));
  const taken = useCompare((s) => (asked?.compare ? takenOf(s, asked.compare) : undefined));
  return useSessionStore((s) => Boolean(asked?.compare && scope.viewKey
    && comparisonShown(s, scope.viewKey, asked, taken, chosen)));
}

/** The scope a row is drawn in: its row list's, or for a row drawn on its
 *  own, the conversation it was given. */
function useScope(sessionIdOverride?: string): TranscriptScope {
  const listed = useContext(TranscriptScopeContext);
  const focused = useSessionStore((s) => s.currentSessionId);
  if (listed) return listed;
  const sessionId = sessionIdOverride ?? focused;
  return { sessionId, viewKey: sessionId, embedded: false };
}

export const MessageRow = memo(function MessageRow({
  id,
  sessionIdOverride,
}: {
  id: string;
  sessionIdOverride?: string;
}) {
  const scope = useScope(sessionIdOverride);
  // Not for every word of a reply being written: what draws the text
  // follows it (useOpenText, BotMessage).
  const msg = useSessionStore(selectRow(scope.viewKey, id));
  // A reply a restart cut off is drawn by the reply that continues it.
  const continued = useSessionStore((s) => !!selectRow(scope.viewKey, msg?.continuedBy)(s));
  const bot = useContext(BotViewContext) !== null;
  const asColumn = useDrawnAsColumn(msg, scope);
  if (!msg || continued || msg.steeringReplyId || asColumn) return null;
  return (
    <TranscriptScopeContext.Provider value={scope}>
      {bot ? <BotMessage msg={msg} sessionIdOverride={scope.sessionId ?? undefined} /> : dispatch(msg.rowKind, msg, scope)}
      {msg.compare && !scope.embedded && scope.sessionId ? (
        <Suspense fallback={null}><ComparisonColumns msg={msg} sessionId={scope.sessionId} /></Suspense>
      ) : null}
    </TranscriptScopeContext.Provider>
  );
});

/** A row outside the recycling window (short transcripts). Like a slot, it
 *  plays msgAppear only when its message has just arrived. */
export const PlainRow = memo(function PlainRow({
  id,
  sessionIdOverride,
}: {
  id: string;
  sessionIdOverride?: string;
}) {
  const [played] = useState(() => appearProgress(id, APPEAR_WINDOW_MS));
  const appear = played !== null;
  return (
    <div className="msg-row" data-appear={appear ? "" : undefined}
      style={{ display: "contents", ...appearStyle(played) }}>
      <MessageRow id={id} sessionIdOverride={sessionIdOverride} />
    </div>
  );
});

export const RecyclableRow = memo(function RecyclableRow({
  id,
  chatKey,
  live,
  onMeasured,
  sessionIdOverride,
}: {
  id: string;
  chatKey: string;
  live: boolean;
  onMeasured: () => void;
  sessionIdOverride?: string;
}) {
  const slotRef = useRef<HTMLDivElement>(null);
  // Only a message that just arrived plays msgAppear; the same row mounted
  // again (a split, the shell coming back into view) shows as it is.
  const [played] = useState(() => appearProgress(id, APPEAR_WINDOW_MS));
  const appear = played !== null;
  // Read as the window lets the row go, so it names `live`: the compiler
  // keeps a value for as long as what it reads is unchanged, and read by
  // id alone it kept the height of the row's first draw (most often none),
  // so placeholders stood at 200 px while the window placed rows by their
  // measured heights and took rows in view for rows past the end.
  // A row the window does not draw (off screen, or still to come while its
  // conversation opens) holds its place at its measured height.
  const heldHeight = live ? null : getRowHeight(chatKey, id) ?? ROW_ESTIMATE_PX;
  const liveCachedHeight = live ? getRowHeight(chatKey, id) : undefined;
  useLayoutEffect(() => {
    const el = slotRef.current;
    if (!el) return;
    if (!live) {
      el.dataset.seen = "1";
      return;
    }
    ensureRowMotionListeners();
    const row: ObservedRow = { el, chatKey, id, onMeasured, measured: 0 };
    observedRows.set(el, row);
    const ro = getSharedRowObserver();
    if (ro) {
      ro.observe(el, { box: "border-box" });
    } else {
      dirtyRows.add(row);
      if (!moving() && !cancelRowMotionFlush) {
        cancelRowMotionFlush = afterNextPaint(flushDirtyRows);
      }
    }
    return () => {
      observedRows.delete(el);
      dirtyRows.delete(row);
      ro?.unobserve(el);
      if (observedRows.size === 0) {
        cancelRowMotionFlush?.();
        cancelRowMotionFlush = null;
        sharedRowObserver?.disconnect();
        sharedRowObserver = null;
      }
    };
  }, [live, id, chatKey, onMeasured]);
  return (
    <div
      ref={slotRef}
      data-msg-slot={id}
      data-appear={appear ? "" : undefined}
      data-held={live ? undefined : ""}
      className="msg-slot"
      style={heldHeight != null ? { height: heldHeight } : liveSlotStyle(played, liveCachedHeight)}
    >
      {live ? (
        <div style={{ display: "contents" }}>
          <MessageRow id={id} sessionIdOverride={sessionIdOverride} />
        </div>
      ) : null}
    </div>
  );
});
