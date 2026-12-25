"use client";

/** How far a conversation on its way to another computer is, and how a move ended. */
import { Progress } from "@/components/ui/progress";
import { useTranslation } from "@/lib/i18n";
import { errorWords, movePercent, type Move } from "@/lib/own-computers/own-computers";

const MEGABYTE = 1024 * 1024;

export function MoveProgress({ move }: { move: Move }) {
  const { text } = useTranslation();
  const stage = {
    packing: text("Collecting the conversation and the project…", "正在整理会话和项目…"),
    sending: move.total > MEGABYTE
      ? text(`Transferring, ${(move.done / MEGABYTE).toFixed(1)} of ${(move.total / MEGABYTE).toFixed(1)} MB`,
        `正在传输，${(move.done / MEGABYTE).toFixed(1)} / ${(move.total / MEGABYTE).toFixed(1)} MB`)
      : text("Transferring…", "正在传输…"),
    arriving: text("Putting it in place…", "正在写入目标电脑…"),
    leaving: text("Finishing…", "正在完成…"),
    done: text("Done", "已完成"),
  }[move.stage];
  return (
    <div className="flex flex-col gap-2" role="status">
      <span className="text-fs-base text-text-muted">{stage}</span>
      <Progress value={movePercent(move)} aria-label={stage} />
    </div>
  );
}

export function MoveOutcome({ move }: { move: Move }) {
  const { text } = useTranslation();
  if (move.state === "cancelled") {
    return <p className="text-fs-base text-text-muted">{text("Cancelled. Nothing was changed on either computer.", "已取消。两台电脑上都没有改动。")}</p>;
  }
  if (move.state === "interrupted") {
    return (
      <p role="alert" className="text-fs-base text-text-muted">
        {text("Interrupted, because OpenProgram ended. Try again goes on where it was.", "OpenProgram 已退出，移动被中断。重试会从中断处继续。")}
      </p>
    );
  }
  if (move.state === "failed") {
    return <p role="alert" className="text-fs-base text-destructive">{errorWords(move.error, move.message, move.name, text)}</p>;
  }
  const place = move.project?.folder;
  const where = move.way === "there" ? move.name : text("this computer", "这台电脑");
  return (
    <div className="flex flex-col gap-1 text-fs-base text-text-muted">
      <p>{move.way === "there"
        ? text(`The conversation is on ${where}.`, `会话已在 ${where} 上。`)
        : text("The conversation is on this computer.", "会话已在这台电脑上。")}
      {move.used_again ? text(" The copy it came from is used again.", " 原来的那一份已重新启用。") : move.archived === false
        ? move.files_changed
          ? text(" The project's files were changed where it came from before the move was complete. The changes did not go along, so the conversation is on both computers now.", " 移动完成之前，原来那台电脑上的项目文件又有改动。这些改动没有随之移动，因此会话在两台电脑上各有一份。")
          : text(" It went on where it was meanwhile, so it is on both computers now.", " 期间原会话又有新消息，因此两台电脑上各有一份。")
        : text(" The copy it came from is archived.", " 原来的那一份已归档。")}</p>
      {move.project?.ignored?.kept.length ? <p className="[overflow-wrap:anywhere]">{text(`These were there already and stay: ${move.project.ignored.kept.join(", ")}`, `以下文件在目标位置已存在并保留：${move.project.ignored.kept.join("、")}`)}</p> : null}
      {place ? <p className="[overflow-wrap:anywhere]">{text(`Project folder: ${place}`, `项目文件夹：${place}`)}{move.project?.branch ? ` (${move.project.branch})` : ""}</p> : null}
    </div>
  );
}
