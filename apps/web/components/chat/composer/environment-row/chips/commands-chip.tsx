"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { useBoundChat } from "@/components/chat/top-bar/bound-chat";
import type { FolderTarget, ProjectCommands } from "@/lib/projects/project-commands";
import { CommandList } from "@/components/project-commands/command-list";
import { RunDialog } from "@/components/project-commands/run-dialog";
import { Turning } from "@/components/ui/spinner";
import { SolarIcon } from "@/components/solar-icons";
import { buttonVariants } from "@/components/ui/button";
import { MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { addToDraft } from "@/lib/chat/add-to-draft";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { PREPARE } from "@/lib/projects/project-commands";
import { useProjectCommands } from "@/lib/projects/use-project-commands";
import { useSessionStore } from "@/lib/session-store";
import { cn } from "@/lib/utils";

/** The commands one repeats in the chat's folder: start, test, build and the
 *  person's own, with how the last run of each stands, and what installs a new
 *  worktree's packages. Drawn when the project has any. On the phone, where a
 *  conversation's details hold the whole list, only what runs, failed or is
 *  still to be prepared has a chip (`quiet`). `given`: the commands, read by
 *  its caller; `ask`: what `/run` or the shortcut asks for, a new object each time. */
export function CommandsChip({ quiet = false, target, place, chat, given, ask }: {
  quiet?: boolean; target: FolderTarget | null; place: string; chat: string | null;
  given?: ProjectCommands | null; ask?: { name: string } | null;
}) {
  const { text } = useTranslation();
  const { sessionId } = useBoundChat();
  const state = useProjectCommands(target, place, given);
  const [open, setOpen] = useState(false);
  const [output, setOutput] = useState<string | null>(null);
  const { shown, error, run } = state;
  /** What `/run` asked for before the commands were read. */
  const asked = useRef<string | null>(null);
  const [drawnChat, setDrawnChat] = useState(chat);
  if (drawnChat !== chat) {
    setDrawnChat(chat);
    setOutput(null);
    setOpen(false);
  }

  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);
  useEffect(() => { asked.current = null; }, [chat]);
  const answer = useCallback((name: string) => {
    if (!target) return showToast(text("This chat works in no project folder.", "此对话不在任何项目文件夹中工作。"), { tone: "warn" });
    if (!shown) {
      if (error) return showToast(error, { tone: "error" });
      asked.current = name;
      return;
    }
    if (!shown.folder) {
      return showToast(text("The commands of a project run on this computer, and this project is on another machine.",
        "项目的命令在这台电脑上运行，而这个项目在另一台机器上。"), { tone: "warn" });
    }
    const commands = shown.commands;
    const found = commands.find((item) => item.name.toLowerCase() === name.toLowerCase());
    if (found) return void run(found.name);
    if (shown.prepare?.command && ["prepare", "准备"].includes(name.toLowerCase())) return void run(PREPARE);
    if (name) showToast(text(`This project has no command called ${name}.`, `此项目没有名为 ${name} 的命令。`), { tone: "warn" });
    if (!commands.length && !shown.prepare) {
      if (!name) showToast(text("No commands were found in this project. Add one in the project's settings.",
        "没有在此项目中找到命令。可以在项目设置中添加。"), { link: { label: text("Projects", "项目"), href: "/projects" } });
      return;
    }
    if (quiet && sessionId) {
      // The phone's own page; the desktop's window loads none of the phone's code.
      void import("@/components/phone/phone-nav").then(({ openDetails }) => openDetails(sessionId, "commands"));
    }
    else setOpen(true);
  }, [target, shown, error, run, quiet, sessionId, text]);
  const latest = useRef(answer);
  useLayoutEffect(() => { latest.current = answer; });
  const answered = useRef<object | null>(null);
  useEffect(() => {
    if (!ask || answered.current === ask) return;
    answered.current = ask;
    latest.current(ask.name);
  }, [ask]);
  useEffect(() => {
    const name = asked.current;
    if (name === null || (!shown && !error)) return;
    asked.current = null;
    answer(name);
  }, [shown, error, answer]);

  const prepare = shown?.prepare;
  const running = shown?.commands.filter((item) => item.run?.status === "running") ?? [];
  const failed = shown?.commands.find((item) => item.run?.status === "failed");
  const preparing = prepare?.run?.status === "running";
  const prepareFailed = prepare?.run?.status === "failed";
  const due = Boolean(shown?.worktree && prepare?.due);
  const matters = preparing || prepareFailed || due || running.length > 0 || Boolean(failed);
  const visible = Boolean(shown && (quiet ? matters : shown.commands.length || prepare?.command));
  const label = preparing ? text("Preparing…", "准备中…")
    : prepareFailed ? text("Preparing failed", "准备失败")
    : running.length ? (running.length > 1 ? text(`${running.length} running`, `${running.length} 个运行中`) : `${running[0].name}…`)
    : due ? text("Prepare", "准备")
    : failed ? text(`${failed.name} failed`, `${failed.name} 失败`) : text("Commands", "命令");
  const bad = !preparing && !running.length && (prepareFailed || Boolean(failed));

  return (
    <>
      {visible ? (
        <Popover open={open} onOpenChange={(next) => {
          if (next) {
            window.dispatchEvent(new Event("topbar-close-menus"));
            void state.refresh();
          }
          setOpen(next);
        }}>
          <HoverTip label={<TipBody title={text("Commands of this project", "此项目的命令")}
            detail={due ? text("The packages of this worktree are not installed yet", "这个 worktree 的软件包尚未安装")
              : text("Start, test, build, and your own", "启动、测试、构建和自定义命令")} />}>
            <PopoverTrigger asChild>
              <button type="button" className={cn(buttonVariants({ variant: "elevated", size: "sm" }), "status-badge", bad && "text-[var(--accent-orange)]")}
                data-technical={matters ? undefined : ""} aria-label={text("Commands of this project", "此项目的命令")}
                data-commands-chip={preparing || running.length ? "running" : bad ? "failed" : due ? "due" : "idle"}>
                <Turning active={Boolean(preparing || running.length)}>
                  <SolarIcon name={preparing || running.length ? "refresh" : bad ? "danger-triangle" : "programming"} size={16} fit="fill" aria-hidden="true" />
                </Turning>
                <span className="badge-short max-w-[160px] truncate">{label}</span>
              </button>
            </PopoverTrigger>
          </HoverTip>
          <PopoverContent side="top" align="start" sideOffset={10} className="w-auto border-0 bg-transparent p-0 shadow-none">
            <div className={`${MENU_PANEL} max-h-[min(480px,70vh)] w-[min(380px,calc(100vw-24px))] overflow-y-auto`}>
              <CommandList state={state} large={quiet} onShow={(name) => { setOpen(false); setOutput(name); }} />
            </div>
          </PopoverContent>
        </Popover>
      ) : null}
      {output && target ? (
        <RunDialog state={state} name={output} target={target} onClose={() => setOutput(null)}
          onAsk={(question) => { addToDraft(chat, question); useSessionStore.getState().focusComposer(); }} />
      ) : null}
    </>
  );
}
