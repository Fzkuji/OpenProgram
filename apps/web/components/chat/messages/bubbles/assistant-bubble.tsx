"use client";

/**
 * Assistant message bubble — React port of the legacy
 * `.message.assistant` + `.chat-stream-body` scaffold.
 *
 * Execution details share one timeline across streaming and history.
 * While the turn is still streaming with
 * nothing rendered yet, a typing indicator stands in.
 */
import { RewindErrorActions } from "../../rewind/rewind-error-actions";
import { isLastPrompt } from "@/lib/chat/rewind/rewind-logic";
import { lazy, memo, Suspense, useMemo, useState, type ComponentProps } from "react";
import { shallow } from "zustand/shallow";
import { useShallow } from "zustand/react/shallow";
import { ChevronDown, CircleAlert, Square } from "lucide-react";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { cn } from "@/lib/utils";

import {
  selectRow,
  selectViewRows,
  useSessionStore,
  type AssistantBlock,
  type ChatMsg,
} from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { useMachineNames } from "@/lib/machines/store";

import { AttachCard } from "../cards/attach-card";
import { RetryStep, RetryStrip, RetryTag } from "../execution/retry-status";
import { CredentialNotices } from "../execution/credential-notice";
import { ModelSwitchNotice } from "../execution/model-switch-notice";
import { BackgroundExitStep } from "../execution/background-exit-step";
import {
  ExecutionStrip,
  FunctionStep,
  PreparingStep,
  ProviderSearchStep,
  RestartStep,
  SubAgentStep,
  SubAgentStrip,
  StepRow,
  ThinkingStep,
  preparingStripLabel,
} from "../execution/execution-strip";
import {
  filterUnreconciledPreparing,
  useToolPreparing,
  type ToolPreparingEntry,
} from "@/lib/chat/tool-preparing";
import { StepExpansionScope, useOpenText } from "../execution/step-expansion";
import type { TNode } from "../execution/tree-types";
import { MessageActions, MessageTimestamp } from "./message-actions";
import { useMarkdownReady } from "./markdown";
import { MarkdownText } from "./markdown-text";
import { TurnFilesChips } from "../turn-files/turn-files-chips";
import { livePhrase, summarizeToolGroup } from "../execution/tool-group-summary";
import { TaskBlock } from "../execution/task-block";
import { drawnState, lastTaskPart, layoutReply, type WorkItem } from "@/lib/chat/transcript/task-blocks";
import { useRowTasks } from "@/lib/chat/transcript/use-row-tasks";
import { shouldRenderTurnFiles } from "../turn-files/turn-files-presentation";
import { savedRoutines } from "@/lib/routines/saved-routines";
import { AssistantFileCards, sentFilePath } from "../attachments/assistant-file-cards";
import { ProseFileLinks } from "./prose-file-links";
import { parseAttachments } from "@/lib/chat/transcript/message-attachments";
import { ThinkingStatus } from "../execution/thinking-status";
import { isEmptyStreamingAssistant, operationStatusText } from "@/lib/chat/run/run-operation";
import { goesOnFrom, UserBubble } from "./user-bubble";
import * as agentEventRowModule from "../cards/agent-event-row";
import * as agentNoticesModule from "@/lib/chat/transcript/agent-notices";
import { PendingSteers } from "./pending-steers";
import { CitationSources } from "./web-sources";
import { isProviderSearch } from "@/lib/chat/transcript/web-sources";
import { blockIds, ownedChildren, spawnFacts } from "@/lib/chat/transcript/owned-children";
import { waitWords } from "@/lib/chat/transcript/model/call-state";
import { isAgentRunning, isLive, isSettled, isStopped } from "@/lib/chat/transcript/model/row-status";
import { isRawToolSchemaError } from "@/lib/chat/transcript/tool-schema-error";
import { continuedRows, fallbackBlocks as flatBlocks, joinedReply } from "@/lib/chat/transcript/restart-continuation";
import { useSimpleView } from "@/lib/interface-view/store";
import { UNSAID_FAILURE } from "@/lib/net/ws/wire.generated";
import { useRowSessionId } from "../list/transcript-view-scope";

const QuotaErrorCard = lazy(() => import("./quota-reply-card").then((m) => ({ default: m.QuotaErrorCard })));
const RoutineCard = lazy(() => import("@/components/routines/routine-card").then((m) => ({ default: m.RoutineCard })));
const LimitContinuation = lazy(() => import("./limit-continuation").then((m) => ({ default: m.LimitContinuation })));

function SteeringInput({block, sessionId, viewKey}: {block: AssistantBlock; sessionId?: string; viewKey?: string}) {
  const user = useSessionStore(selectRow(viewKey, block.message_id));
  const rawText = user?.content ?? block.text ?? "";
  const parseReceipt = "readReceipt" in agentNoticesModule ? agentNoticesModule.readReceipt : undefined;
  const AgentSteerRow = "ReceivedMessageRow" in agentEventRowModule ? agentEventRowModule.ReceivedMessageRow : undefined;
  const receipt = parseReceipt ? parseReceipt(rawText) : null;
  const isAgentSteer =
    user?.origin === "agent_delivery" ||
    (block as { origin?: string }).origin === "agent_delivery" ||
    receipt !== null;
  const message: ChatMsg = user ?? {
    id: block.message_id || `steer:${block.id || block.index || 0}`,
    role: "user",
    rowKind: isAgentSteer ? "received_message" : "user",
    origin: isAgentSteer ? "agent_delivery" : "person",
    content: rawText,
    steering: true,
    status: "done",
    timestamp: block.timestamp,
  };
  if (isAgentSteer && AgentSteerRow) {
    const effectiveReceipt: agentNoticesModule.Receipt = receipt ?? {
      kind: "message",
      from: "",
      address: "",
      body: rawText,
    };
    return (
      <div className="steering-input steering-agent-input">
        <AgentSteerRow msg={message} receipt={effectiveReceipt} steered sessionIdOverride={sessionId} />
      </div>
    );
  }
  return <div className="steering-input"><UserBubble msg={message} sessionIdOverride={sessionId}/></div>;
}

/** Older agent calls can lack an ordered tool block. They still use the
 * same execution rows as current chat, never a second runtime-card renderer. */
function LegacyRuntimeTrace({ children: calls, sessionId }: { children: ChatMsg[]; sessionId?: string }) {
  const { text } = useTranslation();
  const plain = useSimpleView();
  const blocks: AssistantBlock[] = calls.map((call) => ({
    type: "tool", tool: call.function || "call", tool_call_id: call.id,
    result: call.content || undefined,
    state: isLive(call.status) ? "running" : call.status === "error" ? "failed" : isStopped(call.status) ? "stopped" : "done",
  }));
  const running = calls.some((call) => isLive(call.status));
  return (
    <ExecutionStrip
      streaming={running}
      label={summarizeToolGroup(blocks, {
        text,
        plain,
        active: running,
      })}
    >
      {calls.map((call, index) => (
        <FunctionStep key={call.id}
          sessionId={sessionId}
          block={blocks[index]}
          tree={call.contextTree as TNode | undefined}
          running={isLive(call.status)}
        />
      ))}
    </ExecutionStrip>
  );
}

/** What happened to a failed reply, in one sentence: the Worker's
 *  (`openprogram/state/messages/failure_text.py`). */
export function errorHeadline(msg: ChatMsg, text: (en: string, zh: string) => string): string {
  return msg.errorHeadline
    ? text(msg.errorHeadline, msg.errorHeadlineZh || msg.errorHeadline)
    : text(UNSAID_FAILURE.message, UNSAID_FAILURE.message_zh);
}

/** The steps inside a strip, made only while the strip is open. */
function Steps({ draw }: { draw: () => React.ReactNode }) {
  return draw();
}

/** One step of a reply's work, with all that its row is drawn from. */
interface DrawnStep {
  id: string;
  block: AssistantBlock;
  running: boolean;
  /** Its place in the reply while its text is being written, else -1. */
  openAt: number;
  card?: ChatMsg;
  tree: TNode | null;
  sessionId?: string;
}

/** 时间线步骤（chat-turn-visual-spec.html）——流式与落定同一条路径。
 *  thinking → 思考行；spawn 调用 → 子代理行；agentic 工具 → 函数行 +
 *  context_tree 递归子层级；普通工具 → 函数行。执行痕迹和任务块里某一步
 *  的工作共用这一个函数。 */
function stepNode({ id, block, running, openAt, card, tree, sessionId }: DrawnStep): React.ReactNode {
  if (block.type === "thinking") {
    return <ThinkingStep key={id} expansionId={id} text={block.text || ""} openAt={openAt} running={running} />;
  }
  if (block.type === "restart") return <RestartStep key={id} />;
  if (block.type !== "tool") return null;
  if (isProviderSearch(block)) {
    // The provider ran it: no call tree, no runtime row,
    // no function card — one "Searched the web" row.
    return <ProviderSearchStep key={id} expansionId={id} block={block} running={running} sessionId={sessionId} />;
  }
  if (card) return <SubAgentStep key={id} expansionId={id} card={card} />;
  return <FunctionStep key={id} expansionId={id} block={block} tree={tree} running={running} sessionId={sessionId} />;
}

/** Whether a step's row would be drawn as it was. Written out field by field:
 *  a reply's every finished step is asked at each new one. */
const sameStep = (a: DrawnStep, b: DrawnStep) => a.block === b.block && a.running === b.running && a.card === b.card
  && a.tree === b.tree && a.openAt === b.openAt && a.id === b.id && a.sessionId === b.sessionId;

const samePreparing = (
  a: readonly ToolPreparingEntry[] | undefined,
  b: readonly ToolPreparingEntry[] | undefined,
) => a === b || (
  Boolean(a && b)
  && a!.length === b!.length
  && a!.every((entry, at) => entry === b![at])
);

/** One strip of a reply's work. A reply of thousands of steps is hundreds of
 *  strips, and a new step changes one of them: the others, whose steps and
 *  sentence say what they said, are not drawn again. */
const WorkStrip = memo(function WorkStrip({ steps, retry, preparing, ...strip }: {
  steps: DrawnStep[];
  /** The retry the reply waits on, on the strip it ends in. */
  retry?: ChatMsg["retryStatus"];
  /** Ephemeral mid-generation tool calls trailing this strip. */
  preparing?: readonly ToolPreparingEntry[];
} & Pick<ComponentProps<typeof ExecutionStrip>, "expansionId" | "label" | "streaming" | "stopped" | "subagentHeads">) {
  return (
    <ExecutionStrip {...strip} status={retry ? <RetryTag retry={retry} /> : undefined}>
      <Steps draw={() => <>
        {steps.map(stepNode)}
        {preparing?.map((entry) => <PreparingStep key={`prep:${entry.tool_call_id}`} entry={entry} />)}
        {retry ? <RetryStep key="retry" retry={retry} /> : null}
      </>} />
    </ExecutionStrip>
  );
}, ({ steps, label, subagentHeads, preparing, ...rest }, { steps: nextSteps, label: nextLabel, subagentHeads: nextHeads, preparing: nextPreparing, ...nextRest }) =>
  steps.length === nextSteps.length && steps.every((step, at) => sameStep(step, nextSteps[at]))
  && samePreparing(preparing, nextPreparing)
  && shallow(label, nextLabel) && shallow(subagentHeads, nextHeads) && shallow(rest, nextRest));

/** One text block of a reply. The one being written (`at`, its place in the
 *  reply; -1 for a finished one) alone follows the text as it grows: a word
 *  changes nothing else the reply draws. It is the same component when the
 *  block is finished, so what is drawn stays. */
const BlockText = memo(function BlockText({ text, at }: { text: string; at: number }) {
  return <MarkdownText text={useOpenText(text, at)} streaming={at >= 0} />;
});

/** Whether a reply is still being worked on, as its execution reports it
 *  (a status can lag the execution's end), and whether it waits on an approval. */
export function useReplyLive(msg: ChatMsg, sessionId: string | undefined) {
  const waitingApproval = useSessionStore((s) => s.pendingDecisions.some((decision) => {
    const order = s.executionUpdateOrders[decision.executionId];
    return decision.kind === "approval" && decision.sessionId === sessionId
      && order?.sessionId === sessionId && !order.terminal
      && order.messageIds.includes(msg.id);
  }));
  const streaming = isLive(msg.status);
  return { streaming, waitingApproval };
}

function TypingIndicator() {
  return (
    <div className="pending-body" role="status" aria-live="polite">
      <ThinkingStatus />
    </div>
  );
}

export function AssistantBubble({ msg: ownMsg, verdict, sessionIdOverride, embedded = false, viewKey }: {
  msg: ChatMsg;
  sessionIdOverride?: string;
  /** A sub-agent's reply inside its step row's transcript: no header or action row. */
  embedded?: boolean;
  /** The view these rows belong to, when it is not the conversation itself. */
  viewKey?: string;
  /** Internal Goal report, using the same trace and detail panel as tools. */
  verdict?: { summary: string; json: string };
}) {
  // Subscribed so the bubble re-renders once `renderMd` lands and the
  // markdown can be rendered for real instead of escaped.
  useMarkdownReady();
  useMachineNames();
  const bubbleSessionId = useRowSessionId(sessionIdOverride || undefined) || undefined;
  const bubbleView = viewKey ?? bubbleSessionId;
  // A reply that carries on work a worker restart cut off draws the cut-off
  // reply's steps in front of its own, as one reply.
  const cutOff = useSessionStore(useShallow((s) => continuedRows(selectViewRows(bubbleView)(s), ownMsg)));
  const msg = useMemo(
    () => joinedReply(cutOff, ownMsg, (content) => parseAttachments(content).text),
    [cutOff, ownMsg],
  );
  // The tasks the agent declared for this reply's work (task-blocks.ts).
  const tasks = useRowTasks(bubbleSessionId, bubbleView, ownMsg.id);
  // A failed reply the reader has already answered with a newer message:
  // its error says nothing they still act on, so the card is not drawn.
  // `followed`: any reply the reader has sent a newer message after.
  const followed = useSessionStore((s) => !embedded && !!bubbleView
    && !isLastPrompt(s.messageOrder?.[bubbleView], selectViewRows(bubbleView)(s), ownMsg.id)
    && !!s.messageOrder?.[bubbleView]?.includes(ownMsg.id));
  // The end of a background command started the next reply, or this one: the two read as one.
  const grouped = useSessionStore((s) => {
    if (embedded || !bubbleView) return "";
    const order = s.messageOrder?.[bubbleView];
    const rows = selectViewRows(bubbleView)(s);
    return cn(goesOnFrom(order, rows, cutOff[0]?.id ?? ownMsg.id, -1) && "is-grouped-prev",
      goesOnFrom(order, rows, ownMsg.id, 1) && "is-grouped-next");
  });
  // The turn a limit's reset started goes on with this reply: a line says so.
  const continuedAfterLimit = useSessionStore((s) => {
    if (embedded || !bubbleView || ownMsg.status !== "error") return false;
    const rows = selectViewRows(bubbleView)(s);
    const order = s.messageOrder?.[bubbleView] ?? [];
    return order.some((id) => rows[id]?.trigger === "limit_reset" && rows[id]?.calledBy === ownMsg.id);
  });
  const answered = msg.status === "error" && (followed || continuedAfterLimit);
  const quotaCause = msg.status === "error" && msg.errorCause?.cause === "quota_exhausted" ? msg.errorCause : null;
  const { text } = useTranslation();
  const plain = useSimpleView();
  const operationText = useSessionStore((s) =>
    !embedded && bubbleSessionId ? operationStatusText(s.runningTasks?.[bubbleSessionId], text) : null,
  );
  // While an operation (e.g. mid-turn compaction) is running and this reply
  // placeholder is still empty, MessageList renders OperationStatusIndicator
  // (.message.compaction-row) with the exact same height as CompactionCard;
  // hide the empty assistant shell so neither height nor spacing shifts.
  const yieldToOperation = Boolean(operationText && isEmptyStreamingAssistant(msg));
  const stoppedAs = !msg.goalVerification && isStopped(msg.status) ? msg.status : undefined;
  // Set while drawing the blocks: whether the last row took the stopped tag.
  let stopTagged = false;
  const { streaming, waitingApproval } = useReplyLive(msg, bubbleSessionId);
  const activeExecution = streaming && !waitingApproval && !msg.retryStatus;
  const rawPreparing = useToolPreparing(bubbleSessionId, msg.id, activeExecution);
  // A retry the reply waits on rides the last tool group's row when the
  // reply ends in one, else it is a row of its own (retry-status.tsx).
  const retry = streaming && !waitingApproval ? msg.retryStatus : undefined;
  let retryPlaced = false;
  // Files the turn handed back via ``send_file`` ride the reply text as
  // the same ``[attachment: … @ /abs]`` marker an inbound attachment
  // uses — one lexicon, one parser, one chip, both directions. Pull
  // them out here so the prose renders clean and the chips are
  // clickable.
  const { attachments: outboundFiles, text: contentText } =
    useMemo(() => parseAttachments(msg.content), [msg.content]);
  const hasContent = !!contentText;

  // 流式期间 chat-stream.ts 按事件到达顺序增量构建 msg.blocks（思考被
  // 工具调用打断后再来的 delta 开新段），所以进行中和落定/刷新走的是
  // 同一份交替时间线数据——边跑边往下长，落定时由 finalize 用后端权威
  // blocks 覆盖一次（顺序一致，视觉不动）。
  // A record may have only the flat thinking, without ordered blocks.
  const fallbackBlocks: AssistantBlock[] = flatBlocks(msg);
  const effBlocks = msg.blocks?.length ? msg.blocks
    : fallbackBlocks.length ? fallbackBlocks : undefined;
  const preparing = filterUnreconciledPreparing(rawPreparing, effBlocks);
  // "进行中"的行 = 时间线的最后一个块（且还在流式）。只有它有动画：
  // 思考行刷最新一行字 + 呼吸点，其余行已定格。
  const lastBlockIdx = effBlocks ? effBlocks.length - 1 : -1;
  // The block being written, by its place in this reply's own row. The row
  // is not redrawn while that block's text grows (store `writeRowText`):
  // what draws the block reads it there (useOpenText).
  const openAt = streaming && msg.blocks?.length ? (ownMsg.blocks?.length ?? 0) - 1 : -1;
  const textNode = (block: AssistantBlock, i: number, key?: string) =>
    <BlockText key={key} text={block.text || ""} at={i === lastBlockIdx ? openAt : -1} />;
  // A file sent with ``send_file`` is drawn right after the steps that sent
  // it, where the call sits in the reply; the rest stay at the end.
  const showFiles = !streaming && msg.status !== "error" && msg.status !== "cancelled";
  const sentFiles = (items: AssistantBlock[]) => showFiles
    ? items.flatMap((b) => b.type === "tool" && b.tool === "send_file" ? [sentFilePath(b.input, outboundFiles)] : [])
      .filter((path): path is string => !!path)
    : [];
  const placedFiles = [...new Set(sentFiles(effBlocks ?? []))];

  // Who owns each card and call tree (owned-children.ts).
  const blockKeys = effBlocks ? blockIds(effBlocks) : [];
  const owned = ownedChildren(effBlocks ?? [], blockKeys, {
    attachCards: msg.attachCards,
    runtimeChildren: msg.runtimeChildren,
    callRoots: msg.callRoots as unknown as TNode[] | undefined,
  });
  const runtimeChildren = msg.runtimeChildren ?? [];
  // Screen readers announce the agent that wrote the reply; nothing is drawn.
  const namedAgent = msg.agentId && msg.agentId !== "main" ? msg.agentId : null;
  const sender = namedAgent ?? text("Assistant", "助手");
  // Nothing but that error, or a stop before any output: the row is left
  // out, so the two messages follow one another. The reader's own stop is
  // never noted, so a reply they stopped before any output leaves no row.
  if (yieldToOperation) return null;
  if ((answered || stoppedAs === "cancelled" || (stoppedAs && followed)) && !hasContent && !msg.blocks?.length
      && !msg.attachCards?.length && !msg.callRoots?.length) return null;
  return (
    <div
      className={cn("message assistant", embedded && "sub-agent-reply", grouped)}
      data-msg-id={msg.id}
      data-agent-id={msg.agentId || undefined}
      data-session-id={bubbleSessionId}
      /* Each turn is an article so screen readers can jump message to
         message (and announce the sender) instead of hearing the whole
         transcript as one undifferentiated run of text. Streaming text
         itself is NOT a live region — token-by-token deltas would flood
         the announcement queue; the short pending/typing status below
         carries the aria-live instead. */
      role="article"
      aria-label={sender}
    >
      {(
        <ProseFileLinks sessionId={bubbleSessionId} settled={!streaming}>
        <div className="chat-stream-body">
          <StepExpansionScope view={viewKey ?? bubbleSessionId} row={msg.id}>
          <BackgroundExitStep reply={msg} viewKey={bubbleView} sessionId={bubbleSessionId} />
          <CredentialNotices notices={msg.credentialNotices} />
          {msg.modelSwitch?.length ? <ModelSwitchNotice tried={msg.modelSwitch} modelRef={msg.modelRef} failed={msg.status === "error"} /> : null}
          {effBlocks ? (
            (() => {

              // Legacy backfill: pre-block-schema sessions only
              // persisted tool blocks (no text/thinking), but
              // ``msg.content`` carries the LLM's final narration.
              // If blocks has zero text entries, append the content
              // as one text node after the tool cards so the user
              // still sees the answer.
              const hasTextBlock = effBlocks.some((b) => b.type === "text");
              // ── 分段（lib/chat/transcript/task-blocks.ts 的 layoutReply）：
              // text 块常驻；连续的 thinking/tool 块聚成一段执行痕迹；模型
              // 声明了任务的那一段工作收进任务块（task-block.tsx）。流式与
              // 结束后都走同一条路径。段内出现 agent/send_message 调用时，
              // 对应的 Spawned 卡画成子代理行——在哪调用就画在哪。
              const parts = layoutReply(effBlocks, blockKeys, tasks);
              const rendered: React.ReactNode[] = [];
              const drawnFiles = new Set<string>();
              const lastPart = parts[parts.length - 1];
              const lastTask = lastTaskPart(parts);
              // A turn stopped while it worked marks its last row or its task
              // block; one stopped while it wrote says so in a sentence below.
              // A stopped task block carries the tag for the whole reply:
              // nothing after it is tagged again.
              const lastDrawn = lastTask ? drawnState(lastTask.segment, msg.status) : null;
              const taskStopped = lastDrawn === "stopped" || lastDrawn === "interrupted";
              stopTagged = Boolean(stoppedAs && (lastPart?.kind === "exec" || taskStopped));
              const replyEndedAt = isSettled(msg.status) && msg.finishedAt ? msg.finishedAt : undefined;
              const cardsOf = (items: WorkItem[]) => items.flatMap(({ i }) => owned.cards.get(blockKeys[i]) ?? []);
              const summaryOptions = (items: WorkItem[]) => ({
                text,
                plain,
                active: activeExecution && items.some(({ i }) => i === lastBlockIdx),
                ...spawnFacts(cardsOf(items), text),
                sessionId: bubbleSessionId,
                turnFiles: msg.turnFiles,
                turnBlocks: effBlocks,
              });
              const blocksOf = (items: WorkItem[]) => items.map(({ b }) => b);
              const summaryOf = (items: WorkItem[]) => summarizeToolGroup(blocksOf(items), summaryOptions(items));
              const stepOf = ({ b, i }: WorkItem): DrawnStep => ({
                id: blockKeys[i],
                block: b,
                running: activeExecution && (b.type === "thinking" ? i === lastBlockIdx : b.state === "running"),
                openAt: i === lastBlockIdx ? openAt : -1,
                card: owned.cards.get(blockKeys[i]),
                tree: (owned.runtimeChildren.get(blockKeys[i])?.contextTree as TNode | undefined)
                  || owned.callRoots.get(blockKeys[i]) || null,
                sessionId: bubbleSessionId,
              });
              // Inside a task block the text said during a step folds with it.
              const workNode = (item: WorkItem): React.ReactNode => {
                const { b, i } = item;
                if (b.type === "steering") {
                  return <div key={blockKeys[i]} className="tb-say"><SteeringInput block={b} sessionId={bubbleSessionId} viewKey={bubbleView} /></div>;
                }
                if (b.type !== "text") return stepNode(stepOf(item));
                if (msg.status === "error" && isRawToolSchemaError(b.text)) return null;
                return (
                  <div key={blockKeys[i]} className="tb-say">
                    {textNode(b, i)}
                    {b.citations?.length ? <CitationSources citations={b.citations} /> : null}
                  </div>
                );
              };
              const pushFiles = (key: string, items: WorkItem[]) => {
                const files = sentFiles(blocksOf(items)).filter((path) => {
                  if (drawnFiles.has(path)) return false;
                  drawnFiles.add(path);
                  return true;
                });
                if (files.length) {
                  rendered.push(
                    <AssistantFileCards key={`files:${key}`} msg={msg} sessionId={bubbleSessionId} attachments={outboundFiles} only={files} />,
                  );
                }
              };
              parts.forEach((part, si) => {
                if (part.kind === "steering") {
                  rendered.push(<SteeringInput key={blockKeys[part.i]} block={part.b} sessionId={bubbleSessionId} viewKey={bubbleView}/>);
                  return;
                }
                if (part.kind === "text") {
                  if (msg.status === "error" && isRawToolSchemaError(part.b.text)) return;
                  rendered.push(textNode(part.b, part.i, blockKeys[part.i]));
                  if (part.b.citations?.length) {
                    rendered.push(<CitationSources key={`cite:${blockKeys[part.i]}`} citations={part.b.citations} />);
                  }
                  return;
                }
                const carriesRetry = !!retry && si === parts.length - 1;
                if (carriesRetry) retryPlaced = true;
                if (part.kind === "task") {
                  rendered.push(
                    <TaskBlock
                      key={part.key}
                      rowId={msg.id}
                      part={part}
                      drawn={drawnState(part.segment, msg.status)}
                      active={activeExecution}
                      endedAt={replyEndedAt}
                      last={part === lastTask}
                      answered={followed}
                      agentsRunning={cardsOf(part.items).some((card) => isAgentRunning(card.attach?.status))}
                      earlierAnchor={tasks.earlierAnchor[part.segment.taskId]}
                      renderItem={workNode}
                      summarize={summaryOf}
                      livePhrase={(items) => livePhrase(blocksOf(items), summaryOptions(items))}
                      status={carriesRetry ? <RetryTag retry={retry} /> : undefined}
                      tail={carriesRetry ? <RetryStep key="retry" retry={retry} /> : undefined}
                    />,
                  );
                  pushFiles(part.key, part.items);
                  return;
                }
                const options = summaryOptions(part.items);
                const trailPreparing = si === parts.length - 1 && preparing.length > 0 ? preparing : undefined;
                const baseSummary = summarizeToolGroup(blocksOf(part.items), options);
                const stripLabel = trailPreparing
                  ? { ...baseSummary, label: preparingStripLabel(trailPreparing, text, baseSummary.label) }
                  : baseSummary;
                rendered.push(
                  <WorkStrip
                    key={part.key}
                    expansionId={part.key}
                    retry={carriesRetry ? retry : undefined}
                    preparing={trailPreparing}
                    stopped={stopTagged && !taskStopped && si === parts.length - 1 ? stoppedAs : undefined}
                    streaming={options.active || Boolean(trailPreparing)}
                    subagentHeads={options.spawnHeads}
                    label={stripLabel}
                    steps={part.items.map(stepOf)}
                  />,
                );
                pushFiles(part.key, part.items);
              });
              if (preparing.length > 0 && lastPart?.kind !== "exec") {
                rendered.push(
                  <ExecutionStrip
                    key="tool-preparing"
                    expansionId={`prep:${msg.id}`}
                    streaming
                    label={preparingStripLabel(preparing, text)}
                  >
                    {preparing.map((entry) => <PreparingStep key={`prep:${entry.tool_call_id}`} entry={entry} />)}
                  </ExecutionStrip>,
                );
              }
              if (!hasTextBlock && hasContent && (msg.status !== "error" || !!msg.errorDetail)
                  && !(msg.status === "error" && isRawToolSchemaError(contentText))) {
                rendered.push(
                  <MarkdownText key="legacy_content" text={contentText} streaming={streaming} />,
                );
              }
              if (owned.unpairedRuntimeChildren.length > 0) {
                rendered.push(<LegacyRuntimeTrace key="legacy_runtime" sessionId={bubbleSessionId}>{owned.unpairedRuntimeChildren}</LegacyRuntimeTrace>);
              }
              // A card no block owns still draws as a timeline row, never as
              // AttachCard, so it reads the same before and after a reload.
              if (owned.unpairedCards.length > 0) {
                rendered.push(
                  <SubAgentStrip key="subagents" cards={owned.unpairedCards} streaming={activeExecution} sessionId={bubbleSessionId} expansionId="subagents" />,
                );
              }
              owned.references.forEach((card) => {
                rendered.push(
                  <div
                    key={`attach_${card.id}`}
                    className="attach-row"
                    data-msg-id={card.id}
                  >
                    <AttachCard msg={card} />
                  </div>,
                );
              });
              return rendered;
            })()
          ) : (
            <>
              {/* 无 blocks 的旧会话仍用普通时间线行，不切回卡片 UI。 */}
              {owned.unpairedCards.length > 0 ? (
                <SubAgentStrip cards={owned.unpairedCards} streaming={activeExecution} sessionId={bubbleSessionId} expansionId="subagents" />
              ) : null}
              {owned.references.map((card) => (
                <div key={`attach_${card.id}`} className="attach-row" data-msg-id={card.id}>
                  <AttachCard msg={card} />
                </div>
              ))}
              {runtimeChildren.length > 0
                ? <LegacyRuntimeTrace sessionId={bubbleSessionId}>{runtimeChildren}</LegacyRuntimeTrace> : null}
              {hasContent && (msg.status !== "error" || !!msg.errorDetail)
                && !(msg.status === "error" && isRawToolSchemaError(contentText))
                ? <MarkdownText text={contentText} streaming={streaming} /> : null}
              {preparing.length > 0 ? (
                <ExecutionStrip
                  expansionId={`prep:${msg.id}`}
                  streaming
                  label={preparingStripLabel(preparing, text)}
                >
                  {preparing.map((entry) => <PreparingStep key={`prep:${entry.tool_call_id}`} entry={entry} />)}
                </ExecutionStrip>
              ) : null}
              {streaming && !hasContent && !waitingApproval && !verdict && !msg.retryStatus
                && preparing.length === 0
                && msg.rowKind === "assistant" && runtimeChildren.length === 0
                && !msg.attachCards?.length && !msg.callRoots?.length
                ? <TypingIndicator /> : null}
            </>
          )}
          {msg.status === "error" && !msg.goalVerification && !answered ? (() => {
            const details = (
              <TurnErrorDetails
                label={text("Error details", "错误详情")}
                detail={msg.errorDetail || msg.content || text("Request failed.", "请求失败。")}
              />
            );
            const rewind = embedded ? null : <RewindErrorActions msg={msg} sessionId={bubbleSessionId} />;
            const plain = (
              <div className="turn-error" role="status">
                <span className="turn-error-icon"><CircleAlert size={20} aria-hidden="true" /></span>
                <div className="turn-error-body">
                  <div className="turn-error-title">{errorHeadline(msg, text)}</div>
                  {msg.errorReason === "rate_limit" && !embedded ? (
                    <Suspense fallback={null}><LimitContinuation sessionId={bubbleSessionId} replyId={msg.id} /></Suspense>
                  ) : null}
                  {details}
                  {rewind}
                </div>
              </div>
            );
            // A spent quota names the provider, the limit and its reset, and
            // offers another model (loaded only when one is drawn).
            return quotaCause ? (
              <Suspense fallback={plain}>
                <QuotaErrorCard msg={msg} cause={quotaCause} sessionId={bubbleSessionId} embedded={embedded} after={rewind}>
                  {details}
                </QuotaErrorCard>
              </Suspense>
            ) : plain;
          })() : null}
          {continuedAfterLimit ? (
            <p className="m-0 text-fs-xs text-text-muted" role="status" data-limit-continued>
              {text("A usage limit ended this reply. It continued after the reset.", "用量限制中断了这条回复，重置后已自动继续。")}
            </p>
          ) : null}
          {/* The reader's own stop needs no note: they know they stopped it.
              An interruption they did not cause is noted until they send a
              newer message, like an answered failure. */}
          {stoppedAs === "interrupted" && !stopTagged && !followed ? (
            <div className="turn-stopped-note" role="status">
              <Square size={14} aria-hidden="true" />
              {text("This reply was interrupted.", "这次回复被中断了。")}
            </div>
          ) : null}
          {streaming && !embedded && bubbleSessionId && msg.id
            ? <PendingSteers sessionId={bubbleSessionId} replyId={msg.id} />
            : null}
          {/* Only while no call of the reply says it: an outside agent's can read as running (harness-engines.html). */}
          {waitingApproval && !effBlocks?.some((block) => block.state === "waiting") ? (
            <div className="pending-body" role="status">
              <span className="pending-label">{waitWords("approval", text)}</span>
            </div>
          ) : null}
          {verdict ? (
            <ExecutionStrip label={verdict.summary} streaming={activeExecution}>
              <StepRow
                icon="llm"
                title={text("Verification report", "验收报告")}
                running={activeExecution}
                copyText={verdict.json}
                detail={{
                  path: `chat-report:${bubbleSessionId || ""}:${msg.id}`,
                  name: text("Verification report", "验收报告"),
                  status: streaming ? "running" : msg.status === "error" ? "error" : "completed",
                  output: verdict.json,
                }}
              />
            </ExecutionStrip>
          ) : null}
          {retry && !retryPlaced ? <RetryStrip retry={retry} /> : null}
          {showFiles ? (
            <AssistantFileCards msg={msg} sessionId={bubbleSessionId} attachments={outboundFiles} skip={placedFiles} />
          ) : null}
          {streaming || embedded ? null : savedRoutines(msg.blocks).map((routine) => (
            <Suspense key={routine.slug} fallback={null}><RoutineCard {...routine} /></Suspense>
          ))}
          {!streaming && msg.id && shouldRenderTurnFiles(msg.turnFiles, msg.blocks) ? (
            <TurnFilesChips
              key={msg.id}
              assistantMsgId={msg.id}
              blocks={msg.blocks}
              summary={msg.turnFiles}
              initiallyReverted={msg.reverted}
              sessionIdOverride={sessionIdOverride}
            />
          ) : null}
          </StepExpansionScope>
        </div>
        </ProseFileLinks>
      )}
      {/* Action row at the BOTTOM-RIGHT of the message — you finish
          reading, then reach for copy/retry/branch right where your
          eyes land, instead of back up at the header. */}
      {embedded ? null : <div className="message-actions-footer">
        {streaming ? (
          <div className="message-actions">
            <MessageTimestamp timestamp={msg.timestamp} />
          </div>
        ) : (
          <MessageActions msg={msg} sessionIdOverride={sessionIdOverride} />
        )}
      </div>}
    </div>
  );
}

function TurnErrorDetails({ label, detail }: { label: string; detail: string }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="turn-error-details">
      <button
        type="button"
        className="turn-error-details-trigger"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <span>{label}</span>
        <ChevronDown
          size={12}
          className={cn("op-disclosure-chev", open && "rotate-180")}
          aria-hidden="true"
        />
      </button>
      <MotionDrawer open={open}>
        <pre>{detail}</pre>
      </MotionDrawer>
    </div>
  );
}
