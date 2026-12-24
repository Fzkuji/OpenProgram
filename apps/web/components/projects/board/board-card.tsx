"use client";

import { useState } from "react";
import { MoreHorizontal } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import { actionLabel, moneyText, problemText, stateLabel, stateTone, taskActions, type BoardTask, type TaskAction } from "@/lib/projects/project-board";
import { stripPreviewMarkdown } from "@/lib/format-utils/inline-text";
import { cn } from "@/lib/utils";

const ITEM = `${itemCls(false)} ${MENU_ITEM_STATES}`;
const DRAG_TYPE = "application/x-openprogram-board-task";

/** What a card says under its title. */
function useTaskFacts(task: BoardTask, titles: ReadonlyMap<string, string>): string[] {
  const { text } = useTranslation();
  const facts: string[] = [];
  if (task.waiting_for.length) facts.push(text("Waits for ", "等待：") + task.waiting_for.map((id) => titles.get(id) ?? id).join(text(", ", "、")));
  if (task.parent_id && titles.has(task.parent_id)) facts.push(text(`Part of ${titles.get(task.parent_id)}`, `属于“${titles.get(task.parent_id)}”`));
  if (task.parts) facts.push(text(`${task.parts.done} of ${task.parts.total} parts done`, `${task.parts.total} 个部分已完成 ${task.parts.done} 个`));
  const agent = task.agent_name ?? task.agent;
  if (agent) facts.push(agent);
  if (task.changes?.files) facts.push(text(`${task.changes.files} file${task.changes.files === 1 ? "" : "s"} changed`, `改动 ${task.changes.files} 个文件`));
  if (task.cost_usd) facts.push(moneyText(task.cost_usd));
  return facts;
}

export function TaskActions({ task, busy, only, onAction }: {
  task: BoardTask; busy: boolean; only?: "shown"; onAction: (action: TaskAction) => void;
}) {
  const { text } = useTranslation();
  const { shown, more } = taskActions(task);
  const apart = more.findIndex((action) => action === "remove" || action === "delete");
  return (
    <div className="flex flex-wrap items-center gap-2">
      {shown.map((action, index) => (
        <Button key={action} type="button" size="sm" disabled={busy}
          variant={index === 0 && (action === "accept" || action === "start" || action === "continue") ? "default" : "elevated"}
          onClick={() => onAction(action)}>
          {busy && index === 0 && <Spinner aria-hidden="true" />}
          {actionLabel(action, task, text)}
        </Button>
      ))}
      {!only && more.length > 0 && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button type="button" variant="ghost" size="icon-sm" className="ml-auto" disabled={busy}
              data-tip={text("More actions", "更多操作")} aria-label={text(`More actions for ${task.title}`, `“${task.title}”的更多操作`)}>
              <MoreHorizontal aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className={`${MENU_PANEL} min-w-[180px]`}>
            {more.map((action, index) => (
              <span key={action} className="contents">
                {index === apart && index > 0 && <DropdownMenuSeparator className={MENU_SEPARATOR} />}
                <DropdownMenuItem className={ITEM} onSelect={() => onAction(action)}><MenuRow label={actionLabel(action, task, text)} /></DropdownMenuItem>
              </span>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}

export function BoardCard({ task, titles, busy, onOpen, onAction, onDropBefore }: {
  task: BoardTask;
  titles: ReadonlyMap<string, string>;
  busy: boolean;
  onOpen: () => void;
  onAction: (action: TaskAction) => void;
  /** A card of the same column was dropped on this one; it takes the place before it. */
  onDropBefore?: (taskId: string) => void;
}) {
  const { text } = useTranslation();
  const [over, setOver] = useState(false);
  const facts = useTaskFacts(task, titles);
  const tone = stateTone(task.state);
  return (
    <li
      draggable={Boolean(onDropBefore)}
      onDragStart={(event) => { event.dataTransfer.setData(DRAG_TYPE, task.id); event.dataTransfer.effectAllowed = "move"; }}
      onDragOver={(event) => {
        if (!onDropBefore || !event.dataTransfer.types.includes(DRAG_TYPE)) return;
        event.preventDefault();
        setOver(true);
      }}
      onDragLeave={() => setOver(false)}
      onDrop={(event) => {
        setOver(false);
        const dropped = event.dataTransfer.getData(DRAG_TYPE);
        if (!onDropBefore || !dropped || dropped === task.id) return;
        event.preventDefault();
        onDropBefore(dropped);
      }}
      data-task-id={task.id}
      className={cn("flex flex-col gap-2 rounded-xl bg-card p-3 text-text-primary ring-1 ring-foreground/10", over && "ring-2 ring-primary")}
    >
      <Button type="button" variant="link" onClick={onOpen}
        className="h-auto justify-start p-0 text-left text-fs-base font-medium whitespace-normal text-text-primary"
        aria-label={text(`Details of ${task.title}`, `“${task.title}”的详情`)}>
        <span className="line-clamp-3 min-w-0 break-words">{task.title}</span>
      </Button>
      {tone && <Badge variant={tone} dot>{stateLabel(task.state, text)}</Badge>}
      {facts.length > 0 && <p className="text-fs-sm break-words text-text-secondary">{facts.join(" · ")}</p>}
      {task.problem_text && <p className="line-clamp-3 text-fs-sm break-words text-destructive">{problemText(task, text)}</p>}
      {task.state === "review" && task.result && <p className="line-clamp-4 text-fs-sm break-words text-text-secondary">{stripPreviewMarkdown(task.result)}</p>}
      <TaskActions task={task} busy={busy} onAction={onAction} />
    </li>
  );
}
