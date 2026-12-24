"use client";

/**
 * A routine from a file somebody shared: chosen or dropped, shown whole, and
 * saved only after that. The agent does what a routine says, so its steps are
 * read by a person first.
 */
import { useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useTranslation } from "@/lib/i18n";
import { importRoutine, previewRoutine, type RoutineDetail, type RoutinePreview } from "@/lib/routines/routines";

const MAX_BYTES = 256 * 1024;

export function ImportRoutineDialog({ onSaved, onClose }: { onSaved: (routine: RoutineDetail) => void; onClose: () => void }) {
  const { text } = useTranslation();
  const picker = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState("");
  const [preview, setPreview] = useState<RoutinePreview | null>(null);
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const taken = Boolean(preview?.saved_already) && title.trim() === preview?.title;

  const work = async (step: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await step();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
    setBusy(false);
  };
  const open = (chosen: File | undefined) => {
    if (!chosen || busy) return;
    void work(async () => {
      if (chosen.size > MAX_BYTES) throw new Error(text("The file is larger than 256 KB, which no routine is.", "文件超过 256 KB，不是 routine 文件。"));
      const found = await previewRoutine(await chosen.text(), chosen.name);
      setFile(chosen.name);
      setPreview(found);
      setTitle(found.title);
    });
  };
  const save = (replace: boolean) => {
    if (!preview) return;
    void work(async () => {
      const saved = await importRoutine(preview.text, { file, title: title.trim(), replace });
      onSaved(saved);
      onClose();
    });
  };

  return (
    <Dialog open onOpenChange={(next) => { if (!next && !busy) onClose(); }}>
      <DialogContent
        className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[640px]"
        onDragOver={(event) => event.preventDefault()}
        onDrop={(event) => { event.preventDefault(); open(event.dataTransfer.files[0]); }}
      >
        <DialogHeader>
          <DialogTitle>{text("Import a routine", "导入 routine")}</DialogTitle>
          <DialogDescription>
            {preview
              ? text("The agent does what a routine says. Read all of it before you save it.", "Agent 会照 routine 的内容做。保存之前请完整阅读。")
              : text("Choose or drop a file that was downloaded from Routines, or any skill file with numbered steps.",
                "选择或拖入从 Routines 下载的文件，或任何包含编号步骤的技能文件。")}
          </DialogDescription>
        </DialogHeader>
        <input
          ref={picker}
          type="file"
          accept=".md,.markdown,.txt,text/markdown,text/plain"
          className="hidden"
          aria-label={text("Routine file", "Routine 文件")}
          onChange={(event) => { open(event.target.files?.[0]); event.target.value = ""; }}
        />
        {preview ? (
          <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-0.5 pr-1">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="routine-import-name">{text("Name", "名称")}</Label>
              <Input id="routine-import-name" value={title} disabled={busy} onChange={(event) => setTitle(event.target.value)} />
              {taken ? (
                <p className="text-fs-xs text-text-muted">
                  {text("You have a routine of this name. Give this one another name, or replace yours.", "已经有同名的 routine。请改名，或替换原有的。")}
                </p>
              ) : null}
            </div>
            {preview.hidden ? (
              <p role="note" className="text-fs-xs text-destructive">
                {text(`The file has ${preview.hidden} characters that are not visible. They were taken out.`, `文件里有 ${preview.hidden} 个不可见字符，已经去掉。`)}
              </p>
            ) : null}
            {preview.unread.length ? (
              <p role="note" className="text-fs-xs text-destructive">
                {text("These lines belong to no part of a routine and are not saved:", "这些内容不属于 routine 的任何部分，不会保存：")}
                {" "}<code>{preview.unread.slice(0, 5).join(" · ")}{preview.unread.length > 5 ? " …" : ""}</code>
              </p>
            ) : null}
            <pre className="min-h-0 rounded-lg border border-border p-3 font-mono text-fs-xs break-words whitespace-pre-wrap" tabIndex={0}
              aria-label={text("Text of the routine", "Routine 的文本")}>{preview.text}</pre>
          </div>
        ) : null}
        {error ? <div role="alert" className="text-fs-xs text-destructive">{error}</div> : null}
        <DialogFooter>
          <Button type="button" variant={preview ? "ghost" : "default"} className={preview ? "sm:mr-auto" : "sm:order-last"}
            disabled={busy} onClick={() => picker.current?.click()}>
            {preview ? text("Choose another file…", "选择其他文件…") : text("Choose file…", "选择文件…")}
          </Button>
          <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
          {preview ? (
            <Button type="button" variant={taken ? "destructive" : "default"} disabled={busy || !title.trim()} onClick={() => save(taken)}>
              {taken ? text("Replace", "替换") : text("Save routine", "保存 routine")}
            </Button>
          ) : null}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
