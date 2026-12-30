"use client";

/** The protected form: what the person types here goes into a page's field or
 * a command, and into nothing else. The values live in this component until
 * they are sent; they are in no store, draft or receipt.
 */

import { useEffect, useRef, useState } from "react";
import { ChevronRight } from "lucide-react";
import { SolarIcon } from "@/components/solar-icons";
import { BotGlyph } from "@/components/avatar/bot/bot-glyph";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { SecretInput } from "@/components/ui/secret-input";
import { HoverTip } from "@/components/ui/tooltip";
import { sendSecureInput } from "@/lib/chat/decisions/secure-input";
import { isPlainConnection } from "@/lib/net/plain-connection";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import type { SecureFormField } from "@/lib/net/ws/wire.generated";
import { subAgentShape } from "@/lib/runtime-bridge/dag/render/agent-look";
import type { PendingDecision } from "@/lib/session-store";
import { cn } from "@/lib/utils";

import formStyles from "./form-mode.module.css";
import styles from "./question-mode.module.css";
import { useWaitAnswer } from "./use-wait-answer";

/** Whether the person is in the middle of typing somewhere else. */
function typingElsewhere(): boolean {
  const active = document.activeElement;
  if (active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement) return Boolean(active.value);
  return active instanceof HTMLElement && active.isContentEditable && Boolean(active.textContent?.trim());
}

export function SecureForm({ decision: q, onResolve }: {
  decision: PendingDecision;
  onResolve: (id: string) => void;
}) {
  const { text } = useTranslation();
  const [values, setValues] = useState<Record<string, string>>({});
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState("");
  const [collapsed, setCollapsed] = useState(false);
  const panel = useRef<HTMLDivElement>(null);
  const { sendAnswer, submission, answerPending } = useWaitAnswer(q, onResolve);
  const form = q.secureForm;
  const fields: SecureFormField[] = form?.fields ?? [];
  const command = form?.target === "command";
  const busy = sending || answerPending;
  const complete = fields.length > 0 && fields.every((field) => values[field.name]);

  // The composer sends what is typed into it to the agent, so the caret goes
  // to the form when it appears, unless something is being typed already.
  useEffect(() => {
    if (!typingElsewhere()) panel.current?.querySelector<HTMLInputElement>("input")?.focus({ preventScroll: true });
  }, []);

  async function send() {
    if (busy || !complete) return;
    setSending(true);
    setProblem("");
    let result: Awaited<ReturnType<typeof sendSecureInput>>;
    try {
      result = await sendSecureInput(q, values, text);
    } finally { setSending(false); }
    if (result.state === "filled") return;
    if (result.state === "over") {
      setValues({});
      showToast(result.message, { tone: "error" });
      onResolve(q.id);
      return;
    }
    setProblem(result.message);
  }

  function onKey(event: React.KeyboardEvent<HTMLDivElement>) {
    if (event.key !== "Enter" || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
    if (!(event.target instanceof HTMLInputElement)) return;
    event.preventDefault();
    const inputs = [...event.currentTarget.querySelectorAll<HTMLInputElement>("input")];
    const next = inputs.slice(inputs.indexOf(event.target) + 1).find((input) => !input.value);
    if (next) next.focus();
    else void send();
  }

  const labelOf = (field: SecureFormField) => field.label || (
    field.kind === "code" ? text("One-time code", "一次性验证码") : field.kind === "pin" ? "PIN"
      : field.kind === "password" ? text("Password", "密码") : text("Text", "文字"));
  const closes = dateText(text, q.expiresAt, "time");
  const expand = collapsed ? text("Expand request", "展开请求") : text("Collapse request", "折叠请求");
  const error = problem || (submission && !answerPending ? submission.error : "");

  return (
    <div ref={panel} className={styles.panel} data-question-card data-secure-form onKeyDown={onKey}>
      <div className="relative box-border flex min-h-12 shrink-0 items-center gap-2.5 px-4 py-3 max-[480px]:gap-1.5 max-[480px]:px-3 max-[480px]:py-2.5" data-fn-form-header data-decision>
        <SolarIcon name="shield-check" size={16} aria-hidden="true" />
        {q.askedBy && <Badge variant="outline" className="max-w-[45%] min-w-0 shrink" data-asked-by aria-label={text(`Asked by ${q.askedBy}`, `由 ${q.askedBy} 请求`)}>
          <BotGlyph shape={subAgentShape(q.askedBy)} size={12} className="text-[var(--folder-color)]" /><span className="truncate">{q.askedBy}</span>
        </Badge>}
        <div className="max-h-[4.5em] min-w-0 flex-1 overflow-y-auto font-sans text-fs-base font-semibold leading-normal text-text-primary [overflow-wrap:anywhere]">{command
          ? text("Protected form for a command", "命令的受保护表单")
          : text(`Protected form for ${form?.site ?? ""}`, `${form?.site ?? ""} 的受保护表单`)}</div>
        <div className="flex shrink-0 gap-1">
          <HoverTip label={expand}>
            <Button type="button" variant="ghost" size="icon-xs" aria-expanded={!collapsed} aria-label={expand}
              onClick={() => setCollapsed(!collapsed)}>
              <ChevronRight size={14} className={cn("op-disclosure-chev", !collapsed && "rotate-90")} aria-hidden="true" />
            </Button>
          </HoverTip>
        </div>
      </div>
      <MotionDrawer open={!collapsed} className={styles.drawer} innerClassName={styles.drawerInner}>
        <div className={cn(styles.body, "box-border flex min-h-0 min-w-0 flex-col gap-3 overflow-y-auto px-4 pb-4 max-[480px]:px-3 max-[480px]:pb-3")} data-fn-form-body>
          {form?.reason && <div className="whitespace-pre-wrap text-fs-base leading-normal text-text-primary [overflow-wrap:anywhere]">{text(`The agent's reason: ${form.reason}`, `Agent 给出的原因：${form.reason}`)}</div>}
          <div className="max-h-40 overflow-auto whitespace-pre-wrap rounded-md border border-(--border) bg-(--bg-primary) px-2.5 py-2 font-sans text-fs-base leading-normal text-text-muted [overflow-wrap:anywhere]" data-secure-target>
            {command ? <>
              <div className="font-mono">{form?.command}</div>
              {form?.asks && <div className="font-mono">{form.asks}</div>}
            </> : <>
              <div>{text(`Address: ${form?.address ?? ""}`, `地址：${form?.address ?? ""}`)}</div>
              {form?.embedded_in && <div>{text(`In a frame of: ${form.embedded_in}`, `嵌入在此页面的框架中：${form.embedded_in}`)}</div>}
              {form?.title && <div>{text(`Page title: ${form.title}`, `页面标题：${form.title}`)}</div>}
            </>}
          </div>
          {form?.insecure && <div className="text-[var(--accent-red)]" role="note">{text(
            "This page is not encrypted (http). Others on the network can read what you enter.",
            "这个页面没有加密（http），同一网络中的其他人可能读到你输入的内容。")}</div>}
          {isPlainConnection() && <div className="text-[var(--accent-red)]" role="note">{text(
            "Your own connection to OpenProgram is not encrypted (http). Others on this network can read what you enter. Open OpenProgram on the computer or over Anywhere instead.",
            "你到 OpenProgram 的连接没有加密（http），同一网络中的其他人可能读到你输入的内容。请改为在电脑上打开，或通过“任何地方”打开 OpenProgram。")}</div>}
          {form?.local && <div role="note">{text(
            "A program on this computer serves this page, not a website. It gets what you enter, also if the agent started it.",
            "这个页面由本机上的程序提供，不是网站。你输入的内容会交给该程序，即使它是 Agent 启动的。")}</div>}
          <fieldset disabled={busy} className={cn(formStyles.fields, "m-0 border-0 p-0")}>
            {fields.map((field) => {
              const shared = {
                value: values[field.name] ?? "", maxLength: field.max_length,
                // Also for a password: browsers offer to store what is typed into a
                // password field, and this one is of another website.
                autoComplete: "one-time-code",
                onChange: (event: React.ChangeEvent<HTMLInputElement>) =>
                  setValues((held) => ({ ...held, [field.name]: event.target.value })),
              };
              return <label key={field.name} className={formStyles.field}>
                <span className={formStyles.label}>{labelOf(field)}</span>
                {field.kind === "text"
                  ? <Input type="text" {...shared} autoComplete="off" autoCapitalize="none" spellCheck={false} />
                  : <SecretInput {...shared} ending={false} inputMode={field.kind === "password" ? undefined : field.kind === "pin" ? "numeric" : "text"} />}
              </label>;
            })}
          </fieldset>
          <div className={formStyles.hint}>{command
            ? text("Goes only into this command, followed by Enter. The agent, this conversation and the logs do not get it, and it is not saved.",
              "只会输入到这个命令并按回车。Agent、本对话和日志都不会得到它，也不会保存。")
            : text("Goes only into this page's fields. The agent, this conversation and the logs do not get it, and it is not saved.",
              "只会填入这个页面的输入框。Agent、本对话和日志都不会得到它，也不会保存。")}
            {closes && ` ${text(`Open until ${closes}.`, `${closes} 前有效。`)}`}</div>
          {error && <div role="alert" className="text-[var(--accent-red)]">{error}</div>}
        </div>
        <div className="mt-auto flex flex-none flex-wrap items-center justify-between gap-2 px-4 pt-2 pb-4 max-[480px]:px-3 max-[480px]:pb-3" role="group" aria-label={text("Decision actions", "答复操作")}>
          <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
            <Button type="button" variant="elevated" disabled={busy}
              onClick={() => { setValues({}); void sendAnswer("execution.wait.decline"); }}>{text("Cancel", "取消")}</Button>
            <Button type="button" aria-busy={sending} disabled={busy || !complete} onClick={() => void send()}>
              {sending ? text("Filling in…", "正在填入…") : command ? text("Enter it", "输入") : text("Fill in", "填入")}
            </Button>
          </div>
        </div>
      </MotionDrawer>
    </div>
  );
}
