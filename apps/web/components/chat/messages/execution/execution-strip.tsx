"use client";

/**
 * 执行时间线 — docs/reference/design/ui/chat/chat-turn-visual-spec.html 的实现。
 *
 * 分工：聊天里只画**调用树结构**（行 + 层级），详情看右栏——点击函数
 * / 子代理行调 `showDetail`，右栏 Executions 面板显示输入/输出/耗时
 * （复用共享详情面板）。行尾 ⌄N 只展开子行
 * （递归层级），不在聊天里倒 JSON。思考行例外：内容轻，点行内联展开；
 * 子代理行点行内联展开它自己的对话。
 *
 * 行图标统一用 Solar Bold Duotone（tool-presentation.ts 按工具选图，
 * 思考 / LLM / 子代理 / 通用函数各有兜底），静态不动画。
 * 图标绝对定位在标题行内部，与文字共用同一垂直中心。流式进行中的一轮
 * 不走这里（assistant-bubble 平铺实时块），落定后切到本组件。
 */
import { stepOpenByDefault } from "@/lib/prefs/transcript-view";
import { useRowSessionId, useTranscriptViewHere } from "../list/transcript-view-scope";
import { sendExecutionCancel } from "@/lib/execution/cancel-execution";
import { lazy, memo, Suspense, useEffect, useState } from "react";
import { ArrowUpRight, Check, ChevronRight, Copy, Square } from "lucide-react";
import { SolarIcon, type SolarIconName } from "@/components/solar-icons";
import { parseToolArgs, presentProviderSearch, presentTool, summarizeResult, type ToolTone } from "./tool-presentation";
import { parseSearchSources, searchQuery } from "@/lib/chat/transcript/web-sources";
import { SearchSourceList } from "../bubbles/web-sources";
import { guiResultNote, isGuiToolCall } from "./gui-tool-view";
import { doingOf, doingWords, formatPreparingMetrics, preparingInput, preparingWords } from "./doing";
import { basename, capitalise, inlineEditSummary, livePhrase, summarizeToolGroup, toolWords, type ToolGroupSummary } from "./tool-group-summary";
import { useSimpleView } from "@/lib/interface-view/store";
import { ShowAllDetails } from "@/components/interface-view/show-all-details";
import { useChosenOpen, useOpenText, useRegisterToolStrip, useStepRowId } from "./step-expansion";
import { McpAppView } from "./mcp-app-view";
import { useToolProgress } from "@/lib/chat/tool-progress";
import {
  filterUnreconciledPreparing,
  useToolPreparing,
  type ToolPreparingEntry,
} from "@/lib/chat/tool-preparing";
import { spawnFacts } from "@/lib/chat/transcript/owned-children";
import { callNote, callWords, isCallOpen } from "@/lib/chat/transcript/model/call-state";
import { isAgentRunning } from "@/lib/chat/transcript/model/row-status";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Button } from "@/components/ui/button";

import type { AssistantBlock, ChatMsg, DetailNode } from "@/lib/session-store";
import { useSessionStore } from "@/lib/session-store";
import type { TNode } from "./tree-types";
import { useTranslation } from "@/lib/i18n";
import { countText } from "@/lib/i18n/format";
import { useMachineNames } from "@/lib/machines/store";
import {
  useExecutionStreamStore,
  streamPreviewForNode,
} from "@/lib/execution-stream";
import { fetchFullToolOutput } from "@/lib/net/tool-output";
import { copyText as copyToClipboard } from "@/lib/clipboard";
import { showToast } from "@/lib/format-utils/toast";
import { sendRuntimeCommand } from "@/lib/runtime-bridge/session/session-load";
import { checkoutBranch } from "@/lib/runtime-bridge/session/checkout";
import * as conversationsModule from "@/lib/runtime-bridge/session/conversations";
import { loadSubAgentTranscript, subAgentChatKey } from "@/lib/chat/transcript/sub-agent-transcripts";
import { ELAPSED_CADENCE, formatElapsed } from "@/lib/format-utils/elapsed";
import { stripPreviewMarkdown } from "@/lib/format-utils/inline-text";
import { useNow } from "@/lib/clock/use-now";
import { SubAgentTranscript, subAgentKey } from "../cards/sub-agent-transcript";
import { LlmNodeContent } from "./llm-node-content";
import { ThinkingTranslateBar, useThinkingTranslation } from "./thinking-translate";
import { ShimmerText } from "./shimmer-text";
import { StepOrbit } from "./step-orbit";
import { useMarkdownReady } from "../bubbles/markdown";
import { MarkdownText } from "../bubbles/markdown-text";
import { MessageTimestamp } from "../bubbles/message-actions";
import { CodeRainIcon, CodeRainText, useCodeRainStyle } from "../../welcome/code-rain-style";

export { SPAWNING_TOOL_NAMES } from "./tool-group-summary";

type InlineEditDiffComponent = typeof import("./inline-edit-diff").InlineEditDiff;
let cachedInlineEditDiff: InlineEditDiffComponent | null = null;
let inlineEditDiffPromise: Promise<{ default: InlineEditDiffComponent }> | null = null;

function loadInlineEditDiff(): Promise<{ default: InlineEditDiffComponent }> {
  if (!inlineEditDiffPromise) {
    inlineEditDiffPromise = import("./inline-edit-diff")
      .then((m) => {
        cachedInlineEditDiff = m.InlineEditDiff;
        return { default: m.InlineEditDiff };
      })
      .catch((err) => {
        inlineEditDiffPromise = null;
        throw err;
      });
  }
  return inlineEditDiffPromise;
}

const LazyInlineEditDiff = lazy(loadInlineEditDiff);

function InlineEditDiffBody({
  block,
  sessionId,
  assistantMsgId,
}: {
  block: AssistantBlock;
  sessionId?: string;
  assistantMsgId?: string;
}) {
  const { text } = useTranslation();
  const Loaded = cachedInlineEditDiff;
  if (Loaded) {
    return <Loaded block={block} sessionId={sessionId} assistantMsgId={assistantMsgId} />;
  }
  return (
    <Suspense fallback={<div className="tl-inline-diff-loading">{text("Loading diff…", "正在加载差异…")}</div>}>
      <LazyInlineEditDiff block={block} sessionId={sessionId} assistantMsgId={assistantMsgId} />
    </Suspense>
  );
}

/** Commands go out as they are; a `load_session` goes through the managed
 *  session read, since the transcript applies only the reply to a read it
 *  registered. */
function wsSend(payload: unknown): void {
  sendRuntimeCommand(payload);
}

/** 高度过渡容器：复用共享双轨道 WAAPI 披露动画（components/ui/disclosure-motion.tsx），
 *  展开向下推、收起内层先行淡出并平滑抽走；关闭动画结束后卸载子树。 */
export function Collapse({ open, children }: {
  open: boolean;
  durationMs?: number;
  children: React.ReactNode;
}) {
  return (
    <MotionDrawer
      open={open}
      className="tl-collapse"
      innerClassName="tl-collapse-inner"
      slidePx={6}
      scaleFrom={0.99}
    >
      {children}
    </MotionDrawer>
  );
}

/** 时间线外壳：一行淡文字摘要 ›，点击展开竖线时间线。
 *
 *  是否默认展开取决于对话的显示方式（lib/prefs/transcript-view.ts）：普通
 *  视图收起，思考和详细视图展开。流式摘要仍以 shimmer 表示进行中；用户手动
 *  展开或收起后，本轮后续步骤、终态更新和显示方式都不覆盖该选择。
 *
 *  `label` is either a plain string or a tool-group summary
 *  (tool-group-summary.ts), which adds the red failure note and the
 *  +N −M badge. The label truncates to one line; the hover tip shows it whole. */
export function ExecutionStrip({
  label,
  streaming,
  children,
  after,
  subagentHeads,
  stopped,
  status,
  expansionId,
  parallel,
}: {
  /** Keeps the reader's open or closed choice across rebuilds of this row. */
  expansionId?: string;
  /** Multiple parallel branches share the rail with curved elbow connectors. */
  parallel?: boolean;
  label: string | ToolGroupSummary;
  /** A live state after the sentence, such as a retry (retry-status.tsx). */
  status?: React.ReactNode;
  /** The turn ended here because the user stopped it (or it was cut off):
   *  the row says so with a tag, as Claude and Codex mark a stopped step. */
  stopped?: "cancelled" | "interrupted";
  streaming?: boolean;
  children: React.ReactNode;
  /** Content that collapses with the trace but stays outside its vertical line. */
  after?: React.ReactNode;
  /** Branch heads owned by this strip, used to reopen the exact row on return. */
  subagentHeads?: Array<string | undefined>;
}) {
  // The reader's own click wins over the conversation's view.
  const view = useTranscriptViewHere();
  const codeRain = useCodeRainStyle();
  const simple = useSimpleView();
  const [chosen, setOpen] = useChosenOpen(expansionId);
  const open = chosen ?? view !== "normal";
  useRegisterToolStrip(open, setOpen);
  const { text } = useTranslation();
  const summary: ToolGroupSummary = typeof label === "string"
    ? { label, failed: 0, added: null, removed: null }
    : label;
  const failedNote = summary.failed > 0
    ? text(`${summary.failed} failed`, `${summary.failed} 个失败`)
    : "";
  const hasBadge = summary.added !== null && summary.removed !== null;
  return (
    <div
      className="tl"
      data-open={open ? "1" : "0"}
      data-parallel={parallel ? "1" : undefined}
      data-subagent-heads={subagentHeads?.filter(Boolean).join(" ") || undefined}
    >
      {/* No hover tip: the row is transcript content, not a control whose
          purpose needs explaining. */}
      <button
        type="button"
        className={summary.label && streaming && codeRain ? "tl-toggle has-code-rain" : "tl-toggle"}
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        {!summary.label ? null : streaming && codeRain
          ? <CodeRainText className="tl-label" text={summary.label} />
          : streaming ? <ShimmerText className="tl-label" text={summary.label} />
          : <span className="tl-label">{summary.label}</span>}
        {status}
        {/* The dot is its own item, so the row's gap spaces both its sides. */}
        {failedNote ? <><span className="tl-fail" aria-hidden="true">·</span><span className="tl-fail">{failedNote}</span></> : null}
        {stopped ? (
          <span className="tl-stopped">{stopped === "cancelled"
            ? text("Stopped", "已停止") : text("Interrupted", "已中断")}</span>
        ) : null}
        {hasBadge ? (
          <span className="turn-files-diff tl-diff">
            <span className="turn-files-stat is-add"><span>+</span>{summary.added}</span>
            <span className="turn-files-stat is-del"><span>−</span>{summary.removed}</span>
          </span>
        ) : null}
        <ChevronRight className="tl-chev" size={14} aria-hidden="true" />
      </button>
      <Collapse open={open}>
        <div className="tl-body">{children}</div>
        {after}
        {simple ? <ShowAllDetails /> : null}
      </Collapse>
    </div>
  );
}

/** 后端 ensure_ascii 序列化出的 \\uXXXX 转义还原成真实字符。 */
export function decodeEscapes(s: string): string {
  if (!s.includes("\\u")) return s;
  return s.replace(/\\u([0-9a-fA-F]{4})/g,
    (_, h) => String.fromCharCode(parseInt(h, 16)));
}

/** The execution tree is shared by reference and can be large; compare it
 *  by identity and serialize only the remaining fields. */
function sameDetail(a: DetailNode, b: DetailNode): boolean {
  if (a.tree_root !== b.tree_root) return false;
  return JSON.stringify({ ...a, tree_root: undefined }) === JSON.stringify({ ...b, tree_root: undefined });
}

function short(v: unknown, n = 90): string {
  let s: string;
  if (typeof v === "string") s = decodeEscapes(v);
  else {
    try { s = JSON.stringify(v); } catch { s = String(v); }
  }
  s = (s || "").replace(/\s+/g, " ").trim();
  return s.length > n ? s.slice(0, n) + "…" : s;
}

function firstLine(s: string): string {
  const t = (s || "").trim();
  const nl = t.indexOf("\n");
  return nl > 0 ? t.slice(0, nl) : t;
}

function lastLine(s: string): string {
  // From the end: a thought being written asks again with every word.
  const t = (s || "").trimEnd();
  return t.slice(t.lastIndexOf("\n") + 1);
}

/** note 是纯文本一行，markdown 标记（**、`）原样露出来很难看——摘掉。 */
function plainNote(s: string): string {
  return s.replace(/\*\*|__|`/g, "");
}

/** 单个步骤行。
 *
 *  点击语义（用户裁决 2026-07-11）：
 *  - **标题文字 = 超链接**：点标题 → 右栏 Executions 显示详情。
 *  - **行空白 / 图标 = 展开开关**：有子树切子树（默认折叠），思考行切
 *    内联全文；两者都没有的叶子行不响应。
 *  图标静态不动画；三类配色区分（思考紫 / 函数橙 / LLM 青 / 子代理绿）；
 *  可展开行在原图标外增加常驻细圆圈；每一行都有复制动作。 */
export function StepRow({
  icon,
  glyph,
  tone,
  title,
  target: givenTarget,
  note,
  noteClassName,
  error,
  running,
  done,
  meta,
  trailing,
  underHead,
  actions,
  copyText,
  detail: givenDetail,
  onOpenDetail,
  syncDetail,
  inlineBody,
  inlineBodyClass,
  subSteps,
  defaultKidsOpen,
  stateKey,
  open: openProp,
  onOpenChange,
  onHeadPrepare,
  dataMsgId,
  dataHeadId,
  expansionId,
}: {
  /** Keeps the reader's open or closed choice across rebuilds of this row. */
  expansionId?: string;
  icon: "thinking" | "function" | "llm" | "subagent";
  /** Per-tool icon; overrides the generic one for `icon`. */
  glyph?: SolarIconName;
  /** Per-tool colour family (tool-presentation.ts). */
  tone?: ToolTone;
  title: string;
  /** Identifying argument, shown as a monospace chip after the title. */
  target?: string;
  note?: React.ReactNode;
  noteClassName?: string;
  error?: boolean;
  running?: boolean;
  /** Completed cleanly — highlights the icon tile in the positive status tone. */
  done?: boolean;
  /** Muted text before the buttons (a timestamp). */
  meta?: React.ReactNode;
  /** Compact inline metadata shown before the chevron (e.g. elapsed time). */
  trailing?: React.ReactNode;
  /** Subtle live strip directly below the step head (e.g. hairline progress bar). */
  underHead?: React.ReactNode;
  /** Buttons after Copy. */
  actions?: React.ReactNode;
  copyText?: string;
  detail?: DetailNode;
  onOpenDetail?: () => void;
  /** Custom detail loaders opt in after their in-flight output request settles. */
  syncDetail?: boolean;
  inlineBody?: React.ReactNode;
  /** Static variant class(es) for `.tl-step-body` (avoids runtime `:has()` selectors). */
  inlineBodyClass?: string;
  subSteps?: React.ReactNode;
  /** 仅当前行的直接子树初始展开。 */
  defaultKidsOpen?: boolean;
  /** Optional persistent key for the inline LLM node expansion state. */
  stateKey?: string;
  /** Inline body open state owned by the caller. */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  /** Optional warm-up hook fired on pointer enter / focus of a toggleable head. */
  onHeadPrepare?: () => void;
  dataMsgId?: string;
  dataHeadId?: string;
}) {
  const view = useTranscriptViewHere();
  // The simple view: no argument chip, no parameters and output behind the title.
  const simple = useSimpleView();
  const target = simple ? undefined : givenTarget;
  const detail = simple ? undefined : givenDetail;
  const [chosen, setOpen] = useChosenOpen(expansionId);
  const open = chosen ?? stepOpenByDefault(view, icon);
  const kidsOpen = chosen ?? !!defaultKidsOpen;
  const [copied, setCopied] = useState(false);
  const { text } = useTranslation();
  const codeRain = useCodeRainStyle() && !!running;
  // A row fades in only when it arrives as work in progress. One that
  // mounts already finished (a reload, an opened group, rows regrouped
  // under a task) was there before and does not play its entrance again.
  const [arrived] = useState(!!running);
  const persistedOpen = useSessionStore((state) =>
    stateKey ? state.llmContentOpen[stateKey] : undefined,
  );
  const setPersistedOpen = useSessionStore((state) => state.setLlmContentOpen);
  const toggleable = !!subSteps || !!inlineBody;
  const expanded = subSteps ? kidsOpen : openProp !== undefined ? openProp : stateKey
    ? (persistedOpen ?? stepOpenByDefault(view, icon))
    : open;
  const copyValue = copyText ?? [title, target, typeof note === "string" ? note : ""].filter(Boolean).join(" · ");
  useEffect(() => {
    // Update the selected snapshot without changing the dock or its active tab.
    if (!detail || (onOpenDetail && !syncDetail)) return;
    const store = useSessionStore.getState();
    const current = store.detailNode;
    if (current?.path === detail.path
        && (!current.session_id || !detail.session_id || current.session_id === detail.session_id)
        && !sameDetail(current, detail)) {
      store.populateDetail(detail);
    }
  }, [detail, onOpenDetail, syncDetail]);
  function copy(e: React.MouseEvent) {
    e.stopPropagation();
    void copyToClipboard(copyValue).then((ok) => {
      if (!ok) {
        showToast(text("Could not copy", "未能复制"), { tone: "error" });
        return;
      }
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    });
  }
  function toggle() {
    if (subSteps) setOpen(!kidsOpen);
    else if (inlineBody) {
      const next = !expanded;
      if (onOpenChange) onOpenChange(next);
      else if (stateKey) setPersistedOpen(stateKey, next);
      else setOpen(next);
    }
  }
  function openDetail(e: React.MouseEvent) {
    if (!detail) return;
    e.stopPropagation();
    if (onOpenDetail) onOpenDetail();
    else useSessionStore.getState().showDetail(detail);
  }
  function onHeadKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    if (!toggleable || e.target !== e.currentTarget) return;
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      toggle();
    } else if (e.key === "ArrowRight" && !expanded) {
      e.preventDefault();
      toggle();
    } else if (e.key === "ArrowLeft" && expanded) {
      e.preventDefault();
      toggle();
    }
  }
  const glyphName: SolarIconName = glyph ?? (icon === "thinking" ? "lightbulb-bolt"
    : icon === "subagent" ? "ghost"
    : icon === "llm" ? "cpu" : "sledgehammer");
  return (
    <div
      className={"tl-step" + (expanded ? " open" : "") + (arrived ? " tl-step-new" : "")}
      data-msg-id={dataMsgId}
      data-head-id={dataHeadId}
      // The block this step draws, so a row elsewhere (Activity's task
      // tree) can scroll to it.
      data-block-id={expansionId}
    >
      <div
        className="tl-step-head"
        role={toggleable ? "button" : undefined}
        tabIndex={toggleable ? 0 : undefined}
        onClick={toggleable ? toggle : undefined}
        onKeyDown={toggleable ? onHeadKeyDown : undefined}
        onPointerEnter={toggleable ? onHeadPrepare : undefined}
        onFocus={(e) => {
          if (toggleable) onHeadPrepare?.();
          const target = e.target as HTMLElement;
          let visible = false;
          try { visible = target.matches(":focus-visible"); } catch { visible = false; }
          if (visible) e.currentTarget.setAttribute("data-focus-visible", "true");
          else e.currentTarget.removeAttribute("data-focus-visible");
        }}
        onBlur={(e) => {
          const next = e.relatedTarget as HTMLElement | null;
          if (!next || !e.currentTarget.contains(next)) {
            e.currentTarget.removeAttribute("data-focus-visible");
          }
        }}
        aria-expanded={toggleable ? expanded : undefined}
        style={toggleable ? undefined : { cursor: "default" }}
      >
        <span
          className={
            "tl-step-icon k-" + icon
            + (tone ? " t-" + tone : "")
            + (error ? " is-error" : "")
            + (running ? " is-running" : "")
            + (done && !running && !error ? " is-done" : "")
            + (toggleable ? " is-toggleable" : "")
          }
          aria-hidden="true"
        >
          {running ? <StepOrbit /> : null}
          {error && !running ? (
            <SolarIcon name="danger-triangle" size={20} motionPreset="none" />
          ) : codeRain ? (
            <CodeRainIcon size={20} />
          ) : (
            <SolarIcon name={glyphName} size={20} motionPreset="none" />
          )}
        </span>
        {detail ? (
          <button
            type="button"
            className={"tl-step-title tl-step-link" + (error ? " is-error" : "")}
            onClick={openDetail}
          >
            {codeRain ? <CodeRainText text={title} /> : title}
          </button>
        ) : (
          <span className={"tl-step-title" + (error ? " is-error" : "")}>
            {codeRain ? <CodeRainText text={title} /> : title}
          </span>
        )}
        {target ? <code className="tl-step-target">{target}</code> : null}
        {/* 不加 title：流式中 note 每个 delta 都在变，原生 tooltip 会
            钉死在视口角落变成"漂浮黑框"；全文本来就有行内展开可看。 */}
        {note ? <span className={"tl-step-note" + (noteClassName ? " " + noteClassName : "")}>{note}</span> : <span className="tl-step-note" />}
        {trailing}
        {toggleable ? <ChevronRight className="tl-step-chev op-disclosure-chev" size={14} aria-hidden="true" /> : null}
        <span className="tl-step-act">
          {meta}
          <Button
            data-technical=""
            type="button"
            variant="ghost"
            size="xs"
            className="tl-btn"
            onClick={copy}
            aria-label={copied ? text("Copied", "已复制") : text("Copy", "复制")}
          >
            {copied ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
            <span className="tl-btn-label">{copied ? text("Copied", "已复制") : text("Copy", "复制")}</span>
          </Button>
          {actions}
        </span>
      </div>
      {underHead}
      {inlineBody ? (
        <Collapse open={expanded}>
          <div className={inlineBodyClass ? `tl-step-body ${inlineBodyClass}` : "tl-step-body"}>{inlineBody}</div>
        </Collapse>
      ) : null}
      {subSteps ? (
        <Collapse open={kidsOpen}>
          <div className="tl-sub">{subSteps}</div>
        </Collapse>
      ) : null}
    </div>
  );
}

/** 思考步骤：内容轻，点行内联展开。
 *  流式中（running）note 显示**最新**一行——最近在想什么；落定后显示
 *  第一行作固定摘要。展开态的全文随 delta 向下拼接生长。 */
const ThinkingBody = memo(function ThinkingBody({ text, running }: { text: string; running?: boolean }) {
  const tr = useThinkingTranslation(text, running);
  return (
    <div>
      <ThinkingTranslateBar {...tr} />
      <MarkdownText className="chat-text" text={tr.displayText} streaming={running && tr.displayText === text} />
    </div>
  );
});

/** Where a worker restart cut the reply off and a new turn carried the work
 *  on (lib/chat/transcript/restart-continuation.ts). */
export function RestartStep() {
  const { text } = useTranslation();
  return (
    <StepRow
      icon="function"
      glyph="restart"
      tone="system"
      title={text("Worker restarted, continued", "Worker 已重启，已继续")}
    />
  );
}

export const ThinkingStep = memo(function ThinkingStep({ text: written, openAt = -1, running, expansionId }: {
  text: string;
  /** The block's place in its row while it is being written (useOpenText). */
  openAt?: number;
  running?: boolean;
  expansionId?: string;
}) {
  useMarkdownReady();
  const { text } = useTranslation();
  const thinkingText = useOpenText(written, openAt);
  if (!thinkingText) return null;
  const line = running ? lastLine(thinkingText) : firstLine(thinkingText);
  return (
    <StepRow
      icon="thinking"
      expansionId={expansionId}
      title={text("Thinking", "思考")}
      note={short(plainNote(line))}
      running={running}
      copyText={thinkingText}
      inlineBody={<ThinkingBody text={thinkingText} running={running} />}
    />
  );
});

function parseParams(input?: string): Record<string, unknown> | undefined {
  if (!input) return undefined;
  try {
    const v = JSON.parse(input);
    if (v && typeof v === "object" && !Array.isArray(v)) {
      // The runtime's task progress, not the tool's own argument.
      const { task_progress: _progress, ...params } = v as Record<string, unknown>;
      return params;
    }
    return { input: v };
  } catch {
    return { input: decodeEscapes(input) };
  }
}

/** Whole tool outputs already read, so a remounted row (a conversation
 *  opened again) shows them at once. Bounded: oldest go first. */
const fullOutputs = new Map<string, string>();
const FULL_OUTPUTS_KEPT = 64;
function rememberFullOutput(key: string, output: string): void {
  fullOutputs.delete(key);
  fullOutputs.set(key, output);
  while (fullOutputs.size > FULL_OUTPUTS_KEPT) {
    const oldest = fullOutputs.keys().next().value;
    if (oldest === undefined) break;
    fullOutputs.delete(oldest);
  }
}

/** One call as a sentence in ordinary words, for the simple view. One that has not run is named by what it would do. */
function plainCall(block: AssistantBlock, text: (en: string, zh: string) => string, sessionId?: string): string {
  const options = { text, plain: true, sessionId };
  if (callWords(block).heading) return capitalise(livePhrase([{ ...block, state: "running", reason: undefined }], options));
  const args = block.tool === "write" && block.state !== "running" ? parseToolArgs(block.input) : {};
  const path = args.file_path ?? args.path;
  // By itself a write does not say whether its file was there before.
  if (typeof path === "string" && path) return text(`Wrote ${basename(path)}`, `写入了 ${basename(path)}`);
  return summarizeToolGroup([block], options).label;
}

/** 普通函数调用步骤：点行 → 右栏详情；有子调用时图标外圈表示可展开。
 *  running：这条回复仍在进行、没有在等人，且此调用正在运行——图标外圈转动。
 *  文字一律来自调用的状态（call-state.ts）。 */
export const FunctionStep = memo(function FunctionStep({
  block,
  tree,
  running,
  sessionId,
  expansionId,
}: {
  expansionId?: string;
  block: AssistantBlock;
  tree?: TNode | null;
  running?: boolean;
  sessionId?: string;
}) {
  const fullKey = sessionId && block.message_id && (block.node_id || block.tool_call_id)
    ? `${sessionId}:${block.message_id}:${block.node_id || block.tool_call_id}` : null;
  const [fullResult, setFullResult] = useState<string | undefined>(() => (fullKey ? fullOutputs.get(fullKey) : undefined));
  const [loadingFull, setLoadingFull] = useState(false);
  // The results of a turn share a limit, so a later update can cut one this
  // card already held whole. An open detail must not shrink with it.
  const [heldResult, setHeldResult] = useState<AssistantBlock["result"]>();
  if (!block.truncated && block.result !== heldResult) setHeldResult(block.result);
  const { text } = useTranslation();
  const simple = useSimpleView();
  const stepRowId = useStepRowId();
  useMachineNames();
  const progress = useToolProgress(sessionId, block.tool_call_id, !!running);
  const words = callWords(block);
  const stands = callNote(block, text);
  const said = stands && short(stands);
  const failed = block.state === "failed";
  const error = words.tone === "error";
  const ended = !isCallOpen(block);
  const name = block.tool || "?";
  const kids = tree?.children || [];
  const result = fullResult ?? (block.truncated ? heldResult : undefined) ?? block.result;
  const view = presentTool(name, block.input, text);
  // An MCP tool's own view is the card's body, open unless the reader closed it.
  const [appChosen, setAppOpen] = useChosenOpen(expansionId);
  const app = block.mcp_app;
  // A result bounded for the model: the card shows the head of the tool's
  // own output and says how long the whole output is.
  const fullLines = block.full_output?.total_lines;
  const fullNote = block.full_output && fullResult === undefined
    ? (fullLines
      ? text(`${countText(text, fullLines)} lines · full output saved`, `共 ${countText(text, fullLines)} 行，全文已保存`)
      : text("Full output saved", "全文已保存"))
    : undefined;
  const detailStatus = loadingFull ? "running" : words.status;
  const detail: DetailNode = {
    path: `chat-tool:${block.tool_call_id || name}`,
    session_id: sessionId,
    tree_root: tree,
    name,
    status: detailStatus,
    params: parseParams(block.input),
    output: result === undefined || result === null
      ? undefined : decodeEscapes(String(result)),
    error: failed && result ? decodeEscapes(String(result)) : undefined,
  };
  async function openDetail() {
    const store = useSessionStore.getState();
    const messageId = block.message_id;
    const nodeId = block.node_id || block.tool_call_id;
    if (!(block.truncated || block.full_output) || fullResult !== undefined
        || !sessionId || !messageId || !nodeId) {
      store.showDetail(detail);
      return;
    }
    // The head already held shows at once; the whole output replaces it
    // when it arrives. A read that fails leaves the head in place.
    store.showDetail(detail);
    if (loadingFull) return;
    setLoadingFull(true);
    try {
      const response = await fetchFullToolOutput(sessionId, messageId, nodeId);
      if (response && !response.error && response.result !== undefined) {
        const full = typeof response.result === "object" ? JSON.stringify(response.result) : String(response.result);
        if (fullKey) rememberFullOutput(fullKey, full);
        setFullResult(full);
      } else {
        console.warn("full tool output read failed", { sessionId, messageId, nodeId, error: response?.error });
      }
    } catch (error) {
      console.warn("full tool output read failed", { sessionId, messageId, nodeId, error });
    } finally {
      setLoadingFull(false);
    }
  }
  if (simple) {
    // One sentence says what was done; an MCP tool's own view is content and stays.
    return (
      <StepRow
        icon="function"
        expansionId={expansionId}
        glyph={view.icon}
        tone={view.tone}
        title={plainCall(block, text, sessionId)}
        note={said ?? (failed ? text("This step did not work", "这一步没有成功") : undefined)}
        error={error}
        running={running}
        inlineBody={app
          ? <McpAppView app={app} input={block.input} sessionId={sessionId}
              viewId={block.tool_call_id} ended={ended} />
          : undefined}
        inlineBodyClass={app ? (app.prefers_border === false ? "is-mcp-app is-borderless" : "is-mcp-app") : undefined}
        open={app ? appChosen ?? true : undefined}
        onOpenChange={app ? setAppOpen : undefined}
      />
    );
  }
  const editSummary = !app && !kids.length ? inlineEditSummary(block, text) : null;
  const hasInlineDiff = Boolean(editSummary?.hasDiff);
  const reviewMsgId = block.message_id || stepRowId;
  const targetText = view.target || editSummary?.target;
  const editTrailing = hasInlineDiff && (editSummary!.added !== null || editSummary!.removed !== null) ? (
    <span className="turn-files-diff is-plain tl-edit-stats" data-technical="">
      {editSummary!.added !== null ? <span className="turn-files-stat is-add"><span>+</span>{editSummary!.added}</span> : null}
      {editSummary!.removed !== null ? <span className="turn-files-stat is-del"><span>−</span>{editSummary!.removed}</span> : null}
    </span>
  ) : undefined;
  return (
    <StepRow
      icon="function"
      expansionId={expansionId}
      glyph={view.icon}
      tone={view.tone}
      title={view.title}
      target={targetText ? short(targetText, 72) : undefined}
      note={said ?? (result !== undefined && result !== null && result !== ""
        ? short(isGuiToolCall(name, detail.params)
          ? guiResultNote(name, decodeEscapes(String(result)), detailStatus, text, detail.params)
          : summarizeResult(decodeEscapes(String(result)), text), 90)
        : progress ? short(progress, 90) : undefined)}
      error={error}
      running={running || loadingFull}
      meta={fullNote}
      trailing={editTrailing}
      copyText={JSON.stringify(
        { tool: name, input: block.input, result }, null, 2)}
      detail={detail}
      onOpenDetail={() => void openDetail()}
      syncDetail={!loadingFull}
      onHeadPrepare={hasInlineDiff ? () => { void loadInlineEditDiff().catch(() => {}); } : undefined}
      inlineBody={app && !kids.length
        ? <McpAppView app={app} input={block.input} sessionId={sessionId}
            viewId={block.tool_call_id} ended={ended} />
        : hasInlineDiff
          ? <InlineEditDiffBody block={block} sessionId={sessionId} assistantMsgId={reviewMsgId} />
          : undefined}
      inlineBodyClass={app && !kids.length
        ? (app.prefers_border === false ? "is-mcp-app is-borderless" : "is-mcp-app")
        : hasInlineDiff
          ? "is-inline-diff"
          : undefined}
      open={app && !kids.length ? appChosen ?? true : undefined}
      onOpenChange={app && !kids.length ? setAppOpen : undefined}
      subSteps={kids.length > 0
        ? kids.map((c, i) => <TreeStep key={c.path || i} node={c} sessionId={sessionId} ended={ended} />)
        : undefined}
    />
  );
});

/** Ephemeral mid-generation tool-call or SpeculativeReadPool row: renders
 *  live StepOrbit + ShimmerText using `presentTool` (including `unwrapToolSearch`)
 *  and reconciles away seamlessly by `tool_call_id` once real execution starts. */
export const PreparingStep = memo(function PreparingStep({
  entry,
}: {
  entry: ToolPreparingEntry;
}) {
  const { text } = useTranslation();
  const simple = useSimpleView();
  const effectiveInput = preparingInput(entry);
  const view = presentTool(entry.tool, effectiveInput, text);
  const targetText = view.target || entry.target_hint;
  const isSpeculative = entry.phase === "speculative_running";
  const metrics = formatPreparingMetrics(entry, text);
  const statusText = isSpeculative
    ? text("Running…", "运行中…")
    : entry.phase === "ready"
      ? (metrics ? text(`Ready · ${metrics}`, `就绪 · ${metrics}`) : text("Ready", "就绪"))
      : (metrics ? text(`Preparing · ${metrics}`, `准备中 · ${metrics}`) : text("Preparing…", "准备中…"));
  return (
    <StepRow
      icon="function"
      expansionId={`prep:${entry.tool_call_id}`}
      glyph={view.icon}
      tone={view.tone}
      title={simple ? preparingWords(entry, text) : view.title}
      target={simple ? undefined : (targetText ? short(targetText, 72) : undefined)}
      note={<ShimmerText className="tl-agent-shimmer" text={statusText} />}
      running
    />
  );
});

/** Live header label for an ExecutionStrip whose tail holds preparing or
 *  speculatively-running calls. */
export function preparingStripLabel(
  entries: readonly ToolPreparingEntry[],
  text: (en: string, zh: string) => string,
  baseLabel?: string,
): string {
  if (entries.length === 0) return baseLabel ?? text("Thinking…", "思考中…");
  let active = entries[entries.length - 1];
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    if (entries[i].phase === "speculative_running") {
      active = entries[i];
      break;
    }
  }
  const tail = `${preparingWords(active, text)}…`;
  const countSuffix = entries.length > 1
    ? text(` (${entries.length} calls)`, `（共 ${entries.length} 项）`)
    : "";
  const livePart = `${tail}${countSuffix}`;
  if (!baseLabel || baseLabel === text("Thinking…", "思考中…") || baseLabel === text("Thought", "思考")) {
    return livePart;
  }
  return `${baseLabel}${text(", ", "，")}${livePart.charAt(0).toLowerCase()}${livePart.slice(1)}`;
}

/** A web search the model's provider ran itself: "Searched the web: <query>",
 *  running while the provider searches, then its sources as links in the
 *  row's inline body. Nothing ran locally, so there is no call tree. */
export function ProviderSearchStep({
  block,
  running,
  sessionId,
  expansionId,
}: {
  expansionId?: string;
  block: AssistantBlock;
  running?: boolean;
  sessionId?: string;
}) {
  const { text } = useTranslation();
  const words = callWords(block);
  const view = presentProviderSearch(block.input, text);
  const result = block.result == null ? undefined : String(block.result);
  const sources = parseSearchSources(result);
  const failed = block.state === "failed";
  const query = searchQuery(block.input);
  const detail: DetailNode = {
    path: `chat-tool:${block.tool_call_id || "web_search"}`,
    session_id: sessionId,
    name: "web_search",
    status: words.status,
    params: query ? { query } : undefined,
    output: result,
    error: failed ? result || text("Search failed", "搜索失败") : undefined,
  };
  const note = callNote(block, text) ?? (failed
    ? (result && !sources.length ? short(result, 90) : text("Search failed", "搜索失败"))
    : sources.length === 1 ? text("1 source", "1 个来源")
    : sources.length ? text(`${sources.length} sources`, `${sources.length} 个来源`)
    : undefined);
  return (
    <StepRow
      icon="function"
      expansionId={expansionId}
      glyph={view.icon}
      tone={view.tone}
      title={view.title}
      note={note}
      error={words.tone === "error"}
      running={running}
      copyText={[view.title, ...sources.map((s) => s.title ? `${s.title} — ${s.url}` : s.url)].join("\n")}
      detail={detail}
      inlineBody={sources.length ? <SearchSourceList sources={sources} /> : undefined}
    />
  );
}

/** context_tree / caller 链节点 → 递归步骤行。点行 → 右栏详情。
 *  defaultKidsOpen 只作用于当前节点，不向后代传播。 */
export function TreeStep({ node, actions, defaultKidsOpen, sessionId, ended }: {
  node: TNode;
  actions?: React.ReactNode;
  defaultKidsOpen?: boolean;
  sessionId?: string;
  /** The call this tree belongs to is over. A node the last tree left as
   *  running (a stop keeps the tree it had) is then not drawn running. */
  ended?: boolean;
}) {
  const { text } = useTranslation();
  const simple = useSimpleView();
  // Subscribe so nested llm() block_delta updates re-render this row.
  useExecutionStreamStore((s) =>
    node.path ? s.byNodeId[node.path] : undefined,
  );
  const stream = streamPreviewForNode(node.path);
  const kids = node.children || [];
  const running = (node.status === "running" || stream.phase === "running"
      || stream.phase === "syncing")
    && !ended
    && !(node.duration_ms || node.end_time)
    && stream.phase !== "completed"
    && stream.phase !== "cancelled"
    && stream.phase !== "failed";
  const cancelled = node.status === "cancelled" || stream.phase === "cancelled";
  const isError = node.status === "error" || !!node.error || cancelled
    || stream.phase === "failed";
  const noteParts: string[] = [];
  const params = node.params
    ? Object.fromEntries(Object.entries(node.params)
        .filter(([k]) => k !== "runtime" && k !== "callback"))
    : undefined;
  // Prompt is secondary (design §12).
  const promptPreview = params && typeof params._content === "string"
    ? String(params._content)
    : undefined;
  if (promptPreview && Object.keys(params || {}).length) {
    noteParts.push(short({ prompt: promptPreview }, 48));
  } else if (params && Object.keys(params).length) {
    noteParts.push(short(params, 70));
  }
  if (node.duration_ms) {
    const ms = Math.round(node.duration_ms);
    noteParts.push(ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(ms < 10000 ? 1 : 0)}s`);
  }
  if (cancelled) noteParts.push(text("cancelled", "已取消"));
  if (stream.syncing) noteParts.push(text("resyncing…", "重新同步"));
  if (stream.attemptLabel) {
    noteParts.push(
      stream.attemptLabel === "resync"
        ? text("resyncing…", "重新同步")
        : text(`retrying (${stream.attemptLabel})`, `重试中（${stream.attemptLabel}）`),
    );
  }
  // Growing reply is primary while running; final output once terminal.
  const liveText = stream.text || node.stream_preview || "";
  const outRaw = node.error
    || (running ? (liveText || node.output || node.raw_reply) : (node.output ?? node.raw_reply ?? liveText));
  const out = (outRaw === undefined || outRaw === null
    || String(outRaw).trim() === "" || String(outRaw).trim() === "null")
    ? undefined : decodeEscapes(typeof outRaw === "object" ? JSON.stringify(outRaw) : String(outRaw));
  const reasoning = stream.reasoning || node.stream_reasoning || "";
  const detail: DetailNode = {
    path: node.path || `chat-node:${node.name || "call"}`,
    session_id: sessionId,
    name: node.name || node.node_type || "call",
    status: node.status || (isError ? "error" : "completed"),
    params,
    output: node.error ? undefined : out,
    error: node.error ? decodeEscapes(String(node.error)) : undefined,
    duration_ms: node.duration_ms,
    node_type: node.node_type,
    raw_reply: out || node.raw_reply,
    tree_root: node,
    // Foldable reasoning — opaque signatures never included in stream.reasoning.
    ...(reasoning ? { thinking: reasoning } : {}),
  };
  const isLlm = node.node_type === "exec" || node.name === "LLM";
  const guiStep = !!node.name && isGuiToolCall(node.name, params);
  if (out && !node.error && guiStep) {
    noteParts.push(short(guiResultNote(node.name!, out, node.status || "", text, params), 60));
  } else if (out && !node.error) noteParts.push("→ " + short(out, 60));
  else if (isLlm && running && reasoning && !out) {
    noteParts.push(text("thinking…", "思考中") + " · " + short(reasoning, 40));
  }
  if (isLlm && !out && !running && !isError) {
    noteParts.push(text("No text output", "无文本输出"));
  }
  const treeView = isLlm || !node.name ? undefined : presentTool(node.name, params ? JSON.stringify(params) : undefined, text);
  if (simple) {
    // A step of a program: a tool of ours by what it did, a function of the program by its name.
    const ofOurs = !!treeView && treeView.title !== node.name;
    return (
      <StepRow
        expansionId={node.path ? `node:${node.path}` : undefined}
        icon={isLlm ? "llm" : "function"}
        glyph={isLlm ? undefined : treeView?.icon}
        tone={isLlm ? undefined : treeView?.tone}
        title={isLlm ? text("Asked the model", "询问了模型")
          : ofOurs ? plainCall({ type: "tool", tool: node.name, state: "done", input: params ? JSON.stringify(params) : undefined }, text, sessionId)
          : text(`Ran ${toolWords(node.name || "").replace(/_/g, " ")}`, `运行了 ${toolWords(node.name || "").replace(/_/g, " ")}`)}
        note={cancelled ? text("Interrupted", "已中断") : isError ? text("This step did not work", "这一步没有成功") : undefined}
        error={isError}
        running={running}
        actions={actions}
        subSteps={!isLlm && kids.length > 0
          ? kids.map((c, i) => <TreeStep key={c.path || i} node={c} sessionId={sessionId} ended={ended} />)
          : undefined}
        defaultKidsOpen={defaultKidsOpen}
      />
    );
  }
  const contentBody = isLlm ? (
    <LlmNodeContent
      nodeId={node.path}
      treeRoot={node}
      fallbackText={out || null}
      fallbackThinking={reasoning || null}
    />
  ) : undefined;
  return (
    <StepRow
      expansionId={node.path ? `node:${node.path}` : undefined}
      icon={isLlm ? "llm" : "function"}
      glyph={isLlm ? undefined : treeView?.icon}
      tone={isLlm ? undefined : treeView?.tone}
      title={isLlm ? "LLM" : (guiStep ? treeView?.title : node.name) || node.node_type || "call"}
      target={guiStep && treeView?.target ? short(treeView.target, 72) : undefined}
      note={noteParts.join(" · ")}
      error={isError}
      running={running}
      actions={actions}
      copyText={isLlm ? (out || "") : JSON.stringify(
        { name: node.name, params: node.params, output: node.output ?? node.raw_reply, error: node.error },
        null, 2)}
      detail={detail}
      inlineBody={contentBody}
      stateKey={node.path ? `llm:${node.path}` : undefined}
      subSteps={!isLlm && kids.length > 0
        ? kids.map((c, i) => (
            <TreeStep key={c.path || i} node={c} sessionId={sessionId} ended={ended} />
          ))
        : undefined}
      defaultKidsOpen={defaultKidsOpen}
    />
  );
}

function subAgentStartedAtMs(card: ChatMsg): number | null {
  const rawStarted = (card.attach as { started_at?: unknown } | undefined)?.started_at;
  if (typeof rawStarted === "number" && Number.isFinite(rawStarted) && rawStarted > 0) {
    return rawStarted > 1e12 ? rawStarted : rawStarted * 1000;
  }
  const ts = card.timestamp;
  if (typeof ts === "number" && Number.isFinite(ts) && ts > 0) {
    return ts > 1e12 ? ts : ts * 1000;
  }
  return null;
}

function oneLineSummary(raw: string, maxChars: number): string {
  const firstLine = (raw || "").split(/\r?\n/).map((part) => part.trim()).find(Boolean) || "";
  if (!firstLine) return "";
  const line = stripPreviewMarkdown(firstLine).trim();
  if (!line) return "";
  return line.length > maxChars ? `${line.slice(0, maxChars - 1)}…` : line;
}

/** 子代理步骤：轮次里子代理唯一的显示处。状态在摘要位；点行内联展开它
 *  自己的对话（任务、步骤、回复，运行中实时）；Open ↗ 把主视图切到它最新
 *  的回复；运行中可取消。 */
export function SubAgentStep({ card, expansionId }: { card: ChatMsg; expansionId?: string }) {
  const { text } = useTranslation();
  const simple = useSimpleView();
  const currentSessionId = useRowSessionId();
  const view = useTranscriptViewHere();
  const [chosen, setOpen] = useChosenOpen(expansionId ?? `card:${card.id}`);
  const open = chosen ?? stepOpenByDefault(view, "subagent");
  // The agent's newest reply, from its loaded branch: later messages to the
  // agent move it past the head its spawn card recorded.
  const [tip, setTip] = useState<string | null>(null);
  const attach = card.attach || {};
  const name = (attach.label || "").trim()
    || (attach.head_id || "").slice(0, 8)
    || text("Sub-agent", "子 Agent");
  const status = attach.status;
  const running = isAgentRunning(status);
  const cancelling = status === "cancelling";
  const isError = status === "errored";
  const isCancelled = status === "cancelled";
  const isCompleted = !running && !cancelling && !isError && !isCancelled;
  const targetSessionId = attach.session_id || "";
  const targetHead = attach.head_id || "";
  const chatKey = targetSessionId ? subAgentChatKey(targetSessionId, subAgentKey(card)) : "";
  const replyId = useSessionStore((state) =>
    running && chatKey ? state.messageOrder[chatKey]?.at(-1) : undefined,
  );
  const subPreparing = useToolPreparing(
    targetSessionId || undefined,
    replyId,
    running && Boolean(targetSessionId && replyId),
    true,
  );
  const doing = useSessionStore((state) => {
    if (!running || !chatKey || !replyId) return "";
    const reply = state.rowsByView[chatKey]?.[replyId];
    if (!reply && subPreparing.length === 0) return "";
    const blocks = reply?.blocks ?? [];
    const unreconciled = filterUnreconciledPreparing(subPreparing, blocks);
    return doingWords(doingOf(blocks, { retry: reply?.retryStatus, preparing: unreconciled }), text);
  });
  const startedAtMs = subAgentStartedAtMs(card);
  const nowMs = useNow(running && startedAtMs !== null ? ELAPSED_CADENCE : null, startedAtMs ?? 0);
  const elapsed = startedAtMs !== null && running
    ? formatElapsed(Math.max(0, nowMs - startedAtMs) / 1000, text)
    : "";
  const conclusion = isCompleted ? oneLineSummary(card.content || "", 96) : "";
  const statusNote: React.ReactNode = cancelling
    ? text("cancelling…", "正在取消")
    : running
      ? <ShimmerText className="tl-agent-shimmer" text={doing || text("running…", "运行中…")} />
      : isCancelled
        ? text("cancelled", "已取消")
        : isError
          ? text("errored", "出错")
          : conclusion || text("completed", "已完成");
  // Show the agent's own conversation in the main view at its newest reply;
  // the sub-agent branch banner there leads back. While the conversation
  // runs its head cannot move, so the agent opens here in the row instead.
  async function goTo(e: React.MouseEvent) {
    e.stopPropagation();
    if (!targetSessionId) return;
    const target = tip
      || await loadSubAgentTranscript(targetSessionId, subAgentKey(card), {
        jobId: attach.job_id || undefined,
        headId: targetHead || undefined,
      })
      || targetHead;
    if (
      targetSessionId !== currentSessionId &&
      "openSessionAtBranch" in conversationsModule &&
      typeof conversationsModule.openSessionAtBranch === "function"
    ) {
      await conversationsModule.openSessionAtBranch(targetSessionId, target || undefined, {
        currentSessionId,
        split: e.metaKey || e.ctrlKey,
      });
      return;
    }
    const moved = target ? await checkoutBranch(targetSessionId, target) : { ok: false };
    if (!moved.ok) setOpen(true);
  }
  function cancel(e: React.MouseEvent) {
    e.stopPropagation();
    const executionId = attach.execution_id;
    const expectedVersion = attach.status_version;
    if (executionId && typeof expectedVersion === "number") {
      sendExecutionCancel(sendRuntimeCommand, executionId, expectedVersion);
    }
  }
  const preview = card.content || "";
  const detail: DetailNode = {
    path: `spawn:${targetHead || card.id}`,
    name: `${text("Sub-agent", "子 Agent")}: ${name}`,
    status: status || "completed",
    output: preview || undefined,
    prompt: attach.prompt,
  };
  return (
    <StepRow
      icon="subagent"
      expansionId={expansionId ?? `card:${card.id}`}
      title={`${simple ? text("Another Agent", "另一个 Agent") : text("Sub-agent", "子 Agent")}: ${name}`}
      note={statusNote}
      noteClassName={isCompleted && conclusion ? "is-done" : undefined}
      running={running}
      done={isCompleted}
      error={isError}
      trailing={elapsed ? <span className="tl-agent-elapsed">{elapsed}</span> : undefined}
      underHead={running && !open ? (
        <div className="tl-agent-progress" aria-hidden="true"><i /></div>
      ) : undefined}
      detail={detail}
      dataMsgId={card.id}
      dataHeadId={targetHead || undefined}
      open={open}
      onOpenChange={setOpen}
      inlineBody={targetSessionId
        ? <SubAgentTranscript card={card} sessionId={targetSessionId} onTip={setTip} />
        : undefined}
      meta={<MessageTimestamp timestamp={card.timestamp} />}
      actions={
        <>
          {(running || cancelling)
            && attach.execution_id
            && typeof attach.status_version === "number" ? (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="tl-btn"
              onClick={cancel}
              disabled={cancelling}
              aria-label={cancelling ? text("Cancelling…", "正在取消") : text("Cancel execution", "取消运行")}
            >
              <Square size={12} aria-hidden="true" />
              <span className="tl-btn-label">
                {cancelling
                  ? text("Cancelling…", "正在取消")
                  : text("Cancel execution", "取消运行")}
              </span>
            </Button>
          ) : null}
          {targetSessionId ? (
            <Button
              data-technical=""
              type="button"
              variant="ghost"
              size="xs"
              className="tl-btn"
              onClick={(e) => void goTo(e)}
              aria-label={text("Open", "打开对话")}
            >
              <ArrowUpRight size={12} aria-hidden="true" />
              <span className="tl-btn-label">{text("Open", "打开对话")}</span>
            </Button>
          ) : null}
        </>
      }
    />
  );
}

/** Sub-agents with no tool step of their own, as the timeline a tool-started
 *  agent draws in: one summary row, and a step per agent when opened. */
export function SubAgentStrip({ cards, streaming, sessionId, expansionId }: {
  cards: ChatMsg[];
  streaming?: boolean;
  sessionId?: string;
  expansionId?: string;
}) {
  const { text } = useTranslation();
  const plain = useSimpleView();
  const facts = spawnFacts(cards, text);
  return (
    <ExecutionStrip
      expansionId={expansionId}
      streaming={streaming}
      parallel={cards.length > 1}
      subagentHeads={facts.spawnHeads}
      label={summarizeToolGroup([], { text, plain, ...facts, sessionId })}
    >
      {cards.map((card) => <SubAgentStep key={card.id} card={card} />)}
    </ExecutionStrip>
  );
}
