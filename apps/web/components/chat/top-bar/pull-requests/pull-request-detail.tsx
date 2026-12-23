"use client";

/**
 * One pull request in the pull request window: description, checks with their
 * automatic repair, the conversation, the review threads and the merge.
 * What other people wrote is shown as plain text: nothing in it is loaded or run.
 */
import { useId, useState, type ReactNode } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { checksLabel, fixChecksPrompt } from "@/lib/git/pr-checks";
import {
  answerReviewPrompt, mergeState, sortChecks, summarizeChecks,
  type MergeMethod, type PullRequest, type PullRequestComment, type PullRequestRepair, type ReviewThread,
} from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";

/** One request to the worker; the window shows its refusal, answered here with null. */
export type Ask = <T extends object>(action: string, payload: Record<string, unknown>) => Promise<T | null>;

export function openOnGitHub(url: string) {
  const bridge = desktopBridge();
  if (bridge) bridge.openExternal(url);
  else window.open(url, "_blank", "noopener,noreferrer");
}

function Section({ title, action, children }: { title: string; action?: ReactNode; children: ReactNode }) {
  return (
    <section className="grid gap-[8px] border-t py-[12px] first:border-t-0 first:pt-0">
      <div className="flex min-h-[28px] items-center gap-[8px]">
        <h3 className="min-w-0 flex-1 truncate font-medium">{title}</h3>
        {action}
      </div>
      {children}
    </section>
  );
}

function Written({ row }: { row: PullRequestComment }) {
  const { text, locale } = useTranslation();
  const review = row.review === "APPROVED" ? <Badge variant="success">{text("approved", "已批准")}</Badge>
    : row.review === "CHANGES_REQUESTED" ? <Badge variant="warning">{text("changes requested", "要求修改")}</Badge> : null;
  return (
    <div className="grid gap-[2px]">
      <div className="flex items-center gap-[6px] text-fs-xs text-text-muted">
        <span className="font-medium text-text-primary">{row.author || text("deleted account", "已删除的账号")}</span>
        {row.at ? <span>{formatRelativeTime(Date.parse(row.at) / 1000, locale)}</span> : null}
        {review}
      </div>
      {row.body ? <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{row.body}</p> : null}
    </div>
  );
}

/** A text field that keeps what was typed until GitHub has taken it. */
function Reply({ label, onSend }: { label: string; onSend: (body: string) => Promise<boolean> }) {
  const { text } = useTranslation();
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  async function send() {
    if (busy || !body.trim()) return;
    setBusy(true);
    if (await onSend(body)) setBody("");
    setBusy(false);
  }
  return (
    <form className="flex items-end gap-[8px]" onSubmit={(event) => { event.preventDefault(); void send(); }}>
      <Textarea
        className="min-h-[32px] flex-1"
        rows={1}
        value={body}
        disabled={busy}
        placeholder={label}
        aria-label={label}
        onChange={(event) => setBody(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); void send(); }
        }}
      />
      <Button type="submit" size="sm" variant="elevated" disabled={busy || !body.trim()}>
        {busy ? text("Sending…", "正在发送…") : text("Send", "发送")}
      </Button>
    </form>
  );
}

function Thread({ thread, number, ask, reread }: { thread: ReviewThread; number: number; ask: Ask; reread: () => Promise<void> }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(!thread.resolved);
  const [busy, setBusy] = useState(false);
  const drawer = useId();
  async function resolve() {
    setBusy(true);
    const done = await ask<{ resolved: boolean }>("git_pull_request_thread", { number, thread: thread.id, resolved: !thread.resolved });
    if (done) {
      setOpen(!done.resolved);
      await reread();
    }
    setBusy(false);
  }
  return (
    <div className="rounded-md border">
      <div className="flex items-center gap-[8px] px-[10px] py-[6px]">
        <Button type="button" variant="ghost" size="sm" className="min-w-0 flex-1 justify-start px-0" aria-expanded={open} aria-controls={drawer} onClick={() => setOpen((v) => !v)}>
          <span className="truncate font-mono text-fs-xs">{thread.line ? `${thread.path}:${thread.line}` : thread.path}</span>
        </Button>
        {thread.outdated ? <Badge variant="muted">{text("outdated", "已过时")}</Badge> : null}
        {thread.resolved ? <Badge variant="success">{text("resolved", "已解决")}</Badge> : null}
        {thread.can_resolve ? (
          <Button type="button" size="xs" variant="elevated" disabled={busy} onClick={() => void resolve()}>
            {thread.resolved ? text("Reopen", "重新打开") : text("Resolve", "解决")}
          </Button>
        ) : null}
      </div>
      <MotionDrawer open={open} id={drawer} innerClassName="grid gap-[10px] border-t px-[10px] py-[8px]">
        {thread.diff ? <pre className="overflow-x-auto rounded-sm bg-muted p-[8px] font-mono text-fs-xs">{thread.diff}</pre> : null}
        {thread.comments.map((row, index) => <Written key={row.url ?? index} row={row} />)}
        {thread.can_reply ? (
          <Reply
            label={text("Reply…", "回复…")}
            onSend={async (body) => {
              const sent = await ask("git_pull_request_comment", { number, thread: thread.id, body });
              if (sent) await reread();
              return Boolean(sent);
            }}
          />
        ) : null}
      </MotionDrawer>
    </div>
  );
}

export function PullRequestDetail({ pull, repair, sessionId, ask, reread, onRepair, onMerged, onDraft }: {
  pull: PullRequest;
  repair: PullRequestRepair | null;
  sessionId: string | null;
  ask: Ask;
  reread: () => Promise<void>;
  onRepair: (next: PullRequestRepair) => void;
  onMerged: () => void;
  onDraft: (prompt: string) => void;
}) {
  const { text } = useTranslation();
  const repairLabel = useId();
  const [busy, setBusy] = useState<"merge" | "repair" | null>(null);
  const [chosen, setChosen] = useState<MergeMethod | null>(null);
  const summary = summarizeChecks(pull.checks);
  const open = pull.state === "OPEN";
  const unresolved = pull.threads.filter((thread) => !thread.resolved).length;
  const can = mergeState(pull, text);
  const method = chosen ?? pull.merge_method;
  const methodName: Record<MergeMethod, string> = {
    squash: text("Squash and merge", "压缩合并"),
    merge: text("Merge commit", "合并提交"),
    rebase: text("Rebase and merge", "变基合并"),
  };

  async function merge(options: { when_ready?: true; cancel?: true }) {
    setBusy("merge");
    const done = await ask<{ state: string }>("git_pull_request_merge", { number: pull.number, method, head: pull.head, ...options });
    if (done?.state === "MERGED") onMerged();
    if (done) await reread();
    setBusy(null);
  }

  async function switchRepair(on: boolean) {
    setBusy("repair");
    const done = await ask<{ repair: PullRequestRepair }>("git_pull_request_repair", { number: pull.number, on, session_id: sessionId });
    if (done) onRepair(done.repair);
    setBusy(null);
  }

  const repairBlocked = pull.fork
    ? text("It comes from a fork, whose branch cannot be repaired from here.", "它来自 fork，无法从这里修复它的分支。")
    : !sessionId && !repair?.on
      ? text("Send a message first: the repair runs in a conversation.", "先发送一条消息：修复在对话中运行。")
      : null;
  const repairNote = repairBlocked
    ?? (repair?.status === "escalated"
      ? text(`Ended: checks still failed after ${repair.attempts} attempts. Switch it on to try again.`, `已结束：尝试 ${repair.attempts} 次后检查仍未通过。重新开启可再次尝试。`)
      : repair?.on && repair.session_id && repair.session_id !== sessionId
        ? text(`On in another conversation · ${repair.attempts} of ${repair.max_attempts} attempts`, `已在另一个对话中开启 · 已尝试 ${repair.attempts}/${repair.max_attempts} 次`)
        : repair?.on
          ? text(`On in this conversation · ${repair.attempts} of ${repair.max_attempts} attempts`, `已在此对话中开启 · 已尝试 ${repair.attempts}/${repair.max_attempts} 次`)
          : text("When checks of a new commit fail, the agent in this conversation corrects the cause and pushes, up to 3 times.",
            "新提交的检查未通过时，此对话中的 agent 会修复原因并推送，最多 3 次。"));

  return (
    <div>
      <Section
        title={text("Description", "说明")}
        action={(
          <span className="diff-badge">
            <span className="is-add"><span>+</span>{pull.additions}</span>
            <span className="is-del"><span>−</span>{pull.deletions}</span>
          </span>
        )}
      >
        <p className={pull.body ? "whitespace-pre-wrap [overflow-wrap:anywhere]" : "text-text-muted"}>
          {pull.body || text("No description.", "没有说明。")}
        </p>
      </Section>

      <Section
        title={summary ? checksLabel(summary, text) : text("No checks", "没有检查")}
        action={open && summary?.failed_count ? (
          <Button type="button" size="sm" variant="elevated" onClick={() => onDraft(fixChecksPrompt({ number: pull.number, url: pull.url, checks: summary }, text))}>
            {text("Fix with the agent…", "让 agent 修复…")}
          </Button>
        ) : null}
      >
        {pull.checks.length ? (
          <ul className="grid max-h-[180px] gap-[2px] overflow-y-auto">
            {sortChecks(pull.checks).map((row, index) => (
              <li key={`${row.name}:${index}`} className="flex items-center gap-[8px]">
                <Badge variant={row.outcome === "failed" ? "destructive" : row.outcome === "pending" ? "warning" : "success"} dot>
                  {row.outcome === "failed" ? text("failed", "未通过") : row.outcome === "pending" ? text("running", "运行中") : text("passed", "已通过")}
                </Badge>
                <span className="min-w-0 flex-1 truncate">{row.name}</span>
                {row.url ? (
                  <Button type="button" variant="link" size="xs" onClick={() => openOnGitHub(row.url!)}>{text("Details", "详情")}</Button>
                ) : null}
              </li>
            ))}
          </ul>
        ) : null}
        {open ? (
          <div className="flex items-start gap-[10px]">
            <Switch
              className="mt-[2px]"
              checked={Boolean(repair?.on)}
              disabled={busy === "repair" || Boolean(repairBlocked) || !repair}
              onCheckedChange={(on) => void switchRepair(on)}
              aria-labelledby={repairLabel}
            />
            <div className="min-w-0">
              <div id={repairLabel}>{text("Repair failed checks automatically", "自动修复未通过的检查")}</div>
              <div className="text-fs-xs text-text-muted">{repairNote}</div>
            </div>
          </div>
        ) : null}
      </Section>

      {pull.threads.length ? (
        <Section
          title={text(`Review comments: ${unresolved} unresolved of ${pull.threads.length}`, `审阅评论：${pull.threads.length} 条中 ${unresolved} 条未解决`)}
          action={open && unresolved ? (
            <Button type="button" size="sm" variant="elevated" onClick={() => onDraft(answerReviewPrompt(pull, text))}>
              {text("Work through them with the agent…", "让 agent 处理…")}
            </Button>
          ) : null}
        >
          {pull.threads.map((thread) => (
            <Thread key={thread.id} thread={thread} number={pull.number} ask={ask} reread={reread} />
          ))}
          {pull.threads_left_out ? (
            <p className="text-fs-xs text-text-muted">{text(`${pull.threads_left_out} earlier ones are on GitHub.`, `更早的 ${pull.threads_left_out} 条请在 GitHub 上查看。`)}</p>
          ) : null}
        </Section>
      ) : null}

      <Section title={text("Conversation", "讨论")}>
        {pull.comments.map((row, index) => <Written key={row.url ?? index} row={row} />)}
        <Reply
          label={text("Write a comment…", "写评论…")}
          onSend={async (body) => {
            const sent = await ask("git_pull_request_comment", { number: pull.number, body });
            if (sent) await reread();
            return Boolean(sent);
          }}
        />
      </Section>

      <Section title={text("Merge", "合并")}>
        {can.reason ? (
          <p className="flex items-center gap-[6px] text-text-muted">
            {pull.state === "MERGED" ? <SolarIcon name="check-circle" size={16} fit="fill" /> : null}
            {can.reason}
          </p>
        ) : null}
        {pull.auto_merge && open ? (
          <div className="flex flex-wrap items-center gap-[8px]">
            <span className="min-w-0 flex-1">{text("GitHub merges it when the requirements are met.", "满足要求后 GitHub 会自动合并。")}</span>
            <Button type="button" variant="elevated" disabled={busy !== null} onClick={() => void merge({ cancel: true })}>
              {text("Cancel automatic merge", "取消自动合并")}
            </Button>
          </div>
        ) : null}
        {method && (can.now || (can.whenReady && !pull.auto_merge)) ? (
          <div className="flex flex-wrap items-center gap-[8px]">
            {pull.merge_methods.length > 1 ? (
              <SimpleSelect<MergeMethod>
                className="w-[180px]"
                value={method}
                onValueChange={setChosen}
                disabled={busy !== null}
                aria-label={text("How to merge", "合并方式")}
                options={pull.merge_methods.map((value) => ({ value, label: methodName[value] }))}
              />
            ) : null}
            <Button type="button" disabled={busy !== null} onClick={() => void merge(can.now ? {} : { when_ready: true })}>
              {busy === "merge" ? text("Merging…", "正在合并…")
                : can.now ? text(`Merge into ${pull.base}`, `合并到 ${pull.base}`) : text("Merge when ready", "就绪后合并")}
            </Button>
          </div>
        ) : null}
      </Section>
    </div>
  );
}
