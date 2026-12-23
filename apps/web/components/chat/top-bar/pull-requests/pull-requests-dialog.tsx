"use client";

/**
 * The pull requests of a folder's GitHub repository: the open ones, and one
 * of them with its checks, comments and merge. Opened from the git menu
 * (chips/git-chip.tsx). Read when it opens and after an action, or on
 * Refresh; it does not poll. The worker asks GitHub through `gh`
 * (websocket_actions/pull_requests.py).
 */
import { useCallback, useEffect, useRef, useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { itemCls } from "@/components/ui/menu/menu-styles";
import { Turning } from "@/components/ui/spinner";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { checksLabel, type PrChecks } from "@/lib/git/pr-checks";
import type { PullRequest, PullRequestRepair, PullRequestRow } from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";

import { openOnGitHub, PullRequestDetail, type Ask } from "./pull-request-detail";

/** GitHub can take this long to answer a write, and a merge is two of them. */
const WAIT_MS = 100_000;

function ChecksBadge({ checks }: { checks: PrChecks | null }) {
  const { text } = useTranslation();
  if (!checks) return null;
  const variant = checks.failed_count ? "destructive" : checks.pending ? "warning" : "success";
  const label = checks.failed_count
    ? text(`${checks.failed_count} failing`, `${checks.failed_count} 个未通过`)
    : checks.pending ? text(`${checks.pending} running`, `${checks.pending} 个运行中`) : text("Checks passed", "检查通过");
  return <Badge variant={variant} dot data-tip={checksLabel(checks, text)}>{label}</Badge>;
}

export function PullRequestsDialog({ path, branch, sessionId, onDraft, onChanged, onClose }: {
  path: string;
  /** The folder's branch: its pull request is marked in the list. */
  branch: string | null;
  /** The conversation the automatic repair runs in; null before the first message. */
  sessionId: string | null;
  /** Put an instruction in the composer, unsent, and close. */
  onDraft: (prompt: string) => void;
  /** A pull request was merged. */
  onChanged: () => void;
  onClose: () => void;
}) {
  const { text, locale } = useTranslation();
  const [rows, setRows] = useState<PullRequestRow[] | null>(null);
  const [number, setNumber] = useState<number | null>(null);
  const [pull, setPull] = useState<PullRequest | null>(null);
  const [repair, setRepair] = useState<PullRequestRepair | null>(null);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");
  const generation = useRef(0);

  /** One request; its refusal is shown and answered with null. */
  const ask: Ask = useCallback(async <T extends object>(action: string, payload: Record<string, unknown>) => {
    setError("");
    const reply = await wsRequest<T & { ok?: boolean; error?: string }>(action, { path, ...payload }, action, undefined, WAIT_MS);
    if (reply?.ok) return reply;
    setError(reply?.error || text("No reply from the worker.", "后端没有响应。"));
    return null;
  }, [path, text]);

  const read = useCallback(async (which: number | null) => {
    const mine = ++generation.current;
    setReading(true);
    if (which === null) {
      const found = await ask<{ pulls: PullRequestRow[] }>("git_pull_requests", {});
      if (mine !== generation.current) return;
      if (found) setRows(found.pulls);
    } else {
      const found = await ask<{ pull: PullRequest; repair: PullRequestRepair }>("git_pull_request", { number: which });
      if (mine !== generation.current) return;
      if (found) {
        setPull(found.pull);
        setRepair(found.repair);
      }
    }
    setReading(false);
  }, [ask]);

  useEffect(() => { void read(number); }, [read, number]);

  function show(which: number | null) {
    setPull(null);
    setRepair(null);
    setNumber(which);
  }

  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent className="flex max-h-[80vh] flex-col sm:max-w-[720px]">
        <DialogHeader className="pr-[36px]">
          <div className="flex items-center gap-[6px]">
            {number !== null ? (
              <Button type="button" variant="ghost" size="icon-sm" onClick={() => show(null)} aria-label={text("Back to the list", "返回列表")}>
                <SolarIcon name="arrow-left" size={16} fit="fill" />
              </Button>
            ) : null}
            <DialogTitle className="min-w-0 flex-1 truncate leading-normal">
              {number === null ? text("Pull requests", "拉取请求") : pull ? `${pull.title} #${pull.number}` : `#${number}`}
            </DialogTitle>
            {pull ? (
              <Button type="button" variant="ghost" size="icon-sm" onClick={() => openOnGitHub(pull.url)} aria-label={text("Open on GitHub", "在 GitHub 上打开")}>
                <SolarIcon name="square-arrow-right-up" size={16} fit="fill" />
              </Button>
            ) : null}
            <Button type="button" variant="ghost" size="icon-sm" disabled={reading} onClick={() => void read(number)} aria-label={text("Refresh", "刷新")}>
              <Turning active={reading}><SolarIcon name="refresh" size={16} fit="fill" /></Turning>
            </Button>
          </div>
          <DialogDescription className="truncate">
            {pull
              ? text(`${pull.author} wants to merge ${pull.branch} into ${pull.base}`, `${pull.author} 想把 ${pull.branch} 合并到 ${pull.base}`)
              : text("Open pull requests of this folder's repository", "此文件夹所在仓库中打开的拉取请求")}
          </DialogDescription>
        </DialogHeader>
        {error ? <p role="alert" className="text-fs-sm text-destructive [overflow-wrap:anywhere]">{error}</p> : null}
        <div className="-mx-4 min-h-[120px] flex-1 overflow-y-auto px-4" aria-busy={reading}>
          {number !== null ? (pull ? (
            <PullRequestDetail
              pull={pull}
              repair={repair}
              sessionId={sessionId}
              ask={ask}
              reread={() => read(pull.number)}
              onRepair={setRepair}
              onMerged={onChanged}
              onDraft={onDraft}
            />
          ) : null) : rows?.map((row) => (
            <button
              key={row.number}
              type="button"
              className={`${itemCls(false)} h-auto! w-full py-[6px]! text-left`}
              onClick={() => show(row.number)}
            >
              <SolarIcon name="git-pull-request" size={16} fit="fill" className="opacity-70" />
              <span className="min-w-0 flex-1">
                <span className="block truncate">{row.title}</span>
                <span className="block truncate text-fs-xs text-text-muted">
                  {`#${row.number} · ${row.branch} · ${row.author}`}
                  {row.updated_at ? ` · ${formatRelativeTime(Date.parse(row.updated_at) / 1000, locale)}` : ""}
                </span>
              </span>
              {row.branch === branch ? <Badge variant="muted">{text("this branch", "当前分支")}</Badge> : null}
              {row.is_draft ? <Badge variant="muted">{text("draft", "草稿")}</Badge> : null}
              {row.review_decision === "APPROVED" ? <Badge variant="success">{text("approved", "已批准")}</Badge> : null}
              {row.review_decision === "CHANGES_REQUESTED" ? <Badge variant="warning">{text("changes requested", "要求修改")}</Badge> : null}
              <ChecksBadge checks={row.checks} />
            </button>
          ))}
          {number === null && rows?.length === 0 ? (
            <p className="py-[24px] text-center text-text-muted">{text("No open pull requests.", "没有打开的拉取请求。")}</p>
          ) : null}
          {reading && (number === null ? !rows : !pull) ? (
            <p className="py-[24px] text-center text-text-muted">{text("Asking GitHub…", "正在向 GitHub 查询…")}</p>
          ) : null}
        </div>
      </DialogContent>
    </Dialog>
  );
}
