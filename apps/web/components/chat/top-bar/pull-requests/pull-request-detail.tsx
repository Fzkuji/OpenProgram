"use client";

/**
 * One pull request, or merge request of GitLab, in the pull request window: description, changed files,
 * checks with their automatic repair, the conversation, the review threads, a
 * review, the merge, and closing it. Nothing in what other people wrote is
 * loaded or run (./pull-request-text.tsx).
 */
import { lazy, Suspense, useId, useState, type ReactNode } from "react";

import { OpenInEditorButton } from "@/components/files/open-in-editor";
import { SolarIcon } from "@/components/solar-icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { openInBrowser } from "@/lib/desktop/open-in-browser";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { describeProblem } from "@/lib/git/github-problems";
import { changesPage, hostWords } from "@/lib/git/hosts";
import { checksLabel, fixChecksPrompt } from "@/lib/git/pr-checks";
import {
  answerReviewPrompt, conflictPrompt, mergeState, repairNote, reviewPrompt, reviewsToSend, sortChecks, summarizeChecks,
  type LineComment, type MergeMethod, type PullRequest, type PullRequestComment, type PullRequestRepair, type ReviewThread,
} from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";

import { keptEdits, useKeptLines, useKeptText } from "./kept-text";
import { ProblemCard } from "./problem-card";
import { DescriptionForm, Prose } from "./pull-request-text";

const PullRequestFiles = lazy(() => import("./pull-request-changes").then((m) => ({ default: m.PullRequestFiles })));

/** One request to the worker; the window shows its refusal, answered here with null. */
export type Ask = <T extends object>(action: string, payload: Record<string, unknown>) => Promise<T | null>;

function Section({ title, action, children }: { title: string; action?: ReactNode; children: ReactNode }) {
  return (
    <section className="grid gap-[8px] border-t py-[12px] first:border-t-0 first:pt-0">
      <div className="flex min-h-(--ui-button-h-sm) flex-wrap items-center gap-x-[8px] gap-y-[4px]">
        <h3 className="min-w-0 flex-1 basis-[180px] truncate font-medium">{title}</h3>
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
      {row.body ? <Prose source={row.body} /> : null}
    </div>
  );
}

/** A text field that keeps what was typed until GitHub has taken it, also
 *  while the window is closed. `at` is the thread or pull request it answers. */
function Reply({ at, label, onSend }: { at: string; label: string; onSend: (body: string) => Promise<boolean> }) {
  const { text } = useTranslation();
  const [body, setBody] = useKeptText(at);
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
        className="min-h-(--ui-button-h-lg) flex-1"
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

function Thread({ thread, service, number, folder, ask, reread }: {
  thread: ReviewThread;
  service: string;
  number: number;
  /** The checkout, when the pull request's branch is checked out in it. */
  folder: string | null;
  ask: Ask;
  reread: () => Promise<void>;
}) {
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
          {thread.path ? <span className="truncate font-mono text-fs-xs">{thread.line ? `${thread.path}:${thread.line}` : thread.path}</span>
            : <span className="truncate">{text("On the whole", "针对整体")}</span>}
        </Button>
        {thread.outdated ? <Badge variant="muted">{text("outdated", "已过时")}</Badge> : null}
        {thread.resolved ? <Badge variant="success">{text("resolved", "已解决")}</Badge> : null}
        {folder && thread.path ? <OpenInEditorButton path={`${folder}/${thread.path}`} line={thread.outdated ? undefined : thread.line ?? undefined} /> : null}
        {thread.can_resolve ? (
          <Button type="button" size="xs" variant="elevated" disabled={busy} onClick={() => void resolve()}>
            {thread.resolved ? text("Reopen", "重新打开") : text("Resolve", "解决")}
          </Button>
        ) : null}
      </div>
      <MotionDrawer open={open} id={drawer} innerClassName="grid gap-[10px] border-t px-[10px] py-[8px]">
        {thread.diff ? <pre className="overflow-x-auto rounded-sm bg-muted p-[8px] font-mono text-fs-xs">{thread.diff}</pre> : null}
        {thread.comments.map((row, index) => <Written key={row.url ?? index} row={row} />)}
        {thread.comments_left_out ? (
          <p className="text-fs-xs text-text-muted">{text(`${thread.comments_left_out} later replies are on ${service}.`, `之后的 ${thread.comments_left_out} 条回复请在 ${service} 上查看。`)}</p>
        ) : null}
        {thread.can_reply ? (
          <Reply
            at={thread.id}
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

/** Approving a pull request someone else opened, asking for changes, or only
 *  sending the comments on lines, which one's own pull request can get too. */
function Review({ pull, lines, onLines, ask, reread, onDraft }: {
  pull: PullRequest;
  lines: readonly LineComment[];
  onLines: (change: (lines: LineComment[]) => LineComment[]) => void;
  ask: Ask;
  reread: () => Promise<void>;
  onDraft: (prompt: string) => void;
}) {
  const { text } = useTranslation();
  const [body, setBody] = useKeptText(`${pull.url}#review`);
  const [busy, setBusy] = useState(false);
  async function takeBack() {
    setBusy(true);
    if (await ask("git_pull_request_review", { number: pull.number, verdict: "unapprove", head: pull.head, body: "" })) await reread();
    setBusy(false);
  }
  async function send(verdict: "approve" | "request_changes" | "comment") {
    setBusy(true);
    for (const part of reviewsToSend(lines, pull.head)) {
      const last = part.head === pull.head;
      if (last && verdict === "comment" && !part.lines.length && !body.trim()) break;
      const sent = await ask<{ sent?: number; problem?: unknown }>("git_pull_request_review", {
        number: pull.number, verdict: last ? verdict : "comment", head: part.head, body: last ? body : "",
        ...(part.lines.length ? { lines: part.lines.map(({ path, line, side, body: said }) => ({ path, line, side, body: said })) } : {}),
      });
      if (!sent) { setBusy(false); return; }
      // GitLab takes the comments one by one: what it has goes, the rest stays here to be sent again.
      const gone = new Set(part.lines.slice(0, sent.problem ? sent.sent ?? 0 : part.lines.length).map((row) => row.id));
      onLines((all) => all.filter((row) => !gone.has(row.id)));
      if (sent.problem) { await reread(); setBusy(false); return; }
    }
    setBody("");
    await reread();
    setBusy(false);
  }
  return (
    <Section
      title={text("Your review", "你的审阅")}
      action={pull.own ? null : (
        <Button type="button" size="sm" variant="elevated" onClick={() => onDraft(reviewPrompt(pull, text))}>{text("Review with the agent…", "让 Agent 审阅…")}</Button>
      )}
    >
      {lines.length ? (
        <ul className="grid gap-[4px]" aria-label={text("Unsent comments on lines", "未发送的行评论")}>
          {lines.map((row) => (
            <li key={row.id} className="flex items-center gap-[8px]">
              <span className="max-w-[45%] shrink-0 truncate font-mono text-fs-xs" data-tip={`${row.path}:${row.line}`}>{`${row.path}:${row.line}`}</span>
              <span className="min-w-0 flex-1 truncate text-text-muted" data-tip={row.body}>{row.body}</span>
              {row.head !== pull.head ? <Badge variant="muted">{text("earlier commit", "较早的提交")}</Badge> : null}
              <Button type="button" size="xs" variant="ghost" disabled={busy} onClick={() => onLines((all) => all.filter((each) => each.id !== row.id))}>{text("Remove", "移除")}</Button>
            </li>
          ))}
        </ul>
      ) : null}
      <Textarea
        className="min-h-(--ui-button-h-lg)"
        rows={1}
        value={body}
        disabled={busy}
        placeholder={text("What you found…", "你的意见…")}
        aria-label={text("Your review", "你的审阅")}
        onChange={(event) => setBody(event.target.value)}
      />
      <div className="flex flex-wrap justify-end gap-[8px]">
        {lines.length || (pull.approved_by_you && body.trim()) ? (
          <Button type="button" size="sm" variant={pull.own ? "default" : "elevated"} disabled={busy} onClick={() => void send("comment")}>
            {busy ? text("Sending…", "正在发送…") : lines.length ? text(`Send ${lines.length} ${lines.length === 1 ? "comment" : "comments"}`, `发送 ${lines.length} 条评论`) : text("Send", "发送")}
          </Button>
        ) : null}
        {pull.own ? null : <>
        <Button type="button" size="sm" variant="elevated" disabled={busy || !body.trim()}
          data-tip={body.trim() ? undefined : text("Say what has to change first.", "请先写明需要修改什么。")}
          onClick={() => void send("request_changes")}>
          {text("Request changes", "要求修改")}
        </Button>
        {pull.approved_by_you ? (
          <Button type="button" size="sm" variant="elevated" disabled={busy} onClick={() => void takeBack()}>{text("Revoke approval", "撤销批准")}</Button>
        ) : (
          <Button type="button" size="sm" disabled={busy} onClick={() => void send("approve")}>
            {busy ? text("Sending…", "正在发送…") : text("Approve", "批准")}
          </Button>
        )}
        </>}
      </div>
    </Section>
  );
}

export function PullRequestDetail({ pull, repair, sessionId, folder, reading, ask, reread, onEarlier, onRepair, onState, onDraft, onOpenSession }: {
  pull: PullRequest;
  repair: PullRequestRepair | null;
  sessionId: string | null;
  folder: string | null;
  reading: boolean;
  ask: Ask;
  reread: () => Promise<void>;
  /** Read earlier review threads as well. */
  onEarlier: () => void;
  onRepair: (next: PullRequestRepair) => void;
  /** It was merged, closed or reopened. */
  onState: () => void;
  onDraft: (prompt: string) => void;
  onOpenSession: (sessionId: string) => void;
}) {
  const { text, locale } = useTranslation();
  const repairLabel = useId();
  const { isGitLab, service, one, mark, zh, gap } = hostWords(pull.host);
  const [busy, setBusy] = useState<"merge" | "repair" | "ready" | "update" | "state" | null>(null);
  const [editing, setEditing] = useState(() => Boolean(keptEdits.get(pull.url)));
  const [lines, setLines] = useKeptLines(pull.url);
  const [chosen, setChosen] = useState<MergeMethod | null>(null);
  const summary = summarizeChecks(pull.checks);
  const open = pull.state === "OPEN";
  const unresolved = pull.threads.filter((thread) => !thread.resolved).length;
  const total = pull.threads.length + pull.threads_left_out;
  const can = mergeState(pull, text);
  const method = chosen ?? pull.merge_method;
  const methodName: Record<MergeMethod, string> = {
    squash: text("Squash and merge", "压缩合并"),
    merge: pull.merge_style === "ff" ? text("Fast-forward merge", "快进合并") : text("Merge commit", "合并提交"),
    rebase: text("Rebase and merge", "变基合并"),
  };
  const counted = pull.additions !== null && pull.deletions !== null;
  const lineCounts = counted ? `, +${pull.additions} −${pull.deletions}` : "";

  async function merge(options: { when_ready?: true; cancel?: true }) {
    // Only a merge that happens now cannot be taken back.
    if (!options.when_ready && !options.cancel && !pull.merge_queue && method && !await confirmAction({
      title: text(`Merge ${mark}${pull.number} into ${pull.base}?`, `把 ${mark}${pull.number} 合并到 ${pull.base}？`),
      description: text(`${methodName[method]}: ${pull.files} files${lineCounts}. A merge cannot be undone here; on ${service} it can be reverted with another ${one}.`,
        `${methodName[method]}：${pull.files} 个文件${lineCounts.replace(", ", "，")}。合并后无法在此撤销；可以在 ${service} 上用另一个${gap}${zh}${gap}还原。`),
      confirmLabel: text("Merge", "合并"),
    })) return;
    setBusy("merge");
    const done = await ask<{ state: string }>("git_pull_request_merge", {
      number: pull.number, method, head: pull.head, ...options, ...(pull.queue || (pull.merge_queue && !options.cancel) ? { queue: true } : {}),
    });
    if (done?.state === "MERGED") onState();
    if (done) await reread();
    setBusy(null);
  }

  async function change(what: "ready" | "update", payload: Record<string, unknown>) {
    setBusy(what);
    const action = what === "ready" ? "git_pull_request_ready" : "git_pull_request_update";
    if (await ask(action, { number: pull.number, ...payload })) await reread();
    setBusy(null);
  }

  async function setOpen(next: boolean) {
    setBusy("state");
    if (await ask("git_pull_request_state", { number: pull.number, open: next })) {
      onState();
      await reread();
    }
    setBusy(null);
  }

  async function switchRepair(on: boolean) {
    setBusy("repair");
    const done = await ask<{ repair: PullRequestRepair }>("git_pull_request_repair", { number: pull.number, on, session_id: sessionId });
    if (done) onRepair(done.repair);
    setBusy(null);
  }

  const ago = (seconds: number) => formatRelativeTime(seconds, locale);
  const repairBlocked = repair?.on ? null : pull.fork
    ? text("It comes from a fork, whose branch cannot be repaired from here.", "它来自 fork，无法从这里修复它的分支。")
    : !sessionId
      ? text("Send a message first: the repair runs in a conversation.", "先发送一条消息：修复在对话中运行。")
      : null;
  const elsewhere = repair?.on && repair.session_id && repair.session_id !== sessionId ? repair.session_id : null;

  return (
    <div>
      <Section
        title={text("Description", "说明")}
        action={pull.can_edit && !editing ? (
          <Button type="button" size="sm" variant="ghost" onClick={() => setEditing(true)}>{text("Edit", "编辑")}</Button>
        ) : null}
      >
        {editing && pull.can_edit ? <DescriptionForm pull={pull} ask={ask} reread={reread} onDone={() => setEditing(false)} />
          : pull.body ? <Prose source={pull.body} />
            : <p className="text-text-muted">{text("No description.", "没有说明。")}</p>}
      </Section>

      <Section
        title={text(`Changes: ${pull.files} ${pull.files === 1 ? "file" : "files"}`, `改动：${pull.files} 个文件`)}
        action={(
          <>
            {counted ? (
              <span className="diff-badge">
                <span className="is-add"><span>+</span>{pull.additions}</span>
                <span className="is-del"><span>−</span>{pull.deletions}</span>
              </span>
            ) : null}
            <Button type="button" size="sm" variant="ghost" onClick={() => openInBrowser(changesPage(pull.url))}>{text(`On ${service}`, `在 ${service} 上`)}</Button>
          </>
        )}
      >
        {pull.files ? (
          <Suspense fallback={<p className="text-text-muted" role="status">{text("Loading…", "正在加载…")}</p>}>
            <PullRequestFiles pull={pull} ask={ask} lines={lines} onLines={open && pull.can_comment !== false ? setLines : undefined} onMoved={() => void reread()} />
          </Suspense>
        ) : null}
      </Section>

      <Section
        title={summary ? checksLabel(summary, text) : isGitLab ? text("No pipeline", "没有流水线") : text("No checks", "没有检查")}
        action={(
          <>
            {pull.pipeline?.url ? (
              <Button type="button" size="sm" variant="ghost" onClick={() => openInBrowser(pull.pipeline!.url!)}>{text("Pipeline", "流水线")}</Button>
            ) : null}
            {open && summary?.failed_count ? (
              <Button type="button" size="sm" variant="elevated" onClick={() => onDraft(fixChecksPrompt({ number: pull.number, url: pull.url, checks: summary }, text))}>
                {text("Fix with the agent…", "让 Agent 修复…")}
              </Button>
            ) : null}
          </>
        )}
      >
        {pull.checks.length ? (
          <ul className="grid max-h-[180px] gap-[2px] overflow-y-auto">
            {sortChecks(pull.checks).map((row, index) => (
              <li key={`${row.name}:${index}`} className="flex items-center gap-[8px]">
                <Badge variant={row.outcome === "failed" ? "destructive" : row.outcome === "pending" ? "warning" : "success"} dot>
                  {row.outcome === "failed" ? text("failed", "未通过") : row.outcome === "pending" ? text("running", "运行中") : text("passed", "已通过")}
                </Badge>
                <span className="min-w-0 flex-1 truncate" data-tip={row.name}>{row.name}</span>
                {row.required ? <Badge variant="muted">{text("required", "必需")}</Badge> : null}
                {row.url ? (
                  <Button type="button" variant="link" size="xs" onClick={() => openInBrowser(row.url!)}>{text("Details", "详情")}</Button>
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
              <div className="text-fs-xs text-text-muted" aria-live="polite">{repairBlocked ?? (repair ? repairNote(repair, sessionId, ago, text) : "")}</div>
              {repair?.problem ? (
                <div className="text-fs-xs text-destructive">
                  {text(`The checks could not be read: ${describeProblem(repair.problem, text).title}. It tries again every minute.`,
                    `无法读取检查：${describeProblem(repair.problem, text).title}。每分钟会重试一次。`)}
                </div>
              ) : null}
            </div>
            {elsewhere ? (
              <Button type="button" size="sm" variant="ghost" className="ml-auto" onClick={() => onOpenSession(elsewhere)}>{text("Open conversation", "打开对话")}</Button>
            ) : null}
          </div>
        ) : null}
      </Section>

      {pull.threads.length ? (
        <Section
          title={pull.threads_left_out
            ? text(`Review comments: ${unresolved} unresolved of the last ${pull.threads.length}`, `审阅评论：最近 ${pull.threads.length} 条中 ${unresolved} 条未解决`)
            : text(`Review comments: ${unresolved} unresolved of ${total}`, `审阅评论：${total} 条中 ${unresolved} 条未解决`)}
          action={open && unresolved ? (
            <Button type="button" size="sm" variant="elevated" onClick={() => onDraft(answerReviewPrompt(pull, text))}>
              {text("Work through them with the agent…", "让 Agent 处理…")}
            </Button>
          ) : null}
        >
          {!pull.threads_left_out ? null : pull.threads.length < pull.threads_limit ? (
            <Button type="button" size="sm" variant="elevated" className="justify-self-start" disabled={reading} onClick={onEarlier}>
              {reading ? text("Loading…", "正在加载…") : text(`Show earlier (${pull.threads_left_out})`, `显示更早的（${pull.threads_left_out}）`)}
            </Button>
          ) : (
            <p className="text-fs-xs text-text-muted">{text(`${pull.threads_left_out} earlier ones are on ${service}.`, `更早的 ${pull.threads_left_out} 条请在 ${service} 上查看。`)}</p>
          )}
          {pull.threads.map((thread) => (
            <Thread key={thread.id} thread={thread} service={service} number={pull.number} folder={folder} ask={ask} reread={reread} />
          ))}
        </Section>
      ) : null}

      <Section title={text("Conversation", "讨论")}>
        {pull.comments.map((row, index) => <Written key={row.url ?? index} row={row} />)}
        {pull.signed_in === false && pull.host ? (
          <ProblemCard refusal={{ error: "", code: "gl_signed_out", host: pull.host }} busy={reading} onRetry={() => void reread()} />
        ) : pull.can_comment === false ? null : (
          <Reply
            at={pull.url}
            label={text("Write a comment…", "写评论…")}
            onSend={async (body) => {
              const sent = await ask("git_pull_request_comment", { number: pull.number, body });
              if (sent) await reread();
              return Boolean(sent);
            }}
          />
        )}
      </Section>

      {open && pull.can_comment !== false && (!pull.own || lines.length) ? <Review pull={pull} lines={lines} onLines={setLines} ask={ask} reread={reread} onDraft={onDraft} /> : null}

      <Section
        title={text("Merge", "合并")}
        action={open && !pull.queue ? (
          <>
            {pull.can_edit && !pull.is_draft ? (
              <Button type="button" size="sm" variant="ghost" disabled={busy !== null} onClick={() => void change("ready", { draft: true })}>
                {text("Convert to draft", "转为草稿")}
              </Button>
            ) : null}
            {pull.can_close ? (
              <Button type="button" size="sm" variant="ghost" disabled={busy !== null} onClick={() => void setOpen(false)}
                data-tip={text("Closes it without merging. The branch stays, and it can be reopened.", "不合并而关闭。分支保留，之后可以重新打开。")}>
                {busy === "state" ? text("Closing…", "正在关闭…") : text(`Close ${one}`, `关闭${gap}${zh}`)}
              </Button>
            ) : null}
          </>
        ) : null}
      >
        {can.reason ? (
          <p className="flex items-center gap-[6px] text-text-muted" role="status">
            {pull.state === "MERGED" ? <SolarIcon name="check-circle" size={16} fit="fill" /> : null}
            {can.reason}
          </p>
        ) : null}
        <div className="flex flex-wrap items-center gap-[8px] empty:hidden">
          {pull.state === "CLOSED" && pull.can_reopen ? (
            <Button type="button" variant="elevated" disabled={busy !== null} onClick={() => void setOpen(true)}>
              {busy === "state" ? text("Reopening…", "正在重新打开…") : text(`Reopen ${one}`, `重新打开${gap}${zh}`)}
            </Button>
          ) : null}
          {open && pull.is_draft && pull.can_edit ? (
            <Button type="button" disabled={busy !== null} onClick={() => void change("ready", { draft: false })}>
              {text("Mark ready for review", "标记为可以审阅")}
            </Button>
          ) : null}
          {open && pull.can_update_branch && !pull.queue ? (
            <Button type="button" variant="elevated" disabled={busy !== null} data-tip={isGitLab
              ? text(`Puts the commits of ${pull.branch} on top of ${pull.base} on GitLab. This folder keeps the old ones: pull with rebase afterwards.`,
                `在 GitLab 上把 ${pull.branch} 的提交移到 ${pull.base} 之上。此文件夹仍是旧的提交，之后请用变基方式拉取。`)
              : text(`Merges ${pull.base} into ${pull.branch} on GitHub. This folder does not change.`, `在 GitHub 上把 ${pull.base} 合并到 ${pull.branch}，此文件夹不变。`)}
              onClick={() => void change("update", { head: pull.head })}>
              {busy === "update" ? text("Updating…", "正在更新…") : isGitLab ? text("Rebase", "变基") : text("Update branch", "更新分支")}
            </Button>
          ) : null}
          {open && !pull.fork && (pull.mergeable === "CONFLICTING" || pull.merge_state === "DIRTY") ? (
            <Button type="button" variant="elevated" onClick={() => onDraft(conflictPrompt(pull, text))}>{text("Resolve with the agent…", "让 Agent 解决…")}</Button>
          ) : null}
        </div>
        {(pull.auto_merge || pull.queue) && open ? (
          <div className="flex flex-wrap items-center gap-[8px]">
            {pull.queue ? null : <span className="min-w-0 flex-1">{text(`${service} merges it when the requirements are met.`, `满足要求后 ${service} 会自动合并。`)}</span>}
            <Button type="button" variant="elevated" disabled={busy !== null} onClick={() => void merge({ cancel: true })}>
              {pull.queue ? isGitLab ? text("Leave the merge train", "退出合并列车") : text("Leave the merge queue", "退出合并队列") : text("Cancel automatic merge", "取消自动合并")}
            </Button>
          </div>
        ) : null}
        {(method || pull.merge_queue) && (can.now || (can.whenReady && !pull.auto_merge)) ? (
          <div className="flex flex-wrap items-center gap-[8px]">
            {pull.merge_methods.length > 1 && method && !pull.merge_queue ? (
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
              {busy === "merge" ? text("Sending…", "正在发送…")
                : !can.now ? text("Merge when ready", "就绪后合并")
                  : pull.merge_queue ? isGitLab ? text("Add to the merge train", "加入合并列车") : text("Add to the merge queue", "加入合并队列") : text(`Merge into ${pull.base}`, `合并到 ${pull.base}`)}
            </Button>
            {can.now && can.whenReady && !pull.auto_merge ? (
              <Button type="button" variant="elevated" disabled={busy !== null} onClick={() => void merge({ when_ready: true })}>
                {text("Merge when the pipeline passes", "流水线通过后合并")}
              </Button>
            ) : null}
          </div>
        ) : null}
      </Section>
    </div>
  );
}
