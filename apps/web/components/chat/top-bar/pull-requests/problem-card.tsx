"use client";

/**
 * Why GitHub, `gh`, a GitLab server or git refused and what to do about it:
 * the title, one sentence, the form that helps (a token, the server's address
 * or its certificate), the command that does with a copy button, and the
 * program's own words. The same card in the pull request window's list, its
 * form and its detail.
 */
import { lazy, Suspense, useState } from "react";

import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { openInBrowser } from "@/lib/desktop/open-in-browser";
import { describeProblem, type Refusal } from "@/lib/git/github-problems";
import { useTranslation } from "@/lib/i18n";

const GitLabFix = lazy(() => import("@/components/settings/sections/gitlab-forms").then((m) => ({ default: m.GitLabFix })));

/** The title alone, for a line or a tip. */
export function ProblemTitle({ refusal }: { refusal: Refusal }) {
  const { text } = useTranslation();
  return describeProblem(refusal, text).title;
}

export function ProblemCard({ refusal, busy = false, onRetry }: {
  refusal: Refusal;
  busy?: boolean;
  /** Reads again; absent where trying again is another button's. */
  onRetry?: () => void;
}) {
  const { text } = useTranslation();
  const problem = describeProblem(refusal, text);
  /** The refusal the form was used for: it says so until the page is read again or something else is refused. */
  const [settled, setSettled] = useState<Refusal | null>(null);
  return (
    <div role="alert" className="grid gap-[8px] rounded-md border p-[12px]">
      <p className="font-medium [overflow-wrap:anywhere]">{problem.title}</p>
      {problem.hint ? <p className="text-text-muted">{problem.hint}</p> : null}
      {problem.fix && refusal.host ? (settled === refusal ? (
        <p role="status">{onRetry ? text("Done. Asking again…", "已完成，正在重新查询…") : text("Done. Try it again.", "已完成，请重试。")}</p>
      ) : (
        <Suspense fallback={null}>
          <GitLabFix key={refusal.code} fix={problem.fix} host={refusal.host} onDone={() => { setSettled(refusal); onRetry?.(); }} />
        </Suspense>
      )) : null}
      {problem.command && refusal.machine ? (
        <p className="text-text-muted">{text(`Run this on ${refusal.machine}:`, `在 ${refusal.machine} 上运行：`)}</p>
      ) : null}
      {problem.command ? (
        <div className="flex w-fit max-w-full items-center gap-[4px] rounded-sm bg-muted py-[2px] pr-[2px] pl-[8px]">
          <code className="min-w-0 truncate font-mono text-fs-xs">{problem.command}</code>
          <CopyButton value={problem.command} label={text("Copy command", "复制命令")} />
        </div>
      ) : null}
      {problem.said ? (
        <p className="max-h-[90px] overflow-y-auto font-mono text-fs-xs whitespace-pre-wrap text-text-muted [overflow-wrap:anywhere]">{problem.said}</p>
      ) : null}
      {onRetry || problem.link ? (
        <div className="flex flex-wrap gap-[8px]">
          {onRetry ? (
            <Button type="button" size="sm" variant="elevated" disabled={busy} onClick={onRetry}>{text("Try again", "重试")}</Button>
          ) : null}
          {problem.link ? (
            <Button type="button" size="sm" variant="ghost" onClick={() => openInBrowser(problem.link!.url)}>{problem.link.label}</Button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
