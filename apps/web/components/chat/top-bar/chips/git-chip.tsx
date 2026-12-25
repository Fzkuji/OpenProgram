"use client";

/**
 * GitChip — the git half of a folder pill in the composer's environment row.
 *
 * Rendered inside its folder's pill (FOLDER_PILL: the project chip, or one
 * working folder chip) as the right-hand segment when that folder is
 * inside a Git checkout. The segment shows the branch (last path segment)
 * and the folder's uncommitted +N −N as a diff badge, which the row's
 * tightest squeeze level reduces to a half-green, half-red dot; its menu:
 *
 *   * opens the folder's uncommitted changes in Review (workspace scope),
 *     and says how many more files the checkout has changed around it,
 *   * switches or creates a branch — in place when the checkout is clean,
 *     in a new worktree beside the repository when it has uncommitted
 *     changes, so nothing in the checkout moves (`onUseFolder` decides
 *     what moving onto a worktree means: a draft re-points its project,
 *     a working folder is replaced, a frozen main folder adds the
 *     worktree as an extra working folder). A folder inside the
 *     repository stays that folder in the worktree,
 *   * when an in-place switch would overwrite changes, explains which
 *     files and offers the worktree route or carrying the changes over
 *     (stash, switch, pop) instead of showing git's refusal raw,
 *   * opens the window of the repository's pull requests: at the form of a
 *     new one, at the branch's own one, or at the list
 *     (../pull-requests/pull-requests-dialog.tsx); or hands "commit and
 *     open a PR" to the agent when there are uncommitted changes. A
 *     missing `gh` or sign-in is explained in that window.
 *
 * A folder on a machine that keeps its own files (an SSH host, a WSL
 * distribution) is read by the git there (`machineId`), and its pull
 * requests are asked of GitHub by the `gh` there. A remote on a GitLab server
 * has merge requests in the same places, with GitLab's words; for Bitbucket
 * and Azure DevOps the menu says that they are not supported and opens the
 * branch's page (`status.host`, lib/git/hosts.ts).
 *
 * A repository that git does not open because it belongs to another user,
 * as on a network share, keeps its segment: the menu then says why and has
 * the command that allows it, to copy. Nothing here changes git's settings.
 *
 * State is read on demand — on mount, when the menu opens, when a turn
 * ends, when the window regains focus and after any pill's mutation —
 * never polled. The pill's own read leaves out what only the menu shows; the
 * branch's pull request comes from GitHub and is a request of its own, so
 * the menu does not wait for it. Folders sharing one checkout show a single pill
 * (git-chip-registry).
 */
import { lazy, Suspense, useCallback, useEffect, useId, useMemo, useRef, useState, type ComponentProps, type KeyboardEvent } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { addToDraft } from "@/lib/chat/add-to-draft";
import { useSessionStore } from "@/lib/session-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { folderName } from "@/lib/files/prose-file-paths";
import { cn } from "@/lib/utils";
import { useBoundChat } from "../bound-chat";
import { notifyGitChanged, useGitRepoClaim, usePullRequestsOpener } from "./git-chip-registry";
import { GROUP_LABEL, MENU_PANEL, MENU_SEPARATOR, MENU_TAG, itemCls } from "@/components/ui/menu/menu-styles";
import { checksLabel, fixChecksPrompt, type PrChecks } from "@/lib/git/pr-checks";
import type { Refusal } from "@/lib/git/github-problems";
import { openInBrowser } from "@/lib/desktop/open-in-browser";
import { capital, hostWords, isSupportedHost, type GitHost } from "@/lib/git/hosts";
import type { PullRequestRepair } from "@/lib/git/pull-requests";
import { findMachine, useMachines } from "@/lib/machines/store";
import { shellPart } from "@/components/shell-part";
import type { PullRequestPlace } from "../pull-requests/pull-requests-view";

const ProblemCard = shellPart(() => import("../pull-requests/problem-card").then((m) => m.ProblemCard));
const ProblemTitle = shellPart(() => import("../pull-requests/problem-card").then((m) => m.ProblemTitle));
const PullRequestsDialog = lazy(() => import("../pull-requests/pull-requests-dialog").then((m) => ({ default: m.PullRequestsDialog })));

/** Each folder's git status as last read, so a chip drawn again shows it at once. */
const gitStatusRead = new Map<string, GitFolderStatus>();

/** A refusal from the worker, with the structured bits the menu acts on. */
interface GitMenuError {
  message: string;
  /** "overwrite": a switch would clobber `files`; "stash_conflict": carried changes stayed in the stash. */
  code?: string;
  files?: string[];
  /** git's own output, shown on request. */
  detail?: string;
  /** The switch that was refused, so the error card can retry it another way. */
  attempt?: { branch: string; create: boolean };
}

type BranchMode = "switch" | "worktree";

/** A row of the menu that does something. A blocked one stays reachable with
 *  the keyboard, so that its hint can say why. */
function MenuAction({ className, blocked, ...props }: ComponentProps<"button"> & { blocked?: boolean }) {
  return (
    <button
      type="button"
      aria-disabled={blocked || undefined}
      className={cn(itemCls(false), "w-full text-left outline-none focus-visible:bg-accent focus-visible:text-text-bright", className)}
      {...props}
    />
  );
}

/** Up and Down go through the rows and the search field of the menu. */
function moveInMenu(event: KeyboardEvent<HTMLElement>) {
  if ((event.key !== "ArrowDown" && event.key !== "ArrowUp") || event.nativeEvent.isComposing) return;
  const stops = [...event.currentTarget.querySelectorAll<HTMLElement>("button, input")];
  const at = stops.indexOf(event.target as HTMLElement);
  const next = stops[at + (event.key === "ArrowDown" ? 1 : -1)];
  if (!next) return;
  event.preventDefault();
  next.focus();
}

export interface GitWorktree {
  path: string;
  /** This same folder in that worktree; its top where the branch lacks it. */
  folder: string;
  branch: string | null;
  detached: boolean;
  is_main: boolean;
  is_current: boolean;
}

export interface GitFolderStatus {
  path: string;
  is_repo: boolean;
  /** Git did not finish, or with a `code` refuses the repository. */
  error?: string;
  code?: string;
  detail?: string;
  command?: string;
  root?: string;
  repo_name?: string;
  branch?: string | null;
  head?: string | null;
  upstream?: string | null;
  ahead?: number;
  behind?: number;
  /** The folder's own files, as Review lists them; `outside` counts the
   *  changed files elsewhere in the checkout. */
  changes?: {
    files: number; untracked: number; conflicts: number; insertions: number; deletions: number; outside?: number;
  };
  is_worktree?: boolean;
  /** Read on another machine. */
  remote?: boolean;
  /** From here on what only the menu shows: absent until it is read. */
  worktrees?: GitWorktree[];
  default_branch?: string | null;
  has_remote?: boolean;
  /** The service `origin` is on. */
  host?: GitHost;
  gh_available?: boolean;
  /** `gh` or `glab` would take its token from macOS' keychain: it runs as the person asks only. */
  gh_asks_keychain?: boolean;
  branches?: string[];
  pr?: {
    number?: number; url: string; state?: string; title?: string; isDraft?: boolean;
    checks?: PrChecks | null;
    /** Its automatic repair, where that is on or ended without success. */
    repair?: PullRequestRepair;
  } | null;
  /** Why GitHub could not be asked for `pr`. */
  pr_problem?: Refusal | null;
}

export function GitChip({
  path,
  machineId,
  order,
  onUseFolder,
  useFolderLabel,
}: {
  /** The folder this pill describes; null renders nothing. */
  path: string | null;
  /** The machine whose git reads the folder; absent for this computer. */
  machineId?: string;
  /** Claim order among pills on one checkout: project 0, working folders 1+. */
  order: number;
  /** Move this folder slot onto another worktree path. */
  onUseFolder?: (path: string) => void | Promise<void>;
  /** Menu wording for onUseFolder (e.g. "Add as working folder"). */
  useFolderLabel?: { en: string; zh: string };
}) {
  const { text } = useTranslation();
  const id = useId();
  const { sessionId, chatKey } = useBoundChat();
  const openReviewTab = useCenterTabs((s) => s.openReviewTab);
  const running = useSessionStore((s) => (sessionId ? Boolean(s.runningTasks?.[sessionId]) : false));
  const readKey = machineId ? `${machineId}\u0000${path}` : path ?? "";
  const place = useMemo(() => (machineId ? { path, machine_id: machineId } : { path }), [machineId, path]);
  const [status, setStatus] = useState<GitFolderStatus | null>(() => (path ? gitStatusRead.get(readKey) ?? null : null));
  const [open, setOpen] = useState(false);
  const [pullsOpen, setPullsOpen] = useState<PullRequestPlace | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<GitMenuError | null>(null);
  const [showDetail, setShowDetail] = useState(false);
  const [query, setQuery] = useState("");
  const generation = useRef(0);
  const searchField = useRef<HTMLInputElement>(null);

  /** Take in a new read. What it leaves out stays as read before: the menu's
   *  facts of this repository, and the pull request of this branch. A read
   *  git did not finish leaves all of it. */
  const show = useCallback((read: GitFolderStatus) => {
    if (read.is_repo && read.error && !read.code) return;
    setStatus((prev) => {
      const next = prev && read.root && prev.root === read.root
        ? {
          ...prev, ...read, pr: read.pr ?? (prev.branch === read.branch ? prev.pr : undefined),
          pr_problem: prev.branch === read.branch ? prev.pr_problem : null,
        }
        : read;
      if (path) gitStatusRead.set(readKey, next);
      return next;
    });
  }, [path, readKey]);

  const readPr = useCallback(async (read: GitFolderStatus, asked: boolean) => {
    if (!path) return;
    const found = await wsRequest<{ pr: GitFolderStatus["pr"]; asks_keychain?: boolean; problem?: Refusal }>(
      "git_folder_pull_request", { ...place, branch: read.branch, ...(asked ? { asked } : {}) }, "git_folder_pull_request",
    );
    if (found?.pr === undefined || found.asks_keychain) return;
    setStatus((prev) => {
      if (prev?.path !== read.path || prev.branch !== read.branch) return prev;
      // A pull request that could not be looked up may be there all the same.
      const next = { ...prev, pr: found.problem ? prev.pr : found.pr, pr_problem: found.problem ?? null };
      gitStatusRead.set(readKey, next);
      return next;
    });
  }, [path, place, readKey]);

  const refresh = useCallback(async (full = false) => {
    if (!path) return;
    const mine = ++generation.current;
    const data = await wsRequest<{ path: string; status: GitFolderStatus }>(
      "git_folder_status", { ...place, include_branches: full }, "git_folder_status",
    );
    const read = data?.status;
    if (mine !== generation.current || !read) return;
    show(read);
    if (!full || !read.branch || !read.has_remote || !read.gh_available || read.gh_asks_keychain) return;
    await readPr(read, false);
  }, [path, place, show, readPr]);

  // The folder read before (another conversation in it, this chip drawn
  // again) shows at once; the read below brings it up to date.
  useEffect(() => {
    setStatus(path ? gitStatusRead.get(readKey) ?? null : null);
    void refresh();
  }, [refresh, path, readKey]);

  // A turn just ended: the agent may have edited, committed or switched.
  const wasRunning = useRef(running);
  useEffect(() => {
    if (wasRunning.current && !running) void refresh(open);
    wasRunning.current = running;
  }, [running, refresh, open]);

  useEffect(() => {
    const onChanged = (event: Event) => {
      const root = (event as CustomEvent<{ root?: string | null }>).detail?.root;
      if (!root || root === status?.root) void refresh(open);
    };
    const onFocus = () => void refresh(open);
    const onProject = () => void refresh();
    window.addEventListener("op:git-changed", onChanged);
    window.addEventListener("focus", onFocus);
    window.addEventListener("project-changed", onProject);
    return () => {
      window.removeEventListener("op:git-changed", onChanged);
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("project-changed", onProject);
    };
  }, [refresh, open, status?.root]);

  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  const blocked = Boolean(status?.is_repo && status.code);
  const machineName = useMachines((s) => findMachine(s.items, machineId)?.name || machineId);
  const visible = useGitRepoClaim(id, status?.is_repo ? status.root ?? null : null, order, machineId);
  const openPullList = useCallback(() => { setOpen(false); setPullsOpen("list"); }, []);
  // Until the menu is read it is not known whether there is a remote; the window then says so.
  usePullRequestsOpener(id, chatKey, order, visible && !blocked && status?.is_repo && status.has_remote !== false && isSupportedHost(status.host) ? openPullList : null);

  function onOpenChange(next: boolean) {
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
      setError(null);
      setShowDetail(false);
      setQuery("");
      void refresh(true);
    }
    setOpen(next);
  }

  function fail(err: GitMenuError) {
    setShowDetail(false);
    setError(err);
  }

  async function run<T extends { ok: boolean; error?: string | null; code?: string; files?: string[]; detail?: string }>(
    label: string,
    action: string,
    payload: Record<string, unknown>,
    responseType: string,
    timeoutMs: number,
  ): Promise<T | null> {
    setBusy(label);
    setError(null);
    const reply = await wsRequest<T & { path: string }>(
      action, { ...place, ...payload }, responseType, (d) => d.path === path, timeoutMs,
    );
    setBusy(null);
    // It may have changed the checkout all the same: a carried switch whose
    // changes conflict is on the new branch, a push may precede gh's refusal.
    if (!reply?.ok) notifyGitChanged(status?.root);
    if (!reply) {
      fail({ message: text("No reply from the worker.", "后端没有响应。") });
      return null;
    }
    if (!reply.ok) {
      fail({
        message: reply.error || text("The git command failed.", "git 命令失败。"),
        code: reply.code,
        files: reply.files,
        detail: reply.detail,
        attempt: action === "git_switch_branch" ? { branch: String(payload.branch), create: Boolean(payload.create) } : undefined,
      });
      return null;
    }
    return reply;
  }

  async function switchBranch(branch: string, create: boolean, carry = false) {
    const reply = await run<{ ok: boolean; error?: string; status?: GitFolderStatus }>(
      create ? "create" : branch, "git_switch_branch", { branch, create, carry }, "git_switch_branch_result", 60000,
    );
    if (reply?.status) {
      show(reply.status);
      setQuery("");
      notifyGitChanged(reply.status.root);
      void refresh(true);
    }
  }

  async function createWorktree(branch: string) {
    const reply = await run<{ ok: boolean; error?: string; worktree?: GitFolderStatus }>(
      "worktree", "git_create_worktree", { branch }, "git_worktree_created", 120000,
    );
    if (reply?.worktree?.path) {
      notifyGitChanged(status?.root);
      await moveToFolder(reply.worktree.path);
    }
  }

  async function moveToFolder(target: string) {
    if (!onUseFolder) return;
    setBusy("use");
    try {
      await onUseFolder(target);
      setOpen(false);
    } catch (err) {
      fail({ message: err instanceof Error ? err.message : String(err) });
    }
    setBusy(null);
  }

  // Clean checkout: switch in place. Uncommitted changes, also outside this
  // folder: open the branch in a worktree beside the repository instead, so
  // nothing here moves.
  const dirty = Boolean(status?.changes?.files || status?.changes?.outside);
  const canWorktree = Boolean(onUseFolder);
  const mode: BranchMode = canWorktree && dirty ? "worktree" : "switch";

  /** Create-or-switch for `branch` under the current mode. */
  function goToBranch(branch: string, create: boolean) {
    if (mode === "worktree") void createWorktree(branch);
    else void switchBranch(branch, create);
  }

  async function lookUpPr() {
    if (!status) return;
    setBusy("pr");
    setError(null);
    await readPr(status, true);
    setBusy(null);
  }

  function openPulls(place: PullRequestPlace) {
    setOpen(false);
    setPullsOpen(place);
  }

  /** Put an instruction in the composer (not sent), below what is typed there. */
  function draft(prompt: string) {
    const store = useSessionStore.getState();
    addToDraft(chatKey ?? store.activeChatKey, prompt);
    store.focusComposer();
    setOpen(false);
    setPullsOpen(null);
  }

  const { isGitLab, one, many, mark, zh, gap } = hostWords(status?.host);
  const supported = isSupportedHost(status?.host);

  function askAgentForPr() {
    const where = status?.repo_name ? ` in ${status.repo_name}` : "";
    draft(
      text(
        isGitLab
          ? `Commit the current changes${where} on a feature branch with a clear message, and push it with the push options that open a merge request: git push -u origin HEAD -o merge_request.create -o merge_request.title="<title>"${status?.default_branch ? ` -o merge_request.target=${status.default_branch}` : ""}.`
          : `Commit the current changes${where} on a feature branch with a clear message, push it, and open a pull request with gh.`,
        isGitLab
          ? `把${status?.repo_name ? ` ${status.repo_name} 中` : ""}当前的修改提交到一个功能分支（写清楚提交信息），并用会创建合并请求的推送选项推送：git push -u origin HEAD -o merge_request.create -o merge_request.title="<标题>"${status?.default_branch ? ` -o merge_request.target=${status.default_branch}` : ""}。`
          : `把${status?.repo_name ? ` ${status.repo_name} 中` : ""}当前的修改提交到一个功能分支（写清楚提交信息），推送后用 gh 创建 pull request。`,
      ),
    );
  }

  /** Ask the agent to fix the pull request's failing checks (not sent). */
  function askAgentToFixChecks(pr: NonNullable<GitFolderStatus["pr"]>) {
    draft(fixChecksPrompt(pr, text));
  }

  const allBranches = status?.branches ?? (status?.branch ? [status.branch] : []);
  const needle = query.trim().toLowerCase();
  const branches = needle ? allBranches.filter((b) => b.toLowerCase().includes(needle)) : allBranches;

  if (!path || !status?.is_repo || !visible) return null;

  if (blocked) {
    const refusal: Refusal = {
      error: status.error ?? "", code: status.code, detail: status.detail, command: status.command, ...(machineId ? { machine: machineName } : {}),
    };
    const label = text("Git blocked", "Git 已拒绝");
    return (
      <>
        <span className="folder-pill-divider" aria-hidden="true" />
        <Popover open={open} onOpenChange={onOpenChange}>
          <HoverTip label={<TipBody title={<ProblemTitle refusal={refusal} />} detail={text("Click to see how to allow it", "点击查看如何允许")} />}>
            <PopoverTrigger asChild>
              <button type="button" className="folder-pill-seg git-seg git-seg-blocked" aria-label={label}>
                <SolarIcon name="git-branch" size={16} fit="fill" className="git-icon" />
                <span className="git-seg-label">{label}</span>
              </button>
            </PopoverTrigger>
          </HoverTip>
          <PopoverContent side="top" align="start" sideOffset={10} className="w-[360px] max-w-[calc(100vw-24px)] border-0 bg-transparent p-0 shadow-none">
            <div className={`${MENU_PANEL} git-menu`}>
              <ProblemCard refusal={refusal} busy={busy === "read"} onRetry={() => {
                setBusy("read");
                void refresh(true).finally(() => setBusy(null));
              }} />
            </div>
          </PopoverContent>
        </Popover>
      </>
    );
  }

  const changes = status.changes ?? { files: 0, untracked: 0, conflicts: 0, insertions: 0, deletions: 0 };
  const branchLabel = status.branch ?? status.head ?? text("detached", "游离");
  // The pill shows the last path segment ("claude/foo" → "foo"); the tip has it all.
  const shortBranch = branchLabel.split("/").filter(Boolean).pop() ?? branchLabel;
  const typed = query.trim();
  const typedExists = Boolean(typed) && (status.branches ?? []).includes(typed);
  const worktreeByBranch = new Map(
    (status.worktrees ?? []).filter((w) => w.branch && !w.is_current).map((w) => [w.branch!, w]),
  );
  const prBlocked = status.has_remote === undefined
    ? text("Reading the repository…", "正在读取仓库…")
    : !status.has_remote
      ? text("This repository has no origin remote.", "此仓库没有 origin 远端。")
      : !status.branch
        ? text("Check out a branch first.", "先切换到一个分支。")
        : status.branch === status.default_branch
          ? text(`Switch to a feature branch; you're on ${status.default_branch}.`, `当前在 ${status.default_branch}，请先切到功能分支。`)
          : null;
  const openPr = status.pr && String(status.pr.state ?? "").toUpperCase() === "OPEN" ? status.pr : null;
  const hasLines = Boolean(changes.insertions || changes.deletions);
  const changedHere = changes.files
    ? text(`${changes.files} uncommitted ${changes.files === 1 ? "file" : "files"}`, `${changes.files} 个未提交文件`)
    : null;
  const changedOutside = changes.outside
    ? text(`${changes.outside} uncommitted ${changes.outside === 1 ? "file" : "files"} outside this folder`, `这个目录之外有 ${changes.outside} 个未提交文件`)
    : null;

  return (
    <>
    {/* Its own element, so hovering either segment never repaints the line. */}
    <span className="folder-pill-divider" aria-hidden="true" />
    <Popover open={open} onOpenChange={onOpenChange}>
      <HoverTip
        label={
          <TipBody
            title={`${status.repo_name ?? (folderName(path) || path)} · ${branchLabel}`}
            detail={
              <>
                {changedHere}
                {changedHere && hasLines ? ` · +${changes.insertions} −${changes.deletions}` : null}
                {changedHere && changedOutside ? <br /> : null}
                {changedOutside}
                {dirty ? null : text("No uncommitted changes", "没有未提交的修改")}
                {status.is_worktree ? <><br />{text(`Worktree · ${status.root}`, `Worktree · ${status.root}`)}</> : null}
                <br />
                {text(`Click for branches, worktrees and ${many}`, `点击切换分支、worktree 或创建${gap}${zh}`)}
              </>
            }
          />
        }
      >
        <PopoverTrigger asChild>
          <button
            type="button"
            // Branches and pull requests are read as the pointer arrives, so
            // the menu opens with them.
            onPointerEnter={() => { if (!open && status.branches === undefined) void refresh(true); }}
            className={cn("folder-pill-seg git-seg", status.is_worktree && "git-seg-worktree")}
            aria-label={text(`Git: ${branchLabel}`, `Git：${branchLabel}`)}
          >
            <SolarIcon name="git-branch" size={16} fit="fill" className="git-icon" />
            <span className="git-seg-label">{shortBranch}</span>
            {hasLines ? (
              <>
                <span className="diff-badge git-seg-badge">
                  <span className="is-add"><span>+</span>{changes.insertions}</span>
                  <span className="is-del"><span>−</span>{changes.deletions}</span>
                </span>
                <span className="git-seg-dot" aria-hidden="true" />
              </>
            ) : changes.files ? (
              // Only binary / line-less changes: a file count, not "+0 −0".
              <>
                <span className="diff-badge git-seg-badge">
                  <span className="is-files">{text(`${changes.files} ${changes.files === 1 ? "file" : "files"}`, `${changes.files} 个文件`)}</span>
                </span>
                <span className="git-seg-dot is-files" aria-hidden="true" />
              </>
            ) : null}
          </button>
        </PopoverTrigger>
      </HoverTip>
      <PopoverContent
        side="top"
        align="start"
        sideOffset={10}
        className="w-auto border-0 bg-transparent p-0 shadow-none"
        // The search field, though rows come before it.
        onOpenAutoFocus={(event) => { event.preventDefault(); searchField.current?.focus(); }}
      >
        <div className={`${MENU_PANEL} git-menu w-[320px]`} onKeyDown={moveInMenu}>
          <div className={GROUP_LABEL}>
            <span className="min-w-0 flex-1 truncate">{status.repo_name}</span>
            {status.is_worktree ? <span className={MENU_TAG}>{text("worktree", "worktree")}</span> : null}
          </div>

          {changes.files ? (
            <MenuAction
              blocked={!sessionId}
              data-tip={sessionId ? undefined : text("Send a message first to review changes.", "发送消息后才能审阅修改。")}
              onClick={() => {
                if (!sessionId) return;
                // Review shows the project's folder unless it is told another.
                openReviewTab(sessionId, undefined, "unstaged", undefined, order ? path : undefined);
                setOpen(false);
              }}
            >
              <SolarIcon name="file-text" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1 truncate">{changedHere}</span>
              {hasLines ? (
                <span className="diff-badge">
                  <span className="is-add"><span>+</span>{changes.insertions}</span>
                  <span className="is-del"><span>−</span>{changes.deletions}</span>
                </span>
              ) : null}
            </MenuAction>
          ) : null}
          {changedOutside || !dirty ? (
            <div className="git-menu-note">{changedOutside ?? text("No uncommitted changes", "没有未提交的修改")}</div>
          ) : null}
          {status.upstream && (status.ahead || status.behind) ? (
            <div className="git-menu-note">
              {text(`${status.ahead} ahead, ${status.behind} behind ${status.upstream}`, `比 ${status.upstream} 领先 ${status.ahead}、落后 ${status.behind}`)}
            </div>
          ) : null}

          <div className={MENU_SEPARATOR} />
          <div className={GROUP_LABEL}>
            <span className="min-w-0 flex-1 truncate">{text("Branch", "分支")}</span>
            {mode === "worktree" ? (
              <span className="shrink-0" data-tip={text("The repository has uncommitted changes, so a branch opens in a new folder beside it; nothing here moves.", "仓库里有未提交的修改，所以分支会在仓库旁边的新目录里打开，这里的文件保持不动。")}>
                {text("opens in a new worktree", "在新 worktree 里打开")}
              </span>
            ) : null}
          </div>
          {mode === "worktree" && useFolderLabel ? (
            <div className="git-menu-note">{text(useFolderLabel.en, useFolderLabel.zh)}</div>
          ) : null}
          <input
            ref={searchField}
            className="git-menu-input"
            value={query}
            placeholder={text("Find or create a branch…", "查找或新建分支…")}
            aria-label={text("Find or create a branch", "查找或新建分支")}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && typed && !busy) {
                e.preventDefault();
                const elsewhere = worktreeByBranch.get(typed);
                if (elsewhere) void moveToFolder(elsewhere.folder);
                else if (typed !== status.branch) goToBranch(typed, !typedExists);
              }
            }}
            spellCheck={false}
            autoComplete="off"
          />
          <div className="git-menu-branches">
            {branches.slice(0, 40).map((b) => {
              const elsewhere = worktreeByBranch.get(b);
              const current = b === status.branch;
              // Right-hand tag only where it adds something: the current
              // branch, and branches already living in another worktree.
              const tag = current ? text("current", "当前") : elsewhere ? text("worktree", "worktree") : null;
              const hint = elsewhere
                ? text(`Already checked out in another worktree; opens ${elsewhere.folder}`, `已在另一个 worktree 里检出，点击打开 ${elsewhere.folder}`)
                : current
                  ? text("The branch this folder is on", "这个目录当前所在的分支")
                  : mode === "worktree"
                    ? text("Opens in a new worktree beside the repository", "在仓库旁边新建 worktree 打开")
                    : text("Switches this folder to the branch", "把这个目录切到此分支");
              return (
                <MenuAction
                  key={b}
                  className={cn(current && "cursor-default")}
                  aria-current={current || undefined}
                  data-tip={hint}
                  onClick={() => {
                    if (busy || current) return;
                    if (elsewhere) void moveToFolder(elsewhere.folder);
                    else goToBranch(b, false);
                  }}
                >
                  <span className="min-w-0 flex-1 truncate">{b}</span>
                  {tag ? <span className={MENU_TAG}>{tag}</span> : null}
                </MenuAction>
              );
            })}
          </div>
          {typed && !typedExists ? (
            <MenuAction onClick={() => !busy && goToBranch(typed, true)}>
              <SolarIcon name="add-circle" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1 truncate">
                {mode === "worktree"
                  ? text(`Create branch “${typed}” in a new worktree`, `在新 worktree 上新建分支“${typed}”`)
                  : text(`Create branch “${typed}”`, `新建分支“${typed}”`)}
              </span>
            </MenuAction>
          ) : null}

          <div className={MENU_SEPARATOR} />
          {openPr ? (
            <MenuAction data-tip={openPr.title} onClick={() => openPulls(openPr.number ?? "list")}>
              <SolarIcon name="git-pull-request" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1 truncate">
                {text(`View ${one} ${mark}${openPr.number ?? ""}`, `查看${gap}${zh} ${mark}${openPr.number ?? ""}`)}
              </span>
            </MenuAction>
          ) : supported ? (
            <MenuAction
              className={cn(prBlocked && "pointer-events-auto cursor-default opacity-50")}
              blocked={Boolean(prBlocked)}
              data-tip={prBlocked ?? text("Write its title and text; creating it pushes this branch.", "填写标题和说明；创建时会推送当前分支。")}
              onClick={() => !prBlocked && openPulls("new")}
            >
              <SolarIcon name="git-pull-request" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1 truncate">{text(`Create ${one}…`, `创建${gap}${zh}…`)}</span>
            </MenuAction>
          ) : (
            <>
              <MenuAction onClick={() => { setOpen(false); openInBrowser(status.host!.url); }}>
                <SolarIcon name="square-arrow-right-up" size={16} fit="fill" className="opacity-70" />
                <span className="min-w-0 flex-1 truncate">{text(`Open the branch on ${status.host!.name}`, `在 ${status.host!.name} 上打开此分支`)}</span>
              </MenuAction>
              <div className="git-menu-note">
                {text(`Pull requests on ${status.host!.name} are not supported here.`, `此处不支持 ${status.host!.name} 上的拉取请求。`)}
              </div>
            </>
          )}
          {status.gh_asks_keychain && !prBlocked ? (
            <>
              <MenuAction onClick={() => !busy && void lookUpPr()}>
                <SolarIcon name="refresh" size={16} fit="fill" className="opacity-70" />
                <span className="min-w-0 flex-1 truncate">
                  {status.pr === undefined
                    ? text(`Look up this branch's ${one}`, `查找此分支的${gap}${zh}`)
                    : text(`Look up the ${one} again`, `重新查找${gap}${zh}`)}
                </span>
              </MenuAction>
              <div className="git-menu-note">
                {status.pr === null
                  ? text(`No ${one} found for this branch.`, `没有找到此分支的${gap}${zh}。`)
                  : text(`The ${isGitLab ? "GitLab" : "GitHub"} CLI reads its sign-in from the macOS keychain, so it runs only when you ask.`,
                    `${isGitLab ? "GitLab" : "GitHub"} CLI 会从 macOS 钥匙串读取登录信息，因此只在你要求时运行。`)}
              </div>
            </>
          ) : null}
          {status.pr_problem && !prBlocked && supported ? (
            <div className="git-menu-note">
              {text(`${capital(one)} not looked up: `, `未能查找${gap}${zh}：`)}<ProblemTitle refusal={status.pr_problem} />{text(".", "。")}
            </div>
          ) : null}
          {openPr?.checks ? (
            <div className="git-menu-note" aria-live="polite">{checksLabel(openPr.checks, text)}</div>
          ) : null}
          {openPr?.repair ? (
            <div className="git-menu-note">
              {openPr.repair.on
                ? text(`Automatic repair is on · ${openPr.repair.attempts} of ${openPr.repair.max_attempts} attempts`, `自动修复已开启 · 已尝试 ${openPr.repair.attempts}/${openPr.repair.max_attempts} 次`)
                : text(`Automatic repair ended after ${openPr.repair.attempts} attempts`, `自动修复在尝试 ${openPr.repair.attempts} 次后已结束`)}
            </div>
          ) : null}
          {openPr?.checks?.failed_count ? (
            <MenuAction onClick={() => askAgentToFixChecks(openPr)}>
              <SolarIcon name="chat-round-dots" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1 truncate">{text("Fix failing checks with the agent…", "让 agent 修复未通过的检查…")}</span>
            </MenuAction>
          ) : null}
          {status.has_remote && supported ? (
            <MenuAction onClick={() => openPulls("list")}>
              <SolarIcon name="git-pull-request" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1 truncate">{text(`All ${many}…`, `所有${gap}${zh}…`)}</span>
            </MenuAction>
          ) : null}
          {dirty && !openPr && supported ? (
            <MenuAction onClick={askAgentForPr}>
              <SolarIcon name="chat-round-dots" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1 truncate">{isGitLab ? text("Commit & open merge request with the agent…", "让 Agent 提交并创建合并请求…") : text("Commit & open PR with the agent…", "让 Agent 提交并创建 PR…")}</span>
            </MenuAction>
          ) : null}
          {prBlocked && !openPr && supported ? <div className="git-menu-note">{prBlocked}</div> : null}

          {busy ? <div className="git-menu-note">{text("Working…", "处理中…")}</div> : null}
          {error ? (
            <div className="git-menu-error" role="alert">
              <div className="git-menu-error-title">
                {error.code === "overwrite" && error.attempt
                  ? text(
                    `Can't switch to ${error.attempt.branch}: ${error.files?.length ?? 0} ${error.files?.length === 1 ? "file" : "files"} here would be overwritten`,
                    `切不到 ${error.attempt.branch}：这个目录里有 ${error.files?.length ?? 0} 个文件的修改会被覆盖`,
                  )
                  : error.code === "stash_conflict"
                    ? text(
                      "Switched, but the carried changes conflict. They're kept in the latest stash.",
                      "已切换，但带过来的修改有冲突，仍保存在最新的 stash 里。",
                    )
                    : error.message}
              </div>
              {error.code === "overwrite" && error.files?.length ? (
                <ul className="git-menu-error-files">
                  {error.files.slice(0, 6).map((f) => <li key={f}>{f}</li>)}
                  {error.files.length > 6 ? <li>{text(`and ${error.files.length - 6} more`, `还有 ${error.files.length - 6} 个`)}</li> : null}
                </ul>
              ) : null}
              {error.code === "overwrite" && error.attempt ? (
                <div className="git-menu-error-actions">
                  {canWorktree ? (
                    <button type="button" className="git-menu-error-btn" onClick={() => void createWorktree(error.attempt!.branch)}>
                      {text("Open in a worktree", "改为开 worktree")}
                    </button>
                  ) : null}
                  <button type="button" className="git-menu-error-btn" onClick={() => void switchBranch(error.attempt!.branch, error.attempt!.create, true)}>
                    {text("Carry the changes over", "带着修改切过去")}
                  </button>
                </div>
              ) : null}
              {error.detail ? (
                <button type="button" className="git-menu-error-more" onClick={() => setShowDetail((v) => !v)}>
                  {showDetail ? text("Hide git output", "收起 git 输出") : text("Show git output", "查看 git 输出")}
                </button>
              ) : null}
              {error.detail && showDetail ? <pre className="git-menu-error-detail">{error.detail}</pre> : null}
            </div>
          ) : null}
        </div>
      </PopoverContent>
    </Popover>
    {pullsOpen !== null ? (
      <Suspense fallback={null}>
        <PullRequestsDialog
          path={path}
          machineId={machineId}
          root={status.root ?? null}
          start={pullsOpen}
          branch={status.branch ?? null}
          host={status.host}
          sessionId={sessionId ?? null}
          onDraft={draft}
          onChanged={() => notifyGitChanged(status.root)}
          onClose={() => setPullsOpen(null)}
        />
      </Suspense>
    ) : null}
    </>
  );
}
