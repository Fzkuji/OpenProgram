"use client";

/**
 * Why GitHub, `gh` or git refused and what to do about it: the title, one
 * sentence, the command that helps with a copy button, and the program's own
 * words. The same card in the pull request window's list, its form and its
 * detail.
 */
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { describeProblem, type Refusal } from "@/lib/git/github-problems";
import { useTranslation } from "@/lib/i18n";

export function openOnGitHub(url: string) {
  const bridge = desktopBridge();
  if (bridge) bridge.openExternal(url);
  else window.open(url, "_blank", "noopener,noreferrer");
}

export function ProblemCard({ refusal, busy = false, onRetry }: {
  refusal: Refusal;
  busy?: boolean;
  /** Reads again; absent where trying again is another button's. */
  onRetry?: () => void;
}) {
  const { text } = useTranslation();
  const problem = describeProblem(refusal, text);
  return (
    <div role="alert" className="grid gap-[8px] rounded-md border p-[12px]">
      <p className="font-medium [overflow-wrap:anywhere]">{problem.title}</p>
      {problem.hint ? <p className="text-text-muted">{problem.hint}</p> : null}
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
            <Button type="button" size="sm" variant="ghost" onClick={() => openOnGitHub(problem.link!.url)}>{problem.link.label}</Button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
