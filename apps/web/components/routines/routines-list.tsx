"use client";

/**
 * The Routines tab of the Skills page: work that was saved to be repeated,
 * with what each needs, when it runs by itself, and the way to run, change,
 * schedule, share and delete it.
 */
import { useEffect, useMemo, useState } from "react";
import { LockKeyhole, MoreHorizontal, Repeat2, SearchX } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { ManageEmptyState, ManageRow } from "@/components/ui/manage-page";
import { itemCls, MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR } from "@/components/ui/menu/menu-styles";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { useSkills } from "@/lib/abilities/skills-store";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { deleteRoutine, routineFileUrl, runRoutine, useRoutines, type Routine } from "@/lib/routines/routines";
import { ruleText } from "@/lib/routines/schedule-rule";
import { SavedRecordingsSection } from "../chat/recording/saved-recordings";
import { ShowOnceButton } from "./show-once";
import { ImportRoutineDialog } from "./import-dialog";
import { RoutineDialog } from "./routine-dialog";
import { RunRoutineDialog } from "./run-dialog";
import { ScheduleRoutineDialog } from "./schedule-dialog";

type Open = { kind: "edit" | "run" | "schedule"; slug: string } | null;

const failed = (cause: unknown) => showToast(cause instanceof Error ? cause.message : String(cause), { tone: "error" });

export function RoutinesList({ query = "", importing, onImport }: {
  query?: string;
  /** Whether the import dialog is open, and the switch for it (the tab's own button opens it too). */
  importing: boolean;
  onImport: (open: boolean) => void;
}) {
  const { text } = useTranslation();
  const { routines, ready, refused, asked, fetch, setAsked } = useRoutines();
  // A routine is a skill: the notice that one changed is also theirs.
  const changes = useSkills((state) => state.changes);
  const toggleSkill = useSkills((state) => state.toggleSkill);
  const [open, setOpen] = useState<Open>(null);
  useEffect(() => { void fetch(); }, [fetch, changes]);
  const [followed, setFollowed] = useState<typeof asked>(null);
  if (followed !== asked) {
    setFollowed(asked);
    if (asked?.slug) setOpen({ kind: "edit", slug: asked.slug });
  }
  useEffect(() => { if (asked) setAsked(null); }, [asked, setAsked]);

  const words = query.trim().toLowerCase();
  const shown = useMemo(() => routines.filter((routine) =>
    !words || `${routine.title} ${routine.slug} ${routine.description}`.toLowerCase().includes(words)), [routines, words]);
  const chosen = open ? routines.find((routine) => routine.slug === open.slug) : undefined;

  const run = (routine: Routine) => {
    if (routine.inputs.length) setOpen({ kind: "run", slug: routine.slug });
    else runRoutine(routine.slug, {}).catch(failed);
  };
  const remove = async (routine: Routine) => {
    const agreed = await confirmAction({
      title: text(`Delete ${routine.title}?`, `删除 ${routine.title}？`),
      description: routine.schedule
        ? text("Its steps and its schedule are deleted. Download the file first to keep a copy. This cannot be undone.",
          "它的步骤和定时都会删除。需要保留的话请先下载文件。此操作无法撤销。")
        : text("Its steps are deleted. Download the file first to keep a copy. This cannot be undone.",
          "它的步骤会删除。需要保留的话请先下载文件。此操作无法撤销。"),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    });
    if (agreed) await deleteRoutine(routine.slug).catch(failed);
  };
  const item = `${itemCls(false)} ${MENU_ITEM_STATES}`;

  if (refused) {
    return <ManageEmptyState compact icon={<LockKeyhole size={20} />} title={text("Routines are not available here", "这里无法使用 routine")} description={refused} />;
  }
  return (
    <div>
      {ready && routines.length === 0 ? (
        <ManageEmptyState
          compact
          icon={<Repeat2 size={20} />}
          title={text("No routines yet", "还没有 routine")}
          description={text(
            "A routine is work written down so that it can be repeated with other inputs. After a piece of work in a chat, choose Save as routine in that chat's menu, or show it once in the App's browser.",
            "Routine 是写下来、可以换输入重复执行的工作。在对话里做完一件事之后，从该对话的菜单选择“存为 routine”，或在 App 的浏览器里演示一遍。",
          )}
          action={(
            <>
              <ShowOnceButton />
              <Button type="button" variant="elevated" onClick={() => onImport(true)}>{text("Import a routine", "导入 routine")}</Button>
            </>
          )}
        />
      ) : null}
      {routines.length > 0 && shown.length === 0 ? (
        <ManageEmptyState compact icon={<SearchX size={20} />} title={text("No matching routines", "没有匹配的 routine")}
          description={text("Try a different search.", "换个关键词试试。")} />
      ) : null}
      {routines.length > 0 ? (
        <div className="mb-3 flex justify-end"><ShowOnceButton /></div>
      ) : null}
      <div className="space-y-1">
        {shown.map((routine) => (
          <ManageRow
            key={routine.slug}
            icon={<Repeat2 size={16} />}
            name={routine.title}
            description={routine.description}
            onClick={() => setOpen({ kind: "edit", slug: routine.slug })}
            meta={(
              <>
                {routine.schedule ? (
                  <Badge variant={routine.schedule.missing.length ? "warning" : "secondary"} dot={routine.schedule.enabled}>
                    {routine.schedule.missing.length
                      ? text(`Scheduled without ${routine.schedule.missing.join(", ")}`, `定时缺少 ${routine.schedule.missing.join("、")}`)
                      : `${ruleText(routine.schedule.cron, text)}${routine.schedule.enabled ? "" : text(" · paused", " · 已暂停")}`}
                  </Badge>
                ) : null}
                {routine.enabled ? null : (
                  <Badge variant={routine.schedule?.enabled ? "warning" : "secondary"}>
                    {routine.schedule?.enabled ? text("Off: scheduled runs do nothing", "已关闭：定时运行不会执行") : text("Off", "已关闭")}
                  </Badge>
                )}
              </>
            )}
            actions={(
              <>
                {routine.enabled ? (
                  <Button type="button" variant="elevated" size="sm" aria-label={text(`Run ${routine.title}`, `运行 ${routine.title}`)}
                    onClick={() => run(routine)}>{text("Run", "运行")}</Button>
                ) : (
                  <Button type="button" variant="elevated" size="sm" aria-label={text(`Switch ${routine.title} on`, `开启 ${routine.title}`)}
                    onClick={() => { toggleSkill(routine.name, true).catch(failed); }}>{text("Switch on", "开启")}</Button>
                )}
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="icon-xs" aria-label={text(`More for ${routine.title}`, `${routine.title} 的更多操作`)}>
                      <MoreHorizontal aria-hidden />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent side="bottom" align="end" sideOffset={4} className={`${MENU_PANEL} min-w-[200px]`}>
                    <DropdownMenuItem className={item} onSelect={() => setOpen({ kind: "edit", slug: routine.slug })}>
                      <MenuRow glyph="pen" label={text("Edit", "修改")} />
                    </DropdownMenuItem>
                    <DropdownMenuItem className={item} onSelect={() => setOpen({ kind: "schedule", slug: routine.slug })}>
                      <MenuRow glyph="calendar" label={routine.schedule ? text("Change schedule…", "修改定时…") : text("Schedule…", "定时运行…")} />
                    </DropdownMenuItem>
                    <DropdownMenuItem asChild className={item}>
                      <a href={routineFileUrl(routine.slug)} download={`${routine.slug}.routine.md`}>
                        <MenuRow glyph="file-download" label={text("Download to share", "下载用于分享")} />
                      </a>
                    </DropdownMenuItem>
                    <DropdownMenuSeparator className={MENU_SEPARATOR} />
                    <DropdownMenuItem className={`${itemCls(false, true)} ${MENU_ITEM_STATES}`} onSelect={() => void remove(routine)}>
                      <MenuRow glyph="trash-bin-trash" label={text("Delete", "删除")} danger />
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </>
            )}
          />
        ))}
      </div>
      {words ? null : <div className="mt-6 empty:hidden"><SavedRecordingsSection unused /></div>}
      {open?.kind === "edit" ? (
        <RoutineDialog key={open.slug} slug={open.slug} onClose={() => setOpen(null)}
          onRun={(routine) => { setOpen(null); run(routine); }} />
      ) : null}
      {open?.kind === "run" && chosen ? <RunRoutineDialog routine={chosen} onClose={() => setOpen(null)} /> : null}
      {open?.kind === "schedule" && chosen ? <ScheduleRoutineDialog routine={chosen} onClose={() => setOpen(null)} /> : null}
      {importing ? (
        <ImportRoutineDialog onClose={() => onImport(false)}
          onSaved={(routine) => showToast(text(`${routine.title} is saved.`, `已保存 ${routine.title}。`))} />
      ) : null}
    </div>
  );
}
