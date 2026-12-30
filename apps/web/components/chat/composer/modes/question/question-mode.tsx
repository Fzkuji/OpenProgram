"use client";

import { askedTool, COMMAND_TOOLS } from "./approvals/approval-display-text";

/** Questions use a current-question panel above the composer.
 * All answers are submitted together through the existing acknowledged wait
 * command. Tool approvals retain their explicit scope and operation controls.
 */

import { lazy, Suspense, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { SolarIcon } from "@/components/solar-icons";
import { unwrapToolSearch } from "@/components/chat/messages/execution/tool-presentation";
import { ExecutionDetails, OperationCode } from "./approvals/operation-code";
import { ComputerUseApproval } from "./approvals/computer-use-approval";
import { asksAboutComputerUse } from "./approvals/computer-use-step";
import { TerminalApproval } from "./approvals/terminal-approval";
import { PlainApproval, PlainParameters } from "./approvals/plain-approval";
import { extractApprovalRulePreview } from "./approvals/saved-rule-preview";
import { callStep, callTarget } from "@/lib/computer-use/computer-use-call";
import { Badge } from "@/components/ui/badge";
import { BotGlyph } from "@/components/avatar/bot/bot-glyph";
import { subAgentShape } from "@/lib/runtime-bridge/dag/render/agent-look";
import { Checkbox } from "@/components/ui/checkbox";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { Kbd } from "@/components/ui/kbd";
import { Textarea } from "@/components/ui/textarea";
import { HoverTip } from "@/components/ui/tooltip";
import { SimpleSelect } from "@/components/ui/select";

import type { AssistantBlock, PendingDecision, AskOne, FormFieldSchema } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import { platformKeyCaps, useIsMacPlatform } from "@/lib/shortcut-keys";
import { cn } from "@/lib/utils";

import styles from "./question-mode.module.css";
import { useWaitAnswer } from "./use-wait-answer";
import { AnswerSummary } from "./answer-summary";
import { inReadersLanguage } from "@/lib/chat/decisions/decision-text";
import { useDecisionDrafts, type DecisionDraft, type DecisionAnswer } from "@/lib/chat/decisions/decision-drafts";
import { submittedAnswer } from "@/lib/chat/decisions/decision-submissions";
import approvalStyles from "../approval/approval-mode.module.css";
import formStyles from "./form-mode.module.css";

/** Wire value meaning "approved" in the approval protocol. Matches the
 *  locale-independent token the durable wait store accepts.
 *  Not user-visible — the button labels are translated separately. */
const APPROVE_ANSWER = "approve";

type ApprovalInlineEditDiffComponent = typeof import("@/components/chat/messages/execution/inline-edit-diff").InlineEditDiff;
let cachedApprovalInlineEditDiff: ApprovalInlineEditDiffComponent | null = null;
let approvalInlineEditDiffPromise: Promise<{ default: ApprovalInlineEditDiffComponent }> | null = null;

function loadApprovalInlineEditDiff(): Promise<{ default: ApprovalInlineEditDiffComponent }> {
  if (!approvalInlineEditDiffPromise) {
    approvalInlineEditDiffPromise = import("@/components/chat/messages/execution/inline-edit-diff")
      .then((m) => {
        cachedApprovalInlineEditDiff = m.InlineEditDiff;
        return { default: m.InlineEditDiff };
      })
      .catch((err) => {
        approvalInlineEditDiffPromise = null;
        throw err;
      });
  }
  return approvalInlineEditDiffPromise;
}

const LazyApprovalInlineEditDiff = lazy(loadApprovalInlineEditDiff);

const APPROVAL_DIFF_HUNK_RE = /(?:^|\n)@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@/m;

function hasEmbeddedDiffField(args: Record<string, unknown>): boolean {
  for (const key of ["unified_diff", "diff", "patch"]) {
    const val = args[key];
    if (typeof val === "string" && APPROVAL_DIFF_HUNK_RE.test(val)) return true;
  }
  return false;
}

/** Build a synthetic waiting tool block when a file-modification approval
 *  (`edit` / `write` / `apply_patch`, including proxied `tool_search(call=...)`)
 *  carries renderable diff details, keeping `inline-edit-diff` strictly lazy. */
export function approvalEditBlock(
  rawTool: string | undefined,
  rawArgs: Record<string, unknown> | undefined,
): AssistantBlock | null {
  if (!rawTool || !rawArgs) return null;
  const unwrapped = unwrapToolSearch(rawTool, rawArgs);
  const tool = unwrapped.name;
  const args = unwrapped.args;
  if (tool === "edit") {
    const hasOld = typeof args.old_string === "string";
    const hasNew = typeof args.new_string === "string";
    const hasSymbol = typeof args.symbol === "string" && args.symbol.trim().length > 0;
    const renderable = (hasOld && hasNew && args.old_string !== args.new_string)
      || (hasSymbol && hasNew && (args.new_string as string).length > 0)
      || hasEmbeddedDiffField(args);
    if (!renderable) return null;
  } else if (tool === "write") {
    const renderable = (typeof args.content === "string" && args.content.length > 0)
      || hasEmbeddedDiffField(args);
    if (!renderable) return null;
  } else if (tool === "apply_patch") {
    const patchText = (typeof args.patch === "string" && args.patch.trim())
      || (typeof args.input === "string" && args.input.trim())
      || "";
    if (!patchText) return null;
  } else {
    return null;
  }
  return {
    type: "tool",
    tool,
    input: JSON.stringify(args),
    state: "waiting",
  };
}

function ApprovalInlineEditDiff({ block }: { block: AssistantBlock }) {
  const { text } = useTranslation();
  const Loaded = cachedApprovalInlineEditDiff;
  if (Loaded) {
    return <Loaded block={block} />;
  }
  return (
    <Suspense fallback={<div className="tl-inline-diff-loading">{text("Loading diff…", "正在加载差异…")}</div>}>
      <LazyApprovalInlineEditDiff block={block} />
    </Suspense>
  );
}

export interface ApprovalQueueNav {
  /** 0-based index of the currently inspected pending approval. */
  index: number;
  /** Total pending approvals queued in this session. */
  total: number;
  onPrev: () => void;
  onNext: () => void;
}

interface QuestionModeProps {
  decision: PendingDecision;
  onResolve: (id: string) => void;
  /** Present when multiple permission approvals are queued simultaneously. */
  queue?: ApprovalQueueNav;
}

/** Wire pick for an approval card. ``session`` lasts this conversation. */
type ApprovalPick = "once" | "session" | "always" | "deny";

/** 一步（一道题）的统一形状。kind 决定 body 怎么渲染、答案怎么收集。 */
type Step =
  | { kind: "choice"; prompt: string; options: string[]; multi: boolean; allowCustom: boolean; optionDescriptions?: Record<string, string> }
  | {
      kind: "approval";
      prompt: string;
      detail?: string;
      risk?: "low" | "medium" | "high";
      allowedScopes?: string[];
      tool?: string;
      args?: Record<string, unknown>;
      reason?: string;
    }
  | { kind: "form"; prompt: string; detail?: string; schema: Record<string, FormFieldSchema> };

/** 一步的工作答案。choice → 选中集 + 自由文本；approval → 允许一次/总是允许/拒绝；
 *  form → 字段值对象。 */
type Answer = DecisionAnswer;

/** 把一个 decision 拍平成统一的 steps 数组。单题 → 1 步；ask_many → N 步。 */
function toSteps(q: PendingDecision): Step[] {
  if (q.kind === "form") {
    return [{ kind: "form", prompt: q.prompt, detail: q.detail, schema: q.schema ?? {} }];
  }
  if (q.kind === "approval") {
    return [{
      kind: "approval",
      prompt: q.prompt,
      detail: q.detail,
      risk: q.risk_level,
      allowedScopes: q.allowedScopes,
      tool: q.tool,
      args: q.args,
      reason: q.reason,
    }];
  }
  if (q.kind === "ask_many") {
    const qs: AskOne[] = q.questions ?? [];
    return qs.map((one) => ({
      kind: "choice",
      prompt: one.question_title ?? one.prompt,
      options: one.options,
      multi: one.multi,
      allowCustom: one.allow_custom,
      optionDescriptions: one.option_descriptions,
    }));
  }
  // ask / confirm —— 单题选择。
  return [{
    kind: "choice",
    prompt: q.prompt,
    options: q.options,
    multi: q.multi,
    allowCustom: q.allow_custom,
  }];
}

function seedField(f: FormFieldSchema): string | number | boolean {
  if (f.default !== undefined) return f.default;
  if (f.type === "boolean") return false;
  if (f.enum && f.enum.length) return f.enum[0];
  return "";
}

function seedAnswer(step: Step): Answer {
  if (step.kind === "choice") return { picked: new Set<string>(), custom: "" };
  if (step.kind === "approval") return { pick: null };
  const fields: Record<string, string | number | boolean> = {};
  for (const name of Object.keys(step.schema)) fields[name] = seedField(step.schema[name]);
  return { fields };
}

function stepAnswered(step: Step, a: Answer): boolean {
  if (step.kind === "choice") {
    const aa = a as { picked: Set<string>; custom: string };
    return aa.picked.size > 0 || aa.custom.trim().length > 0;
  }
  if (step.kind === "approval") return (a as { pick: unknown }).pick !== null;
  return true; // form 字段都有默认/可空，恒算已答
}

export function QuestionMode({ decision, onResolve, queue }: QuestionModeProps) {
  const { text } = useTranslation();
  const q = inReadersLanguage(decision, text);
  const isMac = useIsMacPlatform();
  const submitShortcut = platformKeyCaps("⌘ ↵", isMac);
  const [discussionPending, setDiscussionPending] = useState(false);
  const { sendAnswer, submission, answerPending, answerLocked } = useWaitAnswer(decision, onResolve);

  const steps = toSteps(q);
  const draftKey = JSON.stringify([q.sessionId, q.id]);
  const [initialDraft] = useState<DecisionDraft>(() => ({
    answers: steps.map(seedAnswer), stepIndex: 0, collapsed: false,
    discussionOpen: false, feedback: "", feedbackLocked: false,
  }));
  const draft = useDecisionDrafts(state => state.drafts[draftKey]) ?? initialDraft;
  const { answers, stepIndex, collapsed, discussionOpen, feedback, feedbackLocked } = draft;
  function updateDraft(patch: Partial<DecisionDraft>) {
    const store = useDecisionDrafts.getState();
    store.setDraft(draftKey, { ...(store.drafts[draftKey] ?? initialDraft), ...patch });
  }
  const setDiscussionOpen = (value: boolean) => updateDraft({ discussionOpen: value });
  const setFeedback = (value: string) => updateDraft({ feedback: value });
  const setFeedbackLocked = (value: boolean) => updateDraft({ feedbackLocked: value });
  // What the user writes goes to the model as the reason for declining, so
  // the model answers it in the same turn instead of a declined notice first
  // and the discussion as a separate message after it.
  async function sendDiscussion() {
    if (discussionPending || !feedback.trim()) return;
    setFeedbackLocked(true);
    setDiscussionPending(true);
    try { await sendAnswer("execution.wait.decline", feedback.trim()); } finally { setDiscussionPending(false); }
  }
  const cur = steps[stepIndex];
  const curAns = answers[stepIndex];
  const allAnswered = steps.every((step, index) => stepAnswered(step, answers[index]));
  const currentAnswered = cur && stepAnswered(cur, curAns);
  const lastStep = stepIndex === steps.length - 1;
  const patch = (index: number, next: Answer) =>
    updateDraft({ answers: answers.map((answer, key) => key === index ? next : answer) });

  function advance() {
    if (discussionPending || answerPending) return;
    if (answerLocked || lastStep) {
      if (allAnswered || answerLocked) submit();
    } else if (currentAnswered) updateDraft({ stepIndex: stepIndex + 1 });
  }

  function submit() {
    if (discussionOpen || discussionPending || answerPending) return;
    // 按原 decision kind 收集成后端期望的格式。
    if (q.kind === "form") {
      const step = steps[0] as Extract<Step, { kind: "form" }>;
      const fields = (answers[0] as { fields: Record<string, string | number | boolean> }).fields;
      const answer: Record<string, unknown> = {};
      for (const name of Object.keys(step.schema)) {
        const f = step.schema[name];
        const v = fields[name];
        if ((f.type === "integer" || f.type === "number") && typeof v === "string") {
          answer[name] = v === "" ? null : Number(v);
        } else {
          answer[name] = v;
        }
      }
      void sendAnswer("execution.wait.answer", answer);
      return;
    }
    if (q.kind === "approval") {
      const pick = (answers[0] as { pick: ApprovalPick | null }).pick;
      // ``APPROVE_ANSWER`` is a PROTOCOL value, not UI text — it must never
      // follow the user's locale: the wait store refuses other words.
      if (pick === "once") void sendAnswer("execution.wait.answer", { answer: APPROVE_ANSWER, scope: "once" });
      else if (pick === "session") void sendAnswer("execution.wait.answer", { answer: APPROVE_ANSWER, scope: "session" });
      else if (pick === "always") void sendAnswer("execution.wait.answer", { answer: APPROVE_ANSWER, scope: "always" });
      else if (pick === "deny") void sendAnswer("execution.wait.decline");
      else return;
      return;
    }
    if (q.kind === "ask_many") {
      const value = steps.map((s, i) => {
        const aa = answers[i] as { picked: Set<string>; custom: string };
        const arr = Array.from(aa.picked);
        if (aa.custom.trim()) arr.push(aa.custom.trim());
        const sc = s as Extract<Step, { kind: "choice" }>;
        return sc.multi ? arr : (arr[0] ?? "");
      });
      void sendAnswer("execution.wait.answer", value);
      return;
    }
    // ask / confirm —— 单题选择。
    const aa = answers[0] as { picked: Set<string>; custom: string };
    const arr = Array.from(aa.picked);
    if (aa.custom.trim()) arr.push(aa.custom.trim());
    const answer: string | string[] = q.multi ? arr : (arr[0] ?? "");
    void sendAnswer("execution.wait.answer", answer);
  }

  const submitLabel = answerPending ? text("Submitting…", "提交中…")
    : answerLocked ? text("Retry answer", "重试回答") : lastStep ? text("Submit", "提交") : text("Next", "下一题");

  // Shortcuts are scoped to this request. Text and IME input stay editable.
  function onKey(e: React.KeyboardEvent) {
    if (collapsed) return;
    const native = e.nativeEvent as KeyboardEvent;
    if (native.isComposing || native.keyCode === 229) return;
    const target = e.target as HTMLElement;
    if (!discussionOpen && !answerLocked && !e.ctrlKey && !e.metaKey && !e.altKey
        && /^[1-9]$/.test(e.key) && !target.closest("input, textarea, select, [contenteditable]")) {
      const option = e.currentTarget.querySelector<HTMLElement>(`[data-choice-number="${e.key}"]`);
      if (option) { e.preventDefault(); option.focus(); if (option.tagName === "BUTTON") option.click(); }
      return;
    }
    if (e.key !== "Enter" || e.shiftKey) return;
    if (discussionOpen) {
      if (e.ctrlKey || e.metaKey) { e.preventDefault(); void sendDiscussion(); }
      return;
    }
    if (cur?.kind === "approval" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      if (!answerPending && !(answerLocked && submission?.command.action !== "execution.wait.answer")) {
        patch(0, { pick: "once" });
        void sendAnswer("execution.wait.answer", { answer: APPROVE_ANSWER, scope: "once" });
      }
      return;
    }
    if (target.tagName === "TEXTAREA") return;
    if (target.closest("button") && !e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    advance();
  }

  if (!cur) return null;

  const extraScopes = cur.kind === "approval"
    ? (["session", "always"] as const).filter((scope) => cur.allowedScopes?.includes(scope))
    : [];
  const rulePreview = cur.kind === "approval"
    ? extractApprovalRulePreview({
      tool: cur.tool,
      args: cur.args,
      allowedScopes: cur.allowedScopes,
      keptRules: q.keptRules,
      reason: cur.reason,
    })
    : { rules: [], displayReason: undefined };
  const displayStep: Step = cur.kind === "approval"
    ? { ...cur, reason: rulePreview.displayReason }
    : cur;
  const showApprovalQueue = cur.kind === "approval" && Boolean(queue && queue.total > 1);

  return (
    <div className={styles.panel} data-question-card onKeyDown={onKey}>
      <div className="relative box-border flex min-h-12 shrink-0 items-center gap-2.5 px-4 py-3 max-[480px]:gap-1.5 max-[480px]:px-3 max-[480px]:py-2.5" data-fn-form-header data-decision>
        {showApprovalQueue && queue ? (
          <div
            className="flex shrink-0 items-center gap-0.5"
            role="group"
            data-approval-queue=""
            aria-label={text("Pending approvals", "待处理审批")}
          >
            <HoverTip label={text("Previous approval", "上一条审批")}>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                disabled={queue.index <= 0}
                aria-label={text("Previous approval", "上一条审批")}
                onClick={queue.onPrev}
              >
                <ChevronLeft size={14} aria-hidden="true" />
              </Button>
            </HoverTip>
            <Badge
              variant="secondary"
              data-approval-queue-count=""
              aria-label={text(
                `Approval ${queue.index + 1} of ${queue.total}`,
                `第 ${queue.index + 1} 条审批，共 ${queue.total} 条`,
              )}
            >
              {`${queue.index + 1} / ${queue.total}`}
            </Badge>
            <HoverTip label={text("Next approval", "下一条审批")}>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                disabled={queue.index >= queue.total - 1}
                aria-label={text("Next approval", "下一条审批")}
                onClick={queue.onNext}
              >
                <ChevronRight size={14} aria-hidden="true" />
              </Button>
            </HoverTip>
          </div>
        ) : !discussionOpen ? (
          <Badge variant="secondary"
            aria-label={text(`Question ${stepIndex + 1} of ${steps.length}`, `第 ${stepIndex + 1} 题，共 ${steps.length} 题`)}>
            {stepIndex + 1}/{steps.length}
          </Badge>
        ) : null}
        {q.askedBy && <Badge variant="outline" className="max-w-[45%] min-w-0 shrink" data-asked-by aria-label={text(`Asked by ${q.askedBy}`, `由 ${q.askedBy} 请求`)}>
          <BotGlyph shape={subAgentShape(q.askedBy)} size={12} className="text-[var(--folder-color)]" /><span className="truncate">{q.askedBy}</span>
        </Badge>}
        <div className="max-h-[4.5em] min-w-0 flex-1 overflow-y-auto font-sans text-fs-base font-semibold leading-normal text-text-primary [overflow-wrap:anywhere]">{discussionOpen ? (cur.kind === "approval"
          ? text("Deny with a note", "拒绝并说明") : text("Discuss this request", "讨论这个请求"))
          : cur.kind === "approval" ? text("Approval required", "需要审批") : cur.prompt}</div>
        <div className="flex shrink-0 gap-1">
          <HoverTip label={collapsed ? text("Expand request", "展开请求") : text("Collapse request", "折叠请求")}>
            <Button type="button" variant="ghost" size="icon-xs" aria-expanded={!collapsed}
              aria-label={collapsed ? text("Expand request", "展开请求") : text("Collapse request", "折叠请求")}
              onClick={() => updateDraft({ collapsed: !collapsed })}>
              <ChevronRight size={14} className={cn("op-disclosure-chev", !collapsed && "rotate-90")} aria-hidden="true" />
            </Button>
          </HoverTip>
        </div>
      </div>
      <MotionDrawer open={!collapsed} className={styles.drawer} innerClassName={styles.drawerInner}>
      {submission && <div className="px-4 pt-3 text-fs-base leading-normal text-text-secondary [overflow-wrap:anywhere]" role="status" aria-live="polite" data-answer-status={submission.status}>
        {answerPending ? text("Submitting answer…", "正在提交回答…") : submission.error}
      </div>}
      <div className={cn(styles.body, "box-border flex min-h-0 min-w-0 flex-col gap-3 overflow-y-auto px-4 pb-4 max-[480px]:px-3 max-[480px]:pb-3")} data-fn-form-body>
        {displayStep.kind === "approval" ? (
          <StepBody step={displayStep} answer={curAns} onChange={(a) => patch(0, a)} />
        ) : discussionOpen ? (
          <AnswerSummary decision={decision} answer={undefined} />
        ) : answerLocked && submittedAnswer(submission) !== undefined ? (
          <AnswerSummary decision={decision} answer={submittedAnswer(submission)} />
        ) : (
          <div className="flex min-w-0 flex-col gap-[18px]">
            {q.kind === "ask_many" && q.prompt && <div className="whitespace-pre-wrap text-fs-base leading-normal text-text-primary [overflow-wrap:anywhere]">{q.prompt}</div>}
            <fieldset key={stepIndex} disabled={discussionPending || answerLocked} className="m-0 flex min-w-0 flex-col gap-2 border-0 p-0">
              <StepBody step={cur} answer={curAns} onChange={(answer) => patch(stepIndex, answer)} />
            </fieldset>
          </div>
        )}
        {discussionOpen && (
          <label className={formStyles.field}>
            <span className="sr-only">{text("Discussion", "讨论内容")}</span>
            <Textarea className="mx-0 min-h-24 w-full resize-y" autoFocus rows={4} value={feedback} readOnly={feedbackLocked}
              onChange={(event) => setFeedback(event.target.value)}
              placeholder={cur.kind === "approval"
                ? text("Tell the Agent what to do instead, e.g. keep build/ and just run npm run build", "告诉 Agent 应该怎么做，例如：别删 build，直接 npm run build")
                : text("Add your question, concern, or a different approach…", "写下你的问题、顾虑，或希望调整的地方…")} />
            <span className={formStyles.hint}>
              {feedbackLocked && !discussionPending
                ? text("Not confirmed yet. Retry to confirm the same feedback.", "尚未确认，请重试发送同一条反馈。")
                : cur.kind === "approval"
                  ? text("This note goes to the Agent with the denial; it continues as you say.", "这条说明会随拒绝一起交给 Agent，它会按你的说明继续。")
                  : text("This goes straight to the Agent; it answers you before going on.", "这段话会直接交给 Agent，它会先回应你再继续。")}
            </span>
          </label>
        )}
      </div>
        <div className="mt-auto flex flex-none flex-wrap items-center justify-between gap-2 px-4 pt-2 pb-4 max-[480px]:px-3 max-[480px]:pb-3" role="group" aria-label={text("Decision actions", "答复操作")}>
          {cur.kind === "approval" && !discussionOpen && (
            <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
              <HoverTip label={text("Deny with a note", "拒绝并说明")}>
                <Button type="button" variant="elevated" size="icon" disabled={answerLocked}
                  onClick={() => setDiscussionOpen(true)} aria-label={text("Deny with a note", "拒绝并说明")}>
                  <SolarIcon name="chat-round-dots" size={16} aria-hidden="true" />
                </Button>
              </HoverTip>
              <Button type="button" variant="elevated" data-choice-number="2"
                aria-label={text("Deny", "拒绝")}
                disabled={answerPending || (answerLocked && submission?.command.action !== "execution.wait.decline")}
                onClick={() => { patch(0, { pick: "deny" }); void sendAnswer("execution.wait.decline"); }}>
                {text("Deny", "拒绝")}
                <Kbd aria-hidden="true">2</Kbd>
              </Button>
              {extraScopes.map((scope, idx) => {
                const scopeLabel = scope === "session" ? text("Allow this conversation", "允许此对话")
                  : text("Always allow", "始终允许");
                return (
                  <Button key={scope} type="button" variant="elevated" data-choice-number={String(idx + 3)}
                    aria-label={scopeLabel}
                    disabled={answerLocked}
                    onClick={() => { patch(0, { pick: scope }); void sendAnswer("execution.wait.answer", { answer: APPROVE_ANSWER, scope }); }}>
                    {scopeLabel}
                    <Kbd aria-hidden="true">{idx + 3}</Kbd>
                  </Button>
                );
              })}
              <Button type="button" data-choice-number="1"
                aria-label={answerPending ? text("Sending…", "提交中…") : text("Allow once", "同意")}
                disabled={answerPending || (answerLocked && submission?.command.action !== "execution.wait.answer")}
                aria-busy={answerPending}
                onClick={() => { patch(0, { pick: "once" }); void sendAnswer("execution.wait.answer", { answer: APPROVE_ANSWER, scope: "once" }); }}>
                {answerPending ? text("Sending…", "提交中…") : text("Allow once", "同意")}
                <Kbd aria-hidden="true">1</Kbd>
              </Button>
            </div>
          )}
          {cur.kind === "approval" && !discussionOpen && extraScopes.length > 0 && rulePreview.rules.length > 0 ? (
            <div
              className="flex w-full flex-wrap items-center gap-1.5 border-t border-(--border-light) pt-2"
              data-saved-rule-preview=""
            >
              <span className="shrink-0 text-fs-2xs text-text-muted">
                {extraScopes.includes("always") && extraScopes.includes("session")
                  ? text("Saves rule (conversation / always):", "允许此对话 / 始终允许将保存规则：")
                  : extraScopes.includes("always")
                    ? text("Always allow saves:", "始终允许将保存规则：")
                    : text("Allow this conversation saves:", "允许此对话将保存规则：")}
              </span>
              {rulePreview.rules.map((rule) => (
                <code
                  key={rule}
                  className="max-w-full break-all rounded-xs border border-(--border-light) bg-(--bg-secondary) px-1.5 py-0.5 font-mono text-fs-2xs leading-4 text-text-muted"
                  title={rule}
                  data-saved-rule-pattern=""
                >
                  {rule}
                </code>
              ))}
            </div>
          ) : null}
          {discussionOpen && <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
            <Button type="button" variant="elevated" disabled={feedbackLocked}
              onClick={() => setDiscussionOpen(false)}>{text("Cancel", "取消")}</Button>
            <Button type="button"
              aria-label={discussionPending ? text("Sending…", "发送中…") : feedbackLocked
                ? text("Retry", "重试") : cur.kind === "approval"
                  ? text("Deny and send", "拒绝并发送") : text("Send discussion", "发送讨论")}
              disabled={discussionPending || !feedback.trim()} aria-busy={discussionPending}
              onClick={() => void sendDiscussion()}>
              {discussionPending ? text("Sending…", "发送中…") : feedbackLocked
                ? text("Retry", "重试") : cur.kind === "approval"
                  ? text("Deny and send", "拒绝并发送") : text("Send discussion", "发送讨论")}
              <Kbd aria-hidden="true">{submitShortcut}</Kbd>
            </Button>
          </div>}
          {cur.kind !== "approval" && !discussionOpen && stepIndex > 0 && <Button type="button" variant="elevated" disabled={answerLocked || discussionPending}
            onClick={() => updateDraft({ stepIndex: stepIndex - 1 })}>{text("Back", "上一题")}</Button>}
          {cur.kind !== "approval" && !discussionOpen && <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
            <HoverTip label={text("Discuss", "先讨论")}>
              <Button type="button" variant="elevated" size="icon" disabled={answerLocked}
                onClick={() => setDiscussionOpen(true)} aria-label={text("Discuss", "先讨论")}>
                <SolarIcon name="chat-round-dots" size={16} aria-hidden="true" />
              </Button>
            </HoverTip>
            <HoverTip label={text("Skip this request without submitting answers", "跳过整组请求，不提交回答")}>
              <Button type="button" variant="elevated" disabled={answerLocked || discussionPending}
                onClick={() => void sendAnswer("execution.wait.decline")}>{text("Skip", "跳过")}</Button>
            </HoverTip>
            <Button type="button"
              onClick={advance} aria-label={submitLabel} aria-busy={answerPending}
              disabled={discussionPending || answerPending || (!answerLocked && (!currentAnswered || (lastStep && !allAnswered)))}>
              {submitLabel}<Kbd aria-hidden="true">{submitShortcut}</Kbd>
            </Button>
          </div>}
        </div>
      </MotionDrawer>
    </div>
  );
}

/** 当前步的 body —— 按 step.kind 渲染。外壳（header/底部）已统一在上面。 */
function StepBody({
  step,
  answer,
  onChange,
}: {
  step: Step;
  answer: Answer;
  onChange: (a: Answer) => void;
}) {
  const { text } = useTranslation();
  const simple = useSimpleView();
  if (step.kind === "form") {
    const fields = (answer as { fields: Record<string, string | number | boolean> }).fields;
    const setField = (name: string, v: string | number | boolean) =>
      onChange({ fields: { ...fields, [name]: v } });
    return (
      <>
        <div className={styles.prompt}>{step.prompt}</div>
        {step.detail ? <div className="max-h-40 overflow-auto whitespace-pre-wrap rounded-md border border-(--border) bg-(--bg-primary) px-2.5 py-2 font-sans text-fs-base leading-normal text-text-muted">{step.detail}</div> : null}
        <div className={formStyles.fields}>
          {Object.keys(step.schema).map((name) => {
            const f = step.schema[name];
            const label = f.title || name;
            // boolean：标签 + 勾选框同一行（标签在左、勾选框在右）；
            // 其它字段：标签在上、控件在下。
            if (f.type === "boolean") {
              return (
                <label key={name} className={formStyles.fieldRow}>
                  <span className={formStyles.label}>
                    {label}
                    {f.description ? <span className={formStyles.hint}> · {f.description}</span> : null}
                  </span>
                  <Checkbox
                    checked={Boolean(fields[name])}
                    onCheckedChange={(checked) => setField(name, checked === true)}
                  />
                </label>
              );
            }
            return (
              <label key={name} className={formStyles.field}>
                <span className={formStyles.label}>
                  {label}
                  {f.description ? <span className={formStyles.hint}> · {f.description}</span> : null}
                </span>
                {f.enum && f.enum.length ? (
                  <SimpleSelect label={label}
                    className="w-full"
                    value={String(fields[name] ?? "")}
                    onValueChange={(v) => setField(name, v)}
                    options={f.enum.map((opt) => ({ value: String(opt), label: String(opt) }))}
                  />
                ) : (
                  <Input
                    type={f.type === "integer" || f.type === "number" ? "number" : "text"}
                    value={String(fields[name])}
                    min={f.minimum}
                    max={f.maximum}
                    onChange={(e) => setField(name, e.target.value)}
                  />
                )}
              </label>
            );
          })}
        </div>
      </>
    );
  }

  // A website the user's rules ask about comes with its reason, which the general card shows.
  if (step.kind === "approval" && step.tool === "computer_use" && !step.reason && step.args) {
    const call = callTarget(step.args);
    const one = callStep(step.args);
    if (asksAboutComputerUse(call, one)) {
      return <ComputerUseApproval args={one} target={call} allowedScopes={step.allowedScopes} />;
    }
  }
  if (step.kind === "approval" && step.tool === "terminal_use" && step.args) {
    return (
      <>
        {simple && step.args.action === "input"
          ? <PlainApproval tool="terminal_use" args={step.args} outsideSandbox={false} allowedScopes={step.allowedScopes} /> : null}
        <TerminalApproval args={step.args} reason={step.reason} />
      </>
    );
  }
  if (step.kind === "approval") {
    const { tool: asked, outsideSandbox } = askedTool(step.tool);
    const unwrapped = unwrapToolSearch(asked, step.args ?? {});
    const tool = unwrapped.name;
    const effectiveArgs = unwrapped.proxied ? unwrapped.args : step.args;
    const command = COMMAND_TOOLS.includes(tool) && typeof effectiveArgs?.command === "string"
      ? effectiveArgs.command
      : tool === "write_stdin" && typeof effectiveArgs?.chars === "string" ? effectiveArgs.chars : null;
    const editBlock = !command ? approvalEditBlock(asked, step.args) : null;
    return (
      <>
        <div className={styles.prompt}>{step.prompt}</div>
        {simple ? <PlainApproval tool={tool} args={effectiveArgs} outsideSandbox={outsideSandbox} allowedScopes={step.allowedScopes} /> : null}
        {command ? <OperationCode value={command} language="bash" /> : null}
        {editBlock ? <ApprovalInlineEditDiff block={editBlock} /> : null}
        {/* Why it is asked, the rules a longer yes keeps, and what else allowing it opens, above what it asks for. */}
        {step.reason ? <pre className={approvalStyles.summary}>{step.reason}</pre> : null}
        {step.args && Object.keys(step.args).length > 0 ? (
          command || editBlock || simple ? (
            <>
            {command || editBlock ? null : <PlainParameters args={effectiveArgs ?? step.args} />}
            <ExecutionDetails label={text("Execution details", "查看执行详情")}>
              <OperationCode value={JSON.stringify(step.args, null, 2)} language="json" />
            </ExecutionDetails>
            </>
          ) : <OperationCode value={JSON.stringify(step.args, null, 2)} language="json" />
        ) : step.detail ? <OperationCode value={step.detail} language="text" /> : null}
      </>
    );
  }

  // choice —— 选项 + 可选自由文本。
  const aa = answer as { picked: Set<string>; custom: string };
  const toggle = (opt: string) => {
    if (step.multi) {
      const next = new Set(aa.picked);
      if (next.has(opt)) next.delete(opt); else next.add(opt);
      onChange({ picked: next, custom: aa.custom });
    } else {
      // 单选：点已选的 → 取消；点别的 → 切换。
      onChange({ picked: aa.picked.has(opt) ? new Set() : new Set([opt]), custom: "" });
    }
  };
  return (
    <>
      {step.multi && <div className="leading-normal text-text-secondary">{text("Select one or more", "可选择一项或多项")}</div>}
      {step.options.length > 0 ? (
        <div className={styles.options}>
          {step.options.map((opt, index) => (
            <Button
              key={opt}
              type="button"
              variant="elevated"
              className="h-auto min-h-10 w-full justify-between gap-4 py-2.5 text-left font-normal whitespace-pre-wrap"
              aria-pressed={aa.picked.has(opt)} aria-label={opt} data-choice-number={index + 1}
              onClick={() => toggle(opt)}
            >
              <span className="flex min-w-0 flex-col gap-0.5">
                <span className="font-medium text-text-primary">{opt}</span>
                {step.optionDescriptions && Object.hasOwn(step.optionDescriptions, opt)
                  && typeof step.optionDescriptions[opt] === "string"
                  && <span className="leading-normal text-text-secondary">{step.optionDescriptions[opt]}</span>}
              </span>
              <Kbd aria-hidden="true">{index + 1}</Kbd>
            </Button>
          ))}
        </div>
      ) : null}
      {step.allowCustom ? (
        <label className="flex flex-col gap-2">
          {step.options.length > 0 && <span className="flex justify-between gap-3 text-fs-base">
            {text("Other", "其他")}<Kbd aria-hidden="true">{step.options.length + 1}</Kbd>
          </span>}
        <Input
          value={aa.custom}
          aria-label={step.prompt} data-choice-number={step.options.length + 1}
          placeholder={step.options.length
            ? text("Type your own answer here", "输入自定义回答")
            : text("Type your answer…", "输入你的回答…")}
          onChange={(e) => {
            const custom = e.target.value;
            // 打字进自由文本时清掉单选已选项（避免两个答案打架）。
            const picked = !step.multi && aa.picked.size ? new Set<string>() : aa.picked;
            onChange({ picked, custom });
          }}
        />
        </label>
      ) : null}
    </>
  );
}
