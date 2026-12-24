"use client";

/**
 * Assistant message bubble — React port of the legacy
 * `.message.assistant` + `.chat-stream-body` scaffold.
 *
 * Execution details share one timeline across streaming and history.
 * While the turn is still streaming with
 * nothing rendered yet, a typing indicator stands in.
 */
import { RewindErrorActions, useRewindOffered } from "../../rewind/rewind-error-actions";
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
import { autoRefusal } from "@/lib/models/auto-model";
import { BackgroundExitStep } from "../execution/background-exit-step";
import {
  ExecutionStrip,
  FunctionStep,
  ProviderSearchStep,
  RestartStep,
  SubAgentStep,
  SubAgentStrip,
  StepRow,
  ThinkingStep,
  toolOutcome,
} from "../execution/execution-strip";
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
import { UserBubble } from "./user-bubble";
import * as agentEventRowModule from "../cards/agent-event-row";
import * as agentNoticesModule from "@/lib/chat/transcript/agent-notices";
import { PendingSteers } from "./pending-steers";
import { CitationSources } from "./web-sources";
import { isProviderSearch } from "@/lib/chat/transcript/web-sources";
import { blockIds, ownedChildren, spawnFacts } from "@/lib/chat/transcript/owned-children";
import { isAgentRunning, isLive, isSettled, isStopped } from "@/lib/chat/transcript/model/row-status";
import { agentFailure } from "@/lib/chat/transcript/agent-failure";
import { toolSchemaError, toolSchemaErrorCopy } from "@/lib/chat/transcript/tool-schema-error";
import { continuedRows, fallbackBlocks as flatBlocks, joinedReply } from "@/lib/chat/transcript/restart-continuation";
import { useSimpleView } from "@/lib/interface-view/store";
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
    result: call.content || undefined, is_error: call.status === "error",
    outcome: call.status === "cancelled" ? "cancelled" : undefined,
  }));
  const running = calls.some((call) => isLive(call.status));
  return (
    <ExecutionStrip
      streaming={running}
      label={summarizeToolGroup(blocks, {
        text,
        plain,
        active: running,
        runningIds: new Set(calls.filter((call) => isLive(call.status)).map((call) => call.id)),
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

/** An outside agent's refused sign-in (its error names it first): its own
 *  sign-in is what to fix, not a key in Model Services. */
function harnessSignIn(msg: ChatMsg, text: (en: string, zh: string) => string): string | null {
  // The failure reads "Claude Code: …", or "[error] LLMError: Claude Code: …" as a reply's text.
  const said = msg.errorDetail || msg.content || "";
  const agent = /^(?:\[error\] LLMError: )?(Claude Code|Codex|DeepSeek Harness|Gemini CLI)\b/.exec(said)?.[1];
  if (agent === "Claude Code" && /invalid api key/i.test(said)) {
    // It was handed the Model Services key, and that key was refused.
    return text(
      "Claude Code's Anthropic API key was rejected — check it in Settings → Model Services, or run `claude auth login` in a terminal.",
      "Claude Code 用的 Anthropic API 密钥被拒 —— 去 设置 → LLM 服务商 检查，或在终端运行 `claude auth login`。",
    );
  }
  if (agent === "Claude Code") {
    return text(
      "Claude Code isn't signed in — run `claude auth login` in a terminal, or add an Anthropic API key in Settings → Model Services.",
      "Claude Code 还没登录 —— 在终端运行 `claude auth login`，或在 设置 → LLM 服务商 添加 Anthropic API 密钥。",
    );
  }
  if (agent === "Codex") {
    return text("Codex isn't signed in — run `codex login` in a terminal.", "Codex 还没登录 —— 在终端运行 `codex login`。");
  }
  if (agent === "Gemini CLI" && /api key not valid|invalid api key/i.test(said)) {
    // It was handed a Gemini API key (its own or the Model Services one), and that key was refused.
    return text(
      "Gemini CLI's Gemini API key was rejected — check it in Settings → Model Services, or run `gemini` in a terminal and sign in with Google.",
      "Gemini CLI 用的 Gemini API 密钥被拒 —— 去 设置 → LLM 服务商 检查，或在终端运行 `gemini` 用 Google 账号登录。",
    );
  }
  if (agent === "Gemini CLI") {
    return text(
      "Gemini CLI isn't signed in — run `gemini` in a terminal and sign in with Google, or add a Google API key in Settings → Model Services.",
      "Gemini CLI 还没登录 —— 在终端运行 `gemini` 用 Google 账号登录，或在 设置 → LLM 服务商 添加 Google API 密钥。",
    );
  }
  if (agent === "DeepSeek Harness") {
    return text("DeepSeek Harness isn't signed in — sign in in its app.", "DeepSeek Harness 还没登录 —— 在它的 App 里登录。");
  }
  // An agent the general ACP engine runs names its own sign-in (runtime/harnesses/acp/client.py).
  const acp = /^(?:\[error\] LLMError: )?([^:\n]+): not signed in\. (.+?), then send the message again/.exec(said);
  if (acp) {
    const commands = [...acp[2].matchAll(/`[^`]+`/g)].map(([command]) => command);
    const zh = commands.length
      ? `在终端运行 ${commands[0]}${commands[1] ? `，然后输入 ${commands[1]}` : ""}`
      : "用它自己的命令登录";
    return text(`${acp[1]} isn't signed in. ${acp[2]}, then send the message again.`, `${acp[1]} 还没登录 —— ${zh}，然后重新发送消息。`);
  }
  return null;
}

/** Categorized, actionable headline for a failed turn, by error reason
 *  (see docs/design/providers/reliability/error-taxonomy-propagation.md). Returns null
 *  for reasons with no copy better than the raw message. */
export function errorHeadline(
  msg: ChatMsg,
  text: (en: string, zh: string) => string,
  rewindOffered: boolean,
): string | null {
  const said = msg.errorDetail || msg.content || "";
  if (said.includes("The disk is full, so the reply stopped here")) {
    return text("The disk is full, so the reply stopped here. What it had done is saved. Free some space, then ask it to go on.",
      "磁盘已满，回复在此停止，已完成的部分已保存。请先释放空间，然后让它继续。");
  }
  if (said.includes("The disk is full, so the reply could not go on")) {
    return text("The disk is full, so the reply could not go on and its last part may not be saved. Free some space, then ask it to go on.",
      "磁盘已满，回复无法继续，最后一部分可能没有保存。请先释放空间，然后让它继续。");
  }
  const schemaError = toolSchemaError(msg.errorDetail, msg.content);
  if (schemaError) return toolSchemaErrorCopy(schemaError, text);
  const after = msg.errorRetryAfterS ? Math.ceil(msg.errorRetryAfterS) : 0;
  switch (msg.errorReason) {
    case "rate_limit":
      return after
        ? text(`Rate limited — try again in ${after}s.`, `请求过于频繁 —— ${after} 秒后重试。`)
        : text("Rate limited — try again shortly.", "请求过于频繁 —— 稍后重试。");
    case "auth":
      return harnessSignIn(msg, text) ?? text(
        "Your API key was rejected — check it in Settings → Model Services.",
        "API 密钥被拒 —— 去 设置 → LLM 服务商 检查。",
      );
    case "authz":
      return text(
        "Not authorized — check your plan / access for this model.",
        "无权限 —— 检查该模型的套餐 / 访问权限。",
      );
    case "blocked":
      return text(
        "The provider's network refused the address you connect from — switch your proxy node or turn off the VPN, then try again.",
        "模型服务的网络拒绝了你当前的出口地址 —— 换一个代理节点或关闭 VPN 后重试。",
      );
    case "context":
      return rewindOffered
        ? text(
          "This conversation is too long — rewind to an earlier message, compact it or start a new chat.",
          "对话太长 —— 回退到更早的消息、压缩或新开对话。",
        )
        : text(
          "This conversation is too long — compact it or start a new chat.",
          "对话太长 —— 压缩或新开对话。",
        );
    case "policy":
      return rewindOffered
        ? text(
          "The provider blocked this request (content policy). Rewind to change the message.",
          "提供商按内容政策拦截了此请求，可以回退后修改这条消息。",
        )
        : text(
          "The provider blocked this request (content policy).",
          "提供商按内容政策拦截了此请求。",
        );
    case "provider":
    case "transport":
      return agentFailure(msg.errorDetail, msg.content || "", text) ?? text(
        "Temporary provider / network error — try again.",
        "提供商 / 网络临时错误 —— 重试即可。",
      );
    case "timeout":
      return text("The request timed out — try again.", "请求超时 —— 重试。");
    default:
      // invalid / unknown → the raw message only, unless Auto had no model to
      // choose or an outside agent could not run
      return autoRefusal(msg.errorDetail || msg.content || "", text) ?? agentFailure(msg.errorDetail, msg.content || "", text);
  }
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
  turnStatus: ChatMsg["status"];
}

/** 时间线步骤（chat-turn-visual-spec.html）——流式与落定同一条路径。
 *  thinking → 思考行；spawn 调用 → 子代理行；agentic 工具 → 函数行 +
 *  context_tree 递归子层级；普通工具 → 函数行。执行痕迹和任务块里某一步
 *  的工作共用这一个函数。 */
function stepNode({ id, block, running, openAt, card, tree, sessionId, turnStatus }: DrawnStep): React.ReactNode {
  if (block.type === "thinking") {
    return <ThinkingStep key={id} expansionId={id} text={block.text || ""} openAt={openAt} running={running} />;
  }
  if (block.type === "restart") return <RestartStep key={id} />;
  if (block.type !== "tool") return null;
  if (isProviderSearch(block)) {
    // The provider ran it: no call tree, no runtime row,
    // no function card — one "Searched the web" row.
    return <ProviderSearchStep key={id} expansionId={id} block={block} running={running} sessionId={sessionId} turnStatus={turnStatus} />;
  }
  if (card) return <SubAgentStep key={id} expansionId={id} card={card} />;
  return <FunctionStep key={id} expansionId={id} block={block} tree={tree} running={running} sessionId={sessionId} turnStatus={turnStatus} />;
}

/** Whether a step's row would be drawn as it was. Written out field by field:
 *  a reply's every finished step is asked at each new one. */
const sameStep = (a: DrawnStep, b: DrawnStep) => a.block === b.block && a.running === b.running && a.card === b.card
  && a.tree === b.tree && a.turnStatus === b.turnStatus && a.openAt === b.openAt && a.id === b.id && a.sessionId === b.sessionId;

/** One strip of a reply's work. A reply of thousands of steps is hundreds of
 *  strips, and a new step changes one of them: the others, whose steps and
 *  sentence say what they said, are not drawn again. */
const WorkStrip = memo(function WorkStrip({ steps, retry, ...strip }: {
  steps: DrawnStep[];
  /** The retry the reply waits on, on the strip it ends in. */
  retry?: ChatMsg["retryStatus"];
} & Pick<ComponentProps<typeof ExecutionStrip>, "expansionId" | "label" | "streaming" | "stopped" | "subagentHeads">) {
  return (
    <ExecutionStrip {...strip} status={retry ? <RetryTag retry={retry} /> : undefined}>
      <Steps draw={() => <>
        {steps.map(stepNode)}
        {retry ? <RetryStep key="retry" retry={retry} /> : null}
      </>} />
    </ExecutionStrip>
  );
}, ({ steps, label, subagentHeads, ...rest }, { steps: nextSteps, label: nextLabel, subagentHeads: nextHeads, ...nextRest }) =>
  steps.length === nextSteps.length && steps.every((step, at) => sameStep(step, nextSteps[at]))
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
  const rewindOffered = useRewindOffered(bubbleSessionId, msg.errorReason);
  // A failed reply the reader has already answered with a newer message:
  // its error says nothing they still act on, so the card is not drawn.
  // `followed`: any reply the reader has sent a newer message after.
  const followed = useSessionStore((s) => !embedded && !!bubbleView
    && !isLastPrompt(s.messageOrder?.[bubbleView], selectViewRows(bubbleView)(s), ownMsg.id)
    && !!s.messageOrder?.[bubbleView]?.includes(ownMsg.id));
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
  // A retry the reply waits on rides the last tool group's row when the
  // reply ends in one, else it is a row of its own (retry-status.tsx).
  const retry = streaming && !waitingApproval ? msg.retryStatus : undefined;
  let retryPlaced = false;
  const tools = msg.tools ?? [];
  const runningToolIds = new Set(tools.filter((tool) => tool.status === "running").map((tool) => tool.id));
  // Files the turn handed back via ``send_file`` ride the reply text as
  // the same ``[attachment: … @ /abs]`` marker an inbound attachment
  // uses — one lexicon, one parser, one chip, both directions. Pull
  // them out here so the prose renders clean and the chips are
  // clickable.
  const { attachments: outboundFiles, text: contentText } =
    useMemo(() => parseAttachments(msg.content), [msg.content]);
  const isRawSchemaErrorText = (value: string | undefined) => !!value
    && !!toolSchemaError(undefined, value);
  const hasContent = !!contentText;

  // 流式期间 chat-stream.ts 按事件到达顺序增量构建 msg.blocks（思考被
  // 工具调用打断后再来的 delta 开新段），所以进行中和落定/刷新走的是
  // 同一份交替时间线数据——边跑边往下长，落定时由 finalize 用后端权威
  // blocks 覆盖一次（顺序一致，视觉不动）。
  // Legacy/final frames may retain the flat fields without ordered blocks.
  // Adapt those existing records to the shared timeline, without inventing
  // interleaving that the stored data does not contain.
  const fallbackBlocks: AssistantBlock[] = flatBlocks(msg);
  const effBlocks = msg.blocks?.length ? msg.blocks
    : fallbackBlocks.length ? fallbackBlocks : undefined;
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
  if ((answered || stoppedAs === "cancelled" || (stoppedAs && followed)) && !hasContent && !tools.length && !msg.blocks?.length
      && !msg.attachCards?.length && !msg.callRoots?.length) return null;
  return (
    <div
      className={embedded ? "message assistant sub-agent-reply" : "message assistant"}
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
          <ModelSwitchNotice tried={msg.modelSwitch} modelRef={msg.modelRef} failed={msg.status === "error"} />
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
              const isRunning = (b: AssistantBlock) => activeExecution && !!b.tool_call_id && runningToolIds.has(b.tool_call_id);
              const cardsOf = (items: WorkItem[]) => items.flatMap(({ i }) => owned.cards.get(blockKeys[i]) ?? []);
              const summaryOptions = (items: WorkItem[]) => ({
                text,
                plain,
                active: activeExecution && items.some(({ i }) => i === lastBlockIdx),
                runningIds: runningToolIds,
                ...spawnFacts(cardsOf(items), text),
                sessionId: bubbleSessionId,
                turnFiles: msg.turnFiles,
                turnBlocks: effBlocks,
              });
              const withOutcomes = (items: WorkItem[]) => items.map(({ b }) => {
                const outcome = b.type === "tool" ? toolOutcome(b, msg.status, isRunning(b)) : b.outcome;
                return outcome === b.outcome ? b : { ...b, outcome };
              });
              const summaryOf = (items: WorkItem[]) => summarizeToolGroup(withOutcomes(items), summaryOptions(items));
              const stepOf = ({ b, i }: WorkItem): DrawnStep => ({
                id: blockKeys[i],
                block: b,
                running: b.type === "thinking" ? activeExecution && i === lastBlockIdx : isRunning(b),
                openAt: i === lastBlockIdx ? openAt : -1,
                card: owned.cards.get(blockKeys[i]),
                tree: (owned.runtimeChildren.get(blockKeys[i])?.contextTree as TNode | undefined)
                  || owned.callRoots.get(blockKeys[i]) || null,
                sessionId: bubbleSessionId,
                turnStatus: msg.status,
              });
              // Inside a task block the text said during a step folds with it.
              const workNode = (item: WorkItem): React.ReactNode => {
                const { b, i } = item;
                if (b.type === "steering") {
                  return <div key={blockKeys[i]} className="tb-say"><SteeringInput block={b} sessionId={bubbleSessionId} viewKey={bubbleView} /></div>;
                }
                if (b.type !== "text") return stepNode(stepOf(item));
                if (msg.status === "error" && isRawSchemaErrorText(b.text)) return null;
                return (
                  <div key={blockKeys[i]} className="tb-say">
                    {textNode(b, i)}
                    {b.citations?.length ? <CitationSources citations={b.citations} /> : null}
                  </div>
                );
              };
              const pushFiles = (key: string, items: WorkItem[]) => {
                const files = sentFiles(items.map(({ b }) => b)).filter((path) => {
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
                  if (msg.status === "error" && isRawSchemaErrorText(part.b.text)) return;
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
                      livePhrase={(items) => livePhrase(withOutcomes(items), summaryOptions(items))}
                      status={carriesRetry ? <RetryTag retry={retry} /> : undefined}
                      tail={carriesRetry ? <RetryStep key="retry" retry={retry} /> : undefined}
                    />,
                  );
                  pushFiles(part.key, part.items);
                  return;
                }
                const options = summaryOptions(part.items);
                rendered.push(
                  <WorkStrip
                    key={part.key}
                    expansionId={part.key}
                    retry={carriesRetry ? retry : undefined}
                    stopped={stopTagged && !taskStopped && si === parts.length - 1 ? stoppedAs : undefined}
                    streaming={options.active}
                    subagentHeads={options.spawnHeads}
                    label={summarizeToolGroup(withOutcomes(part.items), options)}
                    steps={part.items.map(stepOf)}
                  />,
                );
                pushFiles(part.key, part.items);
              });
              if (!hasTextBlock && hasContent && (msg.status !== "error" || !!msg.errorDetail)
                  && !(msg.status === "error" && isRawSchemaErrorText(contentText))) {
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
                && !(msg.status === "error" && isRawSchemaErrorText(contentText))
                ? <MarkdownText text={contentText} streaming={streaming} /> : null}
              {streaming && !hasContent && !waitingApproval && !verdict && !msg.retryStatus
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
                  <div className="turn-error-title">{errorHeadline(msg, text, rewindOffered && !embedded)
                    || text("This reply could not be completed.", "本次回复未能完成。")}</div>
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
          {waitingApproval ? (
            <div className="pending-body" role="status">
              <span className="pending-label">{text("Waiting for approval", "等待审批")}</span>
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
