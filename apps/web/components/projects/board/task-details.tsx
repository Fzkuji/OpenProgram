"use client";

import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { MarkdownText } from "@/components/chat/messages/bubbles/markdown-text";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import {
  moneyText, problemText, readBoardHistory, stateLabel, stateTone, type BoardEvent, type BoardTask, type TaskAction,
} from "@/lib/projects/project-board";
import { resultsText } from "@/lib/worktrees/worktree-model";
import { TaskActions } from "./board-card";

type Text = (en: string, zh: string) => string;

/** An event of the board's record in words; its own note when there is no word for it. */
export function eventText(event: BoardEvent, text: Text): string {
  const problems: Record<string, string> = {
    failed: text("The run failed", "运行失败"), stopped: text("Stopped", "已停止"), interrupted: text("Interrupted", "已中断"),
    budget: text("Stopped at the cost limit", "达到费用上限而停止"), conversation_deleted: text("Its conversation was deleted", "会话已删除"),
  };
  switch (event.kind) {
    case "created": return text("Added", "已添加");
    case "edited": return event.note === "split" ? text("Split into parts", "已拆分") : text("Edited", "已编辑");
    case "started": return text("Work started", "开始工作");
    case "in_progress": return event.note === "sent back" ? text("Sent back", "已退回") : text("Work started", "开始工作");
    case "lease_reclaimed": return text("Its worker did not report any more", "执行者已不再响应");
    case "handoff": return text("Handed to another worker", "已转交给其他执行者");
    case "review": return event.note === "restored" ? text("Restored", "已恢复") : event.note === "not continued" ? text("Could not go on", "未能继续")
      : text("Finished, waits to be accepted", "已完成，等待验收");
    case "done": return event.note === "accepted" ? text("Accepted", "已验收") : event.note === "marked as done" ? text("Marked as done", "标记为已完成")
      : event.note === "accepted by the coordinator" ? text("Accepted by the coordinating agent", "由协调 Agent 验收") : event.note === "restored" ? text("Restored", "已恢复")
      : event.note === "its parts are done" ? text("Its parts are done", "各部分均已完成") : text("Done", "已完成");
    case "cancelled": return text("Removed", "已移除");
    case "open": return event.note === "reopened" ? text("Reopened", "重新打开") : event.note === "restored" ? text("Restored", "已恢复")
      : event.note === "queued" ? text("Queued", "已排队") : event.note === "a part is open again" ? text("A part is open again", "有一个部分重新打开") : text("Back to do", "回到待办");
    case "blocked": return problems[event.note] ?? (event.note.startsWith("not_started") ? text("Could not start", "未能启动") : event.note || text("Blocked", "受阻"));
    case "claimed": return text("Claimed by a worker", "被执行者领取");
    default: return event.note || event.kind;
  }
}

export function TaskDetails({ projectId, task, titles, busy, onAction, onClose }: {
  projectId: string; task: BoardTask; titles: ReadonlyMap<string, string>; busy: boolean; onAction: (action: TaskAction) => void; onClose: () => void;
}) {
  const { text, locale } = useTranslation();
  const simple = useSimpleView();
  // Under the board's key, so it is read again with the board.
  const history = useQuery({ queryKey: ["project-board", projectId, "history", task.id], queryFn: () => readBoardHistory(projectId, task.id) });
  const tone = stateTone(task.state);
  const names = task.changes?.names ?? [];
  const merged = task.changes?.worktree_status;
  const results = resultsText(task.changes ?? {}, text);
  const section = "text-fs-sm font-medium text-text-secondary";
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle className="pr-8 leading-snug break-words">{task.title}</DialogTitle>
          <DialogDescription asChild>
            <div className="flex flex-wrap items-center gap-2 text-fs-sm">
              <Badge variant={tone ?? "muted"} dot>{stateLabel(task.state, text)}</Badge>
              {(task.agent_name ?? task.agent) && <span>{task.agent_name ?? task.agent}</span>}
              {task.cost_usd > 0 && <span>{moneyText(task.cost_usd)}</span>}
              {task.from_agent && <span>{text("Added by an agent", "由 Agent 添加")}</span>}
            </div>
          </DialogDescription>
        </DialogHeader>
        {task.problem_text && <p role="alert" className="text-fs-base break-words whitespace-pre-wrap text-destructive">{problemText(task, text)}</p>}
        <TaskActions task={task} busy={busy} onAction={onAction} />
        {task.description && (
          <section className="flex flex-col gap-1">
            <h3 className={section}>{text("Details", "说明")}</h3>
            <p className="text-fs-base break-words whitespace-pre-wrap">{task.description}</p>
          </section>
        )}
        {task.depends_on.length > 0 && (
          <section className="flex flex-col gap-1">
            <h3 className={section}>{text("Builds on", "依赖的任务")}</h3>
            <ul className="flex flex-col gap-0.5 text-fs-base">
              {task.depends_on.map((id) => (
                <li key={id} className="break-words">
                  {titles.get(id) ?? id}{!task.waiting_for.includes(id) && <span className="text-text-secondary"> · {text("done", "已完成")}</span>}
                </li>
              ))}
            </ul>
          </section>
        )}
        {task.result && (
          <section className="flex flex-col gap-1">
            <h3 className={section}>{text("Result", "结果")}</h3>
            <MarkdownText text={task.result} />
          </section>
        )}
        {(names.length > 0 || task.changes?.branch) && (
          <section className="flex flex-col gap-1">
            <h3 className={section}>
              {merged === "merged" ? text("Changes, merged into the project", "改动，已合并到项目")
                : merged === "kept" ? simple ? text("Changes, not in the project", "改动，未合并到项目") : text("Changes, kept on their branch", "改动，保留在分支上")
                  : text("Changes", "改动")}
            </h3>
            {!simple && task.changes?.branch && merged !== "merged" && names.length > 0 && <p className="text-fs-sm break-all text-text-secondary">{task.changes.branch}</p>}
            {names.length ? (
              <ul className="flex flex-col gap-0.5 font-mono text-fs-sm">
                {names.map((name) => <li key={name} className="break-all">{name}</li>)}
                {(task.changes?.files ?? 0) > names.length && (
                  <li className="text-text-secondary">{text(`and ${(task.changes?.files ?? 0) - names.length} more`, `另有 ${(task.changes?.files ?? 0) - names.length} 个`)}</li>
                )}
              </ul>
            ) : <p className="text-fs-base text-text-secondary">{text("No file was changed.", "没有改动文件。")}</p>}
            {results && <p className="text-fs-base break-words">{results}</p>}
          </section>
        )}
        {(history.data?.length ?? 0) > 0 && (
          <section className="flex flex-col gap-1">
            <h3 className={section}>{text("History", "历史")}</h3>
            <ul className="flex flex-col gap-0.5 text-fs-sm">
              {history.data!.map((event, index) => (
                <li key={index} className="flex justify-between gap-3">
                  <span className="min-w-0 break-words">{eventText(event, text)}</span>
                  <time className="shrink-0 text-text-secondary" dateTime={new Date(event.at * 1000).toISOString()}>
                    {formatRelativeTime(event.at, locale === "zh" ? "zh" : "en")}
                  </time>
                </li>
              ))}
            </ul>
          </section>
        )}
      </DialogContent>
    </Dialog>
  );
}
