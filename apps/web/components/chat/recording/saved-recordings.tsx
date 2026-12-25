"use client";

/**
 * The recordings on the disk, one row each with its steps, the way into a new
 * chat, and the deletion. Settings > Storage lists all; the Routines tab those
 * that no conversation shows, so that a recording whose App ended is found again.
 */
import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { ChevronRight, MessageSquarePlus, Trash2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { useRecordingStore } from "@/lib/recording/recording-store";
import { deleteRecording, putInNewChat, readRecordings, type SavedRecording, type SavedRecordings } from "@/lib/recording/saved-recordings";
import { sizeText } from "@/lib/settings/storage";
import { SettingsSection } from "../../settings/settings-ui";
import { RecordingSteps, useRecordingMeta } from "./recording-card";

const AT = { dateStyle: "medium", timeStyle: "short" } as const;
const WHEN = { en: new Intl.DateTimeFormat(undefined, AT), zh: new Intl.DateTimeFormat("zh-CN", AT) };
/** Rows shown before "Show more". */
const FIRST = 10;

const saidBy = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** The recordings; read again after a change here and when a recording ends or is put into a message. */
function useSavedRecordings(unused: boolean) {
  const [state, setState] = useState<{ data: SavedRecordings | null; error: string }>({ data: null, error: "" });
  const active = useRecordingStore((store) => store.active);
  const pending = useRecordingStore((store) => store.pending);
  const read = useCallback(async () => {
    try {
      const data = await readRecordings(unused);
      setState({ data, error: "" });
    } catch (error) {
      setState((kept) => ({ ...kept, error: saidBy(error) }));
    }
  }, [unused]);
  useEffect(() => { void read(); }, [read, active, pending]);
  return { ...state, read };
}

export function SavedRecordingsSection({ unused = false, onChanged }: { unused?: boolean; onChanged?: () => void }) {
  const { text } = useTranslation();
  const { data, error, read } = useSavedRecordings(unused);
  const pending = useRecordingStore((store) => store.pending);
  const [all, setAll] = useState(false);
  const [working, setWorking] = useState<string | null>(null);
  const waiting = new Set(Object.values(pending).map((one) => one.id));
  // On the Routines tab one that is in a message already is not offered a second time.
  const rows = (data?.rows ?? []).filter((row) => !unused || !waiting.has(row.id));

  const remove = async (row: SavedRecording) => {
    if (!(await confirmAction({
      title: text("Delete this recording?", "删除这次录制？"),
      description: row.shown
        ? text("Its steps and pictures are deleted from this computer, also for the conversations that show it. This cannot be undone.",
          "它的步骤和截图会从这台电脑上删除，显示它的会话也将无法再查看。此操作无法撤销。")
        : text("Its steps and pictures are deleted from this computer. This cannot be undone.", "它的步骤和截图会从这台电脑上删除。此操作无法撤销。"),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    }))) return;
    setWorking(row.id);
    try {
      const { freed, left } = await deleteRecording(row.id);
      showToast(left ? text("The recording is deleted, except files that are in use.", "录制已删除，正在使用的文件除外。")
        : text(`The recording is deleted. Freed ${sizeText(freed)}.`, `录制已删除，释放 ${sizeText(freed)}。`), { tone: left ? "warn" : "info" });
      onChanged?.();
    } catch (failure) {
      showToast(`${text("The recording was not deleted: ", "未能删除录制：")}${saidBy(failure)}`, { tone: "error", duration: 8000 });
    }
    setWorking(null);
    await read();
  };

  // Most people have none: nothing is said about them, not while they are looked for either.
  if (!rows.length && (unused || !error)) return null;
  const shown = all ? rows : rows.slice(0, FIRST);
  return (
    <SettingsSection
      title={unused ? text("Recordings you have not used", "尚未使用的录制") : text("Recordings of tasks", "任务录制")}
      description={unused
        ? text("Recorded, but never sent in a conversation, for example because the App ended. Use one to make a routine or a workflow of it.",
          "已录制，但没有在任何会话里发送过，例如 App 在录制时退出。可以用它们生成 routine 或 workflow。")
        : text("A recording is deleted with the last conversation that shows it.", "录制会随最后一个显示它的会话一起删除。")}
    >
      {error ? (
        <div className="flex flex-wrap items-center justify-between gap-3 py-4">
          <p role="alert" className="text-fs-base text-text-primary">{text("Couldn't read the recordings: ", "无法读取录制：")}{error}</p>
          <Button variant="elevated" onClick={() => void read()}>{text("Try again", "重试")}</Button>
        </div>
      ) : null}
      {shown.map((row) => (
        <RecordingRow key={row.id} row={row} usable={data?.usable === true} busy={working !== null} deleting={working === row.id}
          onDelete={() => void remove(row)} />
      ))}
      {rows.length > shown.length ? (
        <div className="py-3">
          <Button variant="ghost" onClick={() => setAll(true)}>{text(`Show all ${rows.length}`, `显示全部 ${rows.length} 个`)}</Button>
        </div>
      ) : null}
    </SettingsSection>
  );
}

function RecordingRow({ row, usable, busy, deleting, onDelete }: {
  row: SavedRecording; usable: boolean; busy: boolean; deleting: boolean; onDelete: () => void;
}) {
  const { text, locale } = useTranslation();
  const meta = useRecordingMeta();
  const [open, setOpen] = useState(false);
  const when = WHEN[locale].format(row.started_at * 1000);
  const more = row.shown - row.conversations.length;
  const purpose = row.purpose === "routine" ? text("For a routine", "用于 routine")
    : row.purpose === "workflow" ? text("For a workflow", "用于 workflow") : text("As context", "作为上下文");
  return (
    <div className="py-4">
      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
        <div className="min-w-0 flex-1 basis-56">
          <Button type="button" variant="ghost" className="-ml-2 max-w-full" aria-expanded={open} disabled={!usable}
            onClick={() => setOpen(!open)}>
            <span className="truncate">{when}</span>
            {usable ? <ChevronRight className={`op-disclosure-chev ${open ? "rotate-90" : ""}`} aria-hidden="true" /> : null}
          </Button>
          <p className="text-fs-xs text-text-muted">{[purpose, meta(row), sizeText(row.bytes)].join(" · ")}</p>
          {row.shown ? (
            <p className="text-fs-xs text-text-muted">
              {text("Shown in ", "显示在 ")}
              {row.conversations.map((one, index) => (
                <span key={one.id}>
                  {index ? text(", ", "、") : null}
                  <Link className="underline-offset-2 hover:underline" href={`/s/${encodeURIComponent(one.id)}`}>{one.title || text("Untitled", "未命名")}</Link>
                </span>
              ))}
              {more && row.conversations.length ? text(` and ${more} more`, ` 等 ${row.shown} 个会话`)
                : more ? text(more === 1 ? "1 conversation" : `${more} conversations`, `${more} 个会话`) : null}
            </p>
          ) : null}
        </div>
        {row.recording ? <Badge variant="secondary" dot>{text("Recording now", "正在录制")}</Badge> : (
          <div className="flex items-center gap-1">
            {usable && row.steps ? (
              <Button type="button" variant="elevated" size="sm" disabled={busy} onClick={() => void putInNewChat(row)}>
                <MessageSquarePlus aria-hidden="true" />{text("Use in a new chat", "在新对话中使用")}
              </Button>
            ) : null}
            <Button type="button" variant="ghost" size="icon-sm" disabled={busy} onClick={onDelete}
              aria-label={text(`Delete the recording of ${when}`, `删除 ${when} 的录制`)} data-tip={text("Delete", "删除")}>
              {deleting ? <Spinner /> : <Trash2 aria-hidden="true" />}
            </Button>
          </div>
        )}
      </div>
      <RecordingSteps id={row.id} open={open} explain />
    </div>
  );
}
