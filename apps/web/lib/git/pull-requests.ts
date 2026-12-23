// The pull request window's data, as the worker reads it with `gh`
// (openprogram/state/worktree/pull_requests.py,
// openprogram/operations/pull_request_repair.py), and the words made of it.
// Plain TypeScript so tests load it.
import type { PrChecks } from "./pr-checks";

export interface PullRequestRow {
  number: number;
  title: string;
  url: string;
  author: string;
  branch: string;
  base: string;
  is_draft: boolean;
  review_decision: string | null;
  updated_at: string | null;
  checks: PrChecks | null;
}

export interface CheckRow {
  name: string;
  url: string | null;
  conclusion: string;
  outcome: "passed" | "failed" | "pending";
}

export interface PullRequestComment {
  author: string;
  body: string;
  at: string | null;
  url: string | null;
  /** The state of the review it came with; null for a comment. */
  review?: string | null;
}

export interface ReviewThread {
  id: string;
  path: string;
  line: number | null;
  resolved: boolean;
  outdated: boolean;
  can_reply: boolean;
  can_resolve: boolean;
  /** The last lines of the diff the thread is on. */
  diff: string;
  comments: PullRequestComment[];
}

export type MergeMethod = "squash" | "merge" | "rebase";

export interface PullRequest {
  number: number;
  url: string;
  title: string;
  body: string;
  state: string;
  is_draft: boolean;
  author: string;
  branch: string;
  base: string;
  head: string;
  fork: boolean;
  mergeable: string | null;
  merge_state: string | null;
  review_decision: string | null;
  additions: number;
  deletions: number;
  files: number;
  checks: CheckRow[];
  comments: PullRequestComment[];
  threads: ReviewThread[];
  threads_left_out: number;
  can_merge: boolean;
  merge_methods: MergeMethod[];
  merge_method: MergeMethod | null;
  auto_merge_allowed: boolean;
  auto_merge: boolean;
}

/** The automatic repair of a pull request's failed checks. */
export interface PullRequestRepair {
  on: boolean;
  /** "escalated": it ended because the checks still failed after the last attempt. */
  status: "off" | "active" | "escalated";
  attempts: number;
  max_attempts: number;
  session_id: string | null;
}

type Text = (en: string, zh: string) => string;

/** Counts of the checks, as the git menu reads them for a branch. */
export function summarizeChecks(rows: CheckRow[]): PrChecks | null {
  if (!rows.length) return null;
  const failed = rows.filter((row) => row.outcome === "failed");
  return {
    total: rows.length,
    passed: rows.filter((row) => row.outcome === "passed").length,
    pending: rows.filter((row) => row.outcome === "pending").length,
    failed_count: failed.length,
    failed: failed.slice(0, 10).map(({ name, url }) => ({ name, url })),
  };
}

/** Failed checks first, then the ones that run. */
export function sortChecks(rows: CheckRow[]): CheckRow[] {
  const order = { failed: 0, pending: 1, passed: 2 };
  return [...rows].sort((a, b) => order[a.outcome] - order[b.outcome] || a.name.localeCompare(b.name));
}

export interface MergeState {
  /** GitHub takes the merge now. */
  now: boolean;
  /** GitHub can merge it by itself once the requirements are met. */
  whenReady: boolean;
  /** Why it cannot be merged now, or what the state means. */
  reason: string | null;
}

/** What the merge buttons offer, from GitHub's own merge state. */
export function mergeState(pull: PullRequest, text: Text): MergeState {
  const no = (reason: string, whenReady = false): MergeState => ({ now: false, whenReady, reason });
  if (pull.state === "MERGED") return no(text("Merged.", "已合并。"));
  if (pull.state !== "OPEN") return no(text("Closed.", "已关闭。"));
  if (!pull.can_merge) return no(text("Your GitHub account may not merge into this repository.", "你的 GitHub 账号没有合并到此仓库的权限。"));
  if (pull.is_draft) return no(text("This is a draft.", "这是草稿 PR。"));
  if (pull.mergeable === "CONFLICTING" || pull.merge_state === "DIRTY") {
    return no(text(`It conflicts with ${pull.base}.`, `与 ${pull.base} 有冲突。`));
  }
  if (pull.merge_state === "BLOCKED") {
    return no(text("The rules of the base branch are not met yet: a review or a required check is missing.",
      "还不满足基础分支的规则：缺少审阅或必需的检查。"), pull.auto_merge_allowed);
  }
  if (pull.merge_state === "BEHIND") {
    return no(text(`The branch must be updated from ${pull.base} first.`, `需要先用 ${pull.base} 更新此分支。`), pull.auto_merge_allowed);
  }
  if (pull.mergeable === "UNKNOWN") {
    return { now: true, whenReady: false, reason: text("GitHub is still checking for conflicts.", "GitHub 仍在检查冲突。") };
  }
  return { now: true, whenReady: false, reason: null };
}

/** The instruction "Answer with the agent…" puts in the composer. The agent
 *  reads the comments itself; only their places are named. */
export function answerReviewPrompt(pull: PullRequest, text: Text): string {
  const open = pull.threads.filter((thread) => !thread.resolved);
  const places = open.slice(0, 10).map((thread) => (thread.line ? `${thread.path}:${thread.line}` : thread.path)).join(", ");
  const more = open.length > 10 ? text(" and others", " 等") : "";
  return text(
    `Pull request #${pull.number} (${pull.url}) has ${open.length} unresolved review comments: ${places}${more}. Read them with gh, change the code on branch ${pull.branch} where they are right, run the relevant tests, push, and tell me what you would answer to each. Do not reply on GitHub yourself.`,
    `PR #${pull.number}（${pull.url}）有 ${open.length} 条未解决的审阅评论：${places}${more}。用 gh 读取它们，在分支 ${pull.branch} 上修改其中合理的部分，跑相关测试并推送，然后告诉我每条应该怎么回复。不要自己在 GitHub 上回复。`,
  );
}
