"use client";

/**
 * One routine, to read and to change: as fields, or as the text of its file,
 * which also holds what the fields cannot show. A routine that changed since
 * it was opened (the agent wrote a correction down) is not overwritten: the
 * dialog says so and reads it again on request. The last change, by whoever
 * made it, can be taken back.
 */
import { useCallback, useEffect, useState } from "react";
import { Undo2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { CopyButton } from "@/components/ui/copy-button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { HttpError } from "@/lib/net/fetch-client";
import { showToast } from "@/lib/format-utils/toast";
import { changeRoutine, readRoutine, restoreRoutine, type RoutineDetail, type RoutineParts } from "@/lib/routines/routines";
import { RoutineForm } from "./routine-form";

const partsOf = ({ title, description, inputs, steps, checks, corrections }: RoutineDetail): RoutineParts =>
  ({ title, description, inputs, steps, checks, corrections });

export function RoutineDialog({ slug, onRun, onClose }: {
  slug: string; onRun?: (routine: RoutineDetail) => void; onClose: () => void;
}) {
  const { text } = useTranslation();
  const [saved, setSaved] = useState<RoutineDetail | null>(null);
  const [parts, setParts] = useState<RoutineParts | null>(null);
  const [source, setSource] = useState("");
  const [asText, setAsText] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ message: string; code?: string } | null>(null);

  const show = useCallback((routine: RoutineDetail) => {
    setSaved(routine);
    setParts(partsOf(routine));
    setSource(routine.text);
    setAsText((was) => was || routine.unread.length > 0);
    setError(null);
  }, []);
  const read = useCallback(async () => {
    setError(null);
    try {
      show(await readRoutine(slug));
    } catch (cause) {
      const code = cause instanceof HttpError ? cause.code : undefined;
      setError({ message: cause instanceof Error ? cause.message : String(cause), code });
    }
  }, [slug, show]);
  useEffect(() => { void read(); }, [read]);

  const dirty = saved !== null && parts !== null
    && (asText ? source !== saved.text : JSON.stringify(parts) !== JSON.stringify(partsOf(saved)));
  const save = async () => {
    if (!saved || !parts) return;
    setBusy(true);
    setError(null);
    try {
      const kept = {
        ...parts,
        inputs: parts.inputs.filter((input) => input.name.trim() || input.description.trim() || input.default.trim()),
      };
      await changeRoutine(slug, saved.sha256, asText ? { text: source } : { routine: kept });
      onClose();
    } catch (cause) {
      const code = cause instanceof HttpError ? cause.code : undefined;
      setError({ message: cause instanceof Error ? cause.message : String(cause), code });
      setBusy(false);
    }
  };

  const restore = async () => {
    setBusy(true);
    try {
      show(await restoreRoutine(slug));
      showToast(text("The version before the last change is back. Do it again to return the change.", "已恢复到上一次修改之前的版本。再次点击可恢复该修改。"));
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : String(cause) });
    }
    setBusy(false);
  };
  /** Escape and a click outside ask before what was typed is lost; Cancel says it already. */
  const leave = async () => {
    if (busy) return;
    if (!dirty || await confirmAction({
      title: text("Discard your changes?", "放弃修改？"),
      description: text("What you changed in this routine is not saved.", "你对这个 routine 的修改还没有保存。"),
      confirmLabel: text("Discard", "放弃"),
      cancelLabel: text("Keep editing", "继续修改"),
      destructive: true,
    })) onClose();
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open) void leave(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[680px]">
        <DialogHeader>
          <DialogTitle>{saved?.title ?? text("Routine", "Routine")}</DialogTitle>
          <DialogDescription>
            {text("The agent follows this each time the routine runs.", "每次运行这个 routine 时，agent 都按这里的内容做。")}
          </DialogDescription>
        </DialogHeader>
        <form className="flex min-h-0 flex-1 flex-col gap-4" onSubmit={(event) => { event.preventDefault(); void save(); }}>
          <div className="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto px-0.5 pr-1">
            {saved && parts ? (
              <>
                {saved.unread.length ? (
                  <p role="note" className="text-fs-xs text-text-muted">
                    {text("This file has lines the form cannot show, so it is changed as text:", "这个文件里有表单无法显示的内容，因此以文本方式修改：")}
                    {" "}<code>{saved.unread.slice(0, 3).join(" · ")}</code>
                  </p>
                ) : null}
                {saved.secrets.length ? (
                  <p role="note" className="text-fs-xs text-destructive">
                    {text(`It holds what looks like a secret (${saved.secrets.join(", ")}). Take it out before you share the file.`,
                      `其中有看起来像密钥的内容（${saved.secrets.join("、")}）。分享文件之前请先删除。`)}
                  </p>
                ) : null}
                {asText ? (
                  <Textarea
                    className="min-h-[320px] flex-1 font-mono text-fs-xs"
                    aria-label={text("Text of the routine", "Routine 的文本")}
                    disabled={busy}
                    value={source}
                    onChange={(event) => setSource(event.target.value)}
                  />
                ) : <RoutineForm parts={parts} disabled={busy} onChange={setParts} />}
                <p className="flex min-w-0 items-center gap-2 text-fs-xs text-text-muted">
                  <span className="min-w-0 truncate" data-tip={saved.path}>{saved.path}</span>
                  <CopyButton value={saved.path} label={text("Copy path", "复制路径")} />
                </p>
                {saved.previous ? (
                  <Button type="button" variant="ghost" size="sm" className="self-start" disabled={busy || dirty} onClick={() => void restore()}>
                    <Undo2 aria-hidden />
                    {text("Take the last change back", "撤销上一次修改")}
                  </Button>
                ) : null}
              </>
            ) : error ? null : <DelayedLoading label={text("Loading…", "正在加载…")} />}
          </div>
          {error ? (
            <div role="alert" className="flex flex-wrap items-center justify-between gap-2 text-fs-xs text-destructive">
              <span>{error.code === "changed"
                ? text("This routine changed since you opened it. Your changes here are not saved.", "打开之后这个 routine 已被修改，你在这里的更改没有保存。")
                : error.message}</span>
              {!saved || error.code === "changed" ? (
                <Button type="button" variant="elevated" size="sm" onClick={() => void read()}>
                  {saved ? text("Show the current version", "显示当前版本") : text("Try again", "重试")}
                </Button>
              ) : null}
            </div>
          ) : null}
          <DialogFooter>
            {saved && !saved.unread.length ? (
              <Button type="button" variant="ghost" className="sm:mr-auto" disabled={busy || dirty} onClick={() => setAsText(!asText)}>
                {asText ? text("Edit as fields", "以表单修改") : text("Edit as text", "以文本修改")}
              </Button>
            ) : null}
            {saved && onRun ? (
              <Button type="button" variant="elevated" disabled={busy || dirty} onClick={() => onRun(saved)}>{text("Run…", "运行…")}</Button>
            ) : null}
            <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>
              {dirty ? text("Cancel", "取消") : text("Close", "关闭")}
            </Button>
            <Button type="submit" disabled={busy || !dirty}>{text("Save", "保存")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
