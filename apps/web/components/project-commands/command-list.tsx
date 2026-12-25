"use client";

import { Turning } from "@/components/ui/spinner";
import { SolarIcon, type SolarIconName } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { GROUP_LABEL, MENU_NOTE, MENU_NOTE_ERROR, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { MenuCheck } from "@/components/ui/menu/menu-check";
import { useTranslation } from "@/lib/i18n";
import { PREPARE, runWords, setCommands, type CommandRun, type ProjectCommand } from "@/lib/projects/project-commands";
import type { useProjectCommands } from "@/lib/projects/use-project-commands";
import { cn } from "@/lib/utils";

export type CommandsState = ReturnType<typeof useProjectCommands>;

const RUN_ICONS: Record<CommandRun["status"], SolarIconName> = {
  running: "refresh", passed: "check-circle", failed: "close-circle", stopped: "stop", unknown: "danger-triangle",
};
const RUN_TONES: Partial<Record<CommandRun["status"], string>> = {
  passed: "text-[var(--accent-green)]", failed: "text-[var(--accent-orange)]", unknown: "text-[var(--accent-orange)]",
};

/** What the last run of a command came to, as an icon that names it. */
export function RunMark({ run }: { run: CommandRun | null }) {
  const { text } = useTranslation();
  const words = run ? runWords(run, text) : text("Run", "运行");
  return (
    <span role="img" aria-label={words} data-tip={words} className={cn("flex size-4 shrink-0", run && RUN_TONES[run.status])}>
      <Turning active={run?.status === "running"}>
        <SolarIcon name={run ? RUN_ICONS[run.status] : "play"} size={16} fit="fill" aria-hidden="true" />
      </Turning>
    </span>
  );
}

/** The commands of a folder as rows of a menu or of the phone's page: a click runs one, or shows the one that
 *  runs; its output stays one click away. What prepares the folder stands first while it is due. */
export function CommandList({ state, onShow, large = false }: {
  state: CommandsState;
  /** Show the output of the last run of the command with this name. */
  onShow: (name: string) => void;
  /** Rows for a finger. */
  large?: boolean;
}) {
  const { text } = useTranslation();
  const { shown, error, busy, run, stop, act } = state;
  if (!shown) {
    return <div className={cn(MENU_NOTE, error && MENU_NOTE_ERROR, "whitespace-normal")} role={error ? "alert" : "status"}>
      {error ?? text("Reading the project's commands…", "正在读取项目的命令…")}</div>;
  }
  const { commands, prepare } = shown;

  const row = (name: string, label: string, last: CommandRun | null, command: string, tip: string) => {
    const running = last?.status === "running";
    return (
      <div key={name} className="flex items-center" data-command-row={name} data-state={last?.status ?? "idle"}>
        <button type="button" data-tip={tip}
          className={cn(itemCls(false), "min-w-0 flex-1 text-left", large && "min-h-11", busy && "pointer-events-none opacity-50")}
          onClick={() => (running ? onShow(name) : void run(name))}>
          <RunMark run={last} />
          <span className="min-w-0 flex-1 truncate">{label}</span>
          <span className="min-w-0 max-w-[50%] truncate text-text-muted">{running ? last.last_line || command : command}</span>
        </button>
        {last ? (
          <Button variant="ghost" size={large ? "icon-lg" : "icon-xs"} onClick={() => onShow(name)}
            aria-label={text(`Output of ${label}`, `${label} 的输出`)} data-tip={text("Output", "输出")}>
            <SolarIcon name="document-text" size={16} aria-hidden="true" />
          </Button>
        ) : null}
        {running ? (
          <Button variant="ghost" size={large ? "icon-lg" : "icon-xs"} disabled={Boolean(busy)} onClick={() => void stop(name)}
            aria-label={text(`Stop ${label}`, `停止 ${label}`)} data-tip={text("Stop", "停止")}>
            <SolarIcon name="stop" size={16} aria-hidden="true" />
          </Button>
        ) : null}
      </div>
    );
  };

  const preparation = prepare?.command ? (
    <div data-prepare={prepare.due ? "due" : prepare.run?.status ?? "done"}>
      <div className={GROUP_LABEL}>{shown.worktree ? text("Prepare this worktree", "准备这个 worktree") : text("Prepare this folder", "准备这个文件夹")}</div>
      {row(PREPARE, prepare.run && !prepare.due ? text("Prepare again", "重新准备") : text("Prepare", "准备"), prepare.run, prepare.command,
        `${prepare.command}${prepare.own || !prepare.source ? "" : `\n${prepare.source}`}`)}
      {prepare.run?.status === "failed" ? (
        <div className={cn(MENU_NOTE, MENU_NOTE_ERROR, "whitespace-normal")} role="alert">
          {text(`${runWords(prepare.run, text)}. The folder can be used all the same; packages may be missing.`,
            `${runWords(prepare.run, text)}。文件夹仍可使用，但可能缺少软件包。`)}
        </div>
      ) : null}
      <button type="button" role="menuitemcheckbox" aria-checked={prepare.for_new}
        className={cn(itemCls(false), "w-full text-left", large && "min-h-11", busy && "pointer-events-none opacity-50")}
        data-tip={text("The command as it is now is kept: a file that changes later does not change what runs.",
          "保存的是现在这条命令：以后文件有改动，运行的命令也不会变。")}
        onClick={() => void act(PREPARE, (of) => setCommands(of, prepare.for_new
          ? { prepare_new: false } : { prepare: prepare.command, prepare_new: true }))}>
        {prepare.for_new ? <MenuCheck /> : <span className="size-4 shrink-0" />}
        <span className="min-w-0 flex-1 truncate">{text("Run it in every new worktree", "在每个新 worktree 中自动运行")}</span>
      </button>
    </div>
  ) : null;
  const first = prepare?.due || prepare?.run?.status === "running";

  const failed = commands.filter((item) => item.run?.status === "failed");
  return (
    <>
      {first ? preparation : null}
      {first && commands.length ? <div className={MENU_SEPARATOR} /> : null}
      {commands.length ? <div className={GROUP_LABEL}>{text("Commands", "命令")}</div> : null}
      {commands.map((item: ProjectCommand) => row(item.name, item.name, item.run, item.command,
        `${item.command}\n${item.folder}${item.source ? `\n${item.source}` : ""}`))}
      {failed.map((item) => (
        <div key={item.name} className={cn(MENU_NOTE, MENU_NOTE_ERROR, "whitespace-normal")} role="alert">
          {item.name}: {runWords(item.run!, text)}{item.run!.last_line ? ` · ${item.run!.last_line}` : ""}
          {prepare?.due && prepare.command ? ` ${text("The packages of this folder are not installed; run Prepare first.",
            "这个文件夹的软件包尚未安装，请先运行“准备”。")}` : ""}
        </div>
      ))}
      {!first && preparation ? <><div className={MENU_SEPARATOR} />{preparation}</> : null}
      {error ? <div className={cn(MENU_NOTE, MENU_NOTE_ERROR, "whitespace-normal")} role="alert">{error}</div> : null}
    </>
  );
}
