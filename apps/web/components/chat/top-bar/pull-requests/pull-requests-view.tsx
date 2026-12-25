"use client";

/**
 * The pull requests of a folder's GitHub repository, or the merge requests of
 * its GitLab project (lib/git/hosts.ts has the words of each): the open or
 * the closed ones, one of them with its checks, comments and merge, and the
 * form of a new one. The
 * dialog of the git menu (./pull-requests-dialog.tsx) and the phone's
 * Details (components/phone/phone-details.tsx) show it; each gives the
 * elements of its title and description. It is read when it opens, after an
 * action, on Refresh and when the window comes back to the front; it does
 * not poll. The worker asks GitHub through `gh`, and a GitLab server itself
 * (websocket_actions/pull_requests.py).
 */
import { useCallback, useEffect, useRef, useState, type ComponentType, type ReactNode } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Turning } from "@/components/ui/spinner";
import { openInBrowser } from "@/lib/desktop/open-in-browser";
import { showToast } from "@/lib/format-utils/toast";
import { describeProblem, type Refusal } from "@/lib/git/github-problems";
import { capital, hostWords, type GitHost } from "@/lib/git/hosts";
import { findMachine, useMachines } from "@/lib/machines/store";
import type { PullRequest, PullRequestDraft, PullRequestFilter, PullRequestPage, PullRequestRepair } from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";

import type { KeptDraft } from "./kept-text";
import { ProblemCard } from "./problem-card";
import { PullRequestDetail, type Ask } from "./pull-request-detail";
import { PullRequestForm } from "./pull-request-form";
import { PullRequestList } from "./pull-request-list";

/** GitHub can take this long to answer a write, and a merge is two of them. */
const WAIT_MS = 100_000;
/** A push comes before the pull request. */
const CREATE_WAIT_MS = 240_000;
const WORDS_PAUSE_MS = 400;
/** Coming back to the window reads again what is older than this. */
const STALE_MS = 30_000;
const THREADS = 100;

/** The list, the form of a new pull request, or the one with this number. */
export type PullRequestPlace = "list" | "new" | number;

type Reply<T> = (T & { ok?: boolean; error?: string; code?: string; detail?: string; command?: string; host?: GitHost; verification?: Verification }) | null;
interface Verification { failures?: { checker?: string; issues?: string[] }[] }

export interface PullRequestsProps {
  path: string;
  /** The machine the folder is on, whose `gh` asks GitHub; absent for this computer. */
  machineId?: string;
  /** The top of the checkout, for opening the files of its own branch. */
  root: string | null;
  /** The folder's branch: its pull request is marked in the list. */
  branch: string | null;
  /** The service of the folder's remote, as its git status has it; until it is known, what is read says it. */
  host?: GitHost | null;
  /** The conversation the automatic repair runs in; null before the first message. */
  sessionId: string | null;
  /** What it opens with. */
  start?: PullRequestPlace;
  /** Put an instruction in the composer, unsent, and close. */
  onDraft: (prompt: string) => void;
  /** A pull request was created, merged or changed. */
  onChanged: () => void;
  onOpenSession: (sessionId: string) => void;
}

export function PullRequestsView({
  path, machineId, root, branch, host: given, sessionId, start = "list", onDraft, onChanged, onOpenSession, Title, Description, actions,
}: PullRequestsProps & {
  Title: ComponentType<{ className?: string; children: ReactNode }>;
  Description: ComponentType<{ className?: string; children: ReactNode }>;
  /** Room the frame needs at the end of the title row. */
  actions?: ReactNode;
}) {
  const { text, locale } = useTranslation();
  const machineName = useMachines((s) => findMachine(s.items, machineId)?.name || machineId);
  const [place, setPlace] = useState<PullRequestPlace>(start);
  const [which, setWhich] = useState<PullRequestFilter>("all");
  const [words, setWords] = useState("");
  const [asked, setAsked] = useState("");
  const [page, setPage] = useState<PullRequestPage | null>(null);
  const [pull, setPull] = useState<PullRequest | null>(null);
  const [repair, setRepair] = useState<PullRequestRepair | null>(null);
  const [draft, setDraft] = useState<PullRequestDraft | null>(null);
  const [reading, setReading] = useState(true);
  /** Why the page could not be read, and what refused the last action. */
  const [unread, setUnread] = useState<Refusal | null>(null);
  const [refused, setRefused] = useState<Refusal | null>(null);
  const generation = useRef(0);
  const readAt = useRef(0);
  const threads = useRef(THREADS);
  /** Rows of the list to read again, so that a refresh keeps the pages that were opened. */
  const rows = useRef(0);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  const request = useCallback(async <T extends object>(
    action: string, payload: Record<string, unknown>, replyType = action, wait = WAIT_MS,
  ): Promise<{ done: T; refusal: null } | { done: null; refusal: Refusal }> => {
    const reply: Reply<T> = await wsRequest(action, { path, ...(machineId ? { machine_id: machineId } : {}), ...payload }, replyType,
      replyType === action ? undefined : (data) => (data as { path?: string }).path === path, wait);
    if (reply?.ok) return { done: reply, refusal: null };
    if (!reply) return { done: null, refusal: { error: text("No reply from the worker.", "后端没有响应。") } };
    const failures = reply.verification?.failures?.map((row) => [row.checker, ...(row.issues ?? [])].filter(Boolean).join(": ")).join("\n");
    return { done: null, refusal: {
      error: reply.error || text("The request failed.", "请求失败。"), code: reply.code, detail: failures || reply.detail, command: reply.command, ...(reply.host ? { host: reply.host } : {}),
      ...(machineId ? { machine: machineName } : {}),
    } };
  }, [path, machineId, machineName, text]);

  const load = useCallback(async (options: { base?: string; more?: string } = {}): Promise<void> => {
    const mine = ++generation.current;
    const refusal = await (async () => {
      if (place === "list") {
        const wanted = options.more ? 0 : rows.current;
        let after = options.more;
        let count = 0;
        do {
          const { done, refusal: no } = await request<PullRequestPage>("git_pull_requests", { which, words: asked, ...(after ? { after } : {}) });
          if (!done || mine !== generation.current) return no;
          const first = !after;
          setPage((shown) => {
            if (first || !shown) return done;
            const known = new Set(shown.pulls.map((row) => row.number));
            return { ...done, pulls: [...shown.pulls, ...done.pulls.filter((row) => !known.has(row.number))] };
          });
          count += done.pulls.length;
          after = done.after ?? undefined;
        } while (after && count < wanted);
        rows.current = options.more ? rows.current + count : count;
        return null;
      }
      if (place === "new") {
        const { done, refusal: no } = await request<{ draft: PullRequestDraft }>("git_pull_request_prepare", options.base ? { base: options.base } : {});
        if (done && mine === generation.current) setDraft(done.draft);
        return no;
      }
      const { done, refusal: no } = await request<{ pull: PullRequest; repair: PullRequestRepair }>("git_pull_request", { number: place, threads: threads.current });
      if (done && mine === generation.current) {
        setPull(done.pull);
        setRepair(done.repair);
      }
      return no;
    })();
    if (mine !== generation.current) return;
    readAt.current = Date.now();
    setUnread(refusal);
    setReading(false);
  }, [place, which, asked, request]);

  const read = useCallback((options: { base?: string; more?: string } = {}) => {
    setReading(true);
    return load(options);
  }, [load]);

  // Asking for something else reads, as opening the view does.
  const question = JSON.stringify([place, which, asked, path, machineId, machineName, locale]);
  const [drawnQuestion, setDrawnQuestion] = useState(question);
  if (drawnQuestion !== question) {
    setDrawnQuestion(question);
    setReading(true);
  }
  useEffect(() => { void load(); }, [load]);

  // The words are sent once typing pauses.
  useEffect(() => {
    if (words.trim() === asked) return;
    const timer = setTimeout(() => { rows.current = 0; setAsked(words.trim()); }, WORDS_PAUSE_MS);
    return () => clearTimeout(timer);
  }, [words, asked]);

  // GitHub went on while the person was elsewhere, as after signing in with
  // `gh` in a terminal. A form being written is left alone, unless GitHub
  // could not be asked for it; what was typed in it stays then too.
  const base = draft?.base;
  const failed = Boolean(unread || (place === "new" && draft?.problem));
  useEffect(() => {
    const back = () => {
      if (failed || (place !== "new" && Date.now() - readAt.current > STALE_MS)) void read(place === "new" && base ? { base } : {});
    };
    window.addEventListener("focus", back);
    return () => window.removeEventListener("focus", back);
  }, [read, place, base, failed]);

  /** One action; its refusal is shown and answered with null. A window that
   *  was closed meanwhile says it in a toast. */
  const act = useCallback(async <T extends object>(
    action: string, payload: Record<string, unknown>, replyType?: string, wait?: number,
  ): Promise<T | null> => {
    setRefused(null);
    const { done, refusal: no } = await request<T>(action, payload, replyType, wait);
    // A review of which GitLab took only the first comments is an answer that says what refused the rest.
    const refusal = no ?? (done as { problem?: Refusal } | null)?.problem ?? null;
    if (refusal === null) return done;
    if (!mounted.current) {
      showToast(describeProblem(refusal, text).title, { tone: "error" });
      return null;
    }
    setRefused(refusal);
    if (done) return done;
    // What is shown is out of date: the commit, the checks or the base branch moved.
    if (["head_moved", "conflicts", "behind", "rules_unmet", "text_moved", "pull_not_open"].includes(refusal.code ?? "")) void read();
    return null;
  }, [request, read, text]);
  const ask: Ask = act;

  function show(next: PullRequestPlace) {
    generation.current += 1;
    threads.current = THREADS;
    setPull(null);
    setRepair(null);
    setDraft(null);
    setUnread(null);
    setRefused(null);
    setPlace(next);
  }

  async function create(made: KeptDraft): Promise<boolean> {
    const done = await act<{ url: string; number: number | null }>("git_create_pr", { ...made }, "git_pr_created", CREATE_WAIT_MS);
    if (!done) return false;
    onChanged();
    if (!mounted.current) showToast(text(`${capital(named.one)} ${named.mark}${done.number ?? ""} was created`, `已创建${named.gap}${named.zh} ${named.mark}${done.number ?? ""}`));
    else if (done.number) show(done.number);
    else { openInBrowser(done.url); show("list"); }
    return true;
  }

  const host = unread?.host ?? pull?.host ?? draft?.host ?? page?.host ?? given;
  const named = hostWords(host);
  const { service, mark, many, one, zh, zhLong, gap } = named;
  const shown = place === "list" ? page : place === "new" ? draft : pull;
  const heading = place === "list" ? text(capital(many), zhLong) : place === "new" ? text(`New ${one}`, `新建${zhLong}`)
    : pull ? `${pull.title} ${mark}${pull.number}` : `${mark}${place}`;
  const about = place === "list" ? page?.repository ?? text(`${capital(many)} of this folder's repository`, `此文件夹所在仓库的${gap}${zh}`)
    : place === "new" ? text("From this folder's branch", "来自此文件夹的分支")
      : pull ? text(`${pull.author || "deleted account"} wants to merge ${pull.branch} into ${pull.base}`, `${pull.author || "已删除的账号"} 想把 ${pull.branch} 合并到 ${pull.base}`) : "";

  return (
    <>
      <div className="flex flex-col gap-2">
        <div className="flex items-center gap-[6px]">
          {place !== "list" ? (
            <Button type="button" variant="ghost" size="icon-sm" onClick={() => show("list")} aria-label={text("Back to the list", "返回列表")}>
              <SolarIcon name="arrow-left" size={16} fit="fill" />
            </Button>
          ) : null}
          <Title className="min-w-0 flex-1 truncate leading-normal">{heading}</Title>
          {pull && pull.state !== "OPEN" ? (
            <Badge variant={pull.state === "MERGED" ? "success" : "muted"}>{pull.state === "MERGED" ? text("merged", "已合并") : text("closed", "已关闭")}</Badge>
          ) : null}
          {pull?.is_draft ? <Badge variant="muted">{text("draft", "草稿")}</Badge> : null}
          {pull ? (
            <Button type="button" variant="ghost" size="icon-sm" onClick={() => openInBrowser(pull.url)} aria-label={text(`Open on ${service}`, `在 ${service} 上打开`)}>
              <SolarIcon name="square-arrow-right-up" size={16} fit="fill" />
            </Button>
          ) : null}
          <Button type="button" variant="ghost" size="icon-sm" disabled={reading} onClick={() => void read(draft?.base ? { base: draft.base } : {})} aria-label={text("Refresh", "刷新")}>
            <Turning active={reading}><SolarIcon name="refresh" size={16} fit="fill" /></Turning>
          </Button>
          {actions}
        </div>
        <Description className="truncate">{about}</Description>
      </div>
      <div className="-mx-4 flex min-h-[120px] flex-1 flex-col gap-[12px] overflow-y-auto px-4" aria-busy={reading}>
        {refused ? <ProblemCard refusal={refused} /> : null}
        {unread ? <ProblemCard refusal={unread} busy={reading} onRetry={() => void read(draft?.base ? { base: draft.base } : {})} /> : null}
        {place === "list" && (page || !unread) ? (
          <PullRequestList
            page={page}
            host={host}
            which={which}
            words={words}
            branch={branch}
            reading={reading}
            onWhich={(next) => { rows.current = 0; setPage(null); setWhich(next); }}
            onWords={setWords}
            onOpen={show}
            onMore={() => { if (page?.after) void read({ more: page.after }); }}
            onNew={() => show("new")}
          />
        ) : null}
        {place === "new" && draft ? (
          <PullRequestForm
            key={draft.branch}
            path={path}
            machineId={machineId}
            draft={draft}
            host={host}
            reading={reading}
            onBase={(base) => void read({ base })}
            onRetry={() => void read(draft.base ? { base: draft.base } : {})}
            onCreate={create}
            onOpen={show}
            onCommit={() => onDraft(text(
              `Commit the uncommitted changes in ${path} on the branch ${draft.branch} with a clear message. Do not push.`,
              `把 ${path} 中未提交的修改提交到分支 ${draft.branch}，写清楚提交信息。不要推送。`,
            ))}
          />
        ) : null}
        {typeof place === "number" && pull ? (
          <PullRequestDetail
            key={pull.number}
            pull={pull}
            repair={repair}
            sessionId={sessionId}
            folder={root && !machineId && !pull.fork && pull.branch === branch ? root : null}
            reading={reading}
            ask={ask}
            reread={read}
            onEarlier={() => { threads.current += THREADS; void read(); }}
            onRepair={(next) => { setRepair(next); onChanged(); }}
            onState={onChanged}
            onDraft={onDraft}
            onOpenSession={onOpenSession}
          />
        ) : null}
        {reading && !shown ? (
          <p className="py-[24px] text-center text-text-muted" role="status">
            {place === "new" ? text("Reading the branch…", "正在读取分支…") : host ? text(`Asking ${service}…`, `正在向 ${service} 查询…`) : text("Loading…", "正在加载…")}
          </p>
        ) : null}
      </div>
    </>
  );
}
