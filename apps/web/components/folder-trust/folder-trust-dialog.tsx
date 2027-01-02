"use client";

import { useEffect, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { SolarIcon } from "@/components/solar-icons";
import { useTranslation } from "@/lib/i18n";
import { countText } from "@/lib/i18n/format";
import { kindName, reviewWords, type PendingFile, type TrustAnswer, type useFolderReview } from "@/lib/projects/folder-trust";

export type ReviewState = ReturnType<typeof useFolderReview>;

function FileRow({ file, checked, onCheck, startOpen, whole }: {
  file: PendingFile; checked: boolean; onCheck: (on: boolean) => void; startOpen: boolean; whole: ReviewState["whole"];
}) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(startOpen);
  /** All of a long file, once asked for. */
  const [all, setAll] = useState<PendingFile | null>(null);
  const [failed, setFailed] = useState(false);
  const shown = all ?? file;
  const showAll = async () => {
    try {
      const answer = await whole(file.path);
      // Another text by now is another question: the list is read again then.
      if (answer.sha256 === file.sha256) { setAll(answer); setFailed(false); } else setFailed(true);
    } catch { setFailed(true); }
  };
  const id = useId();
  return (
    <li className="min-w-0 py-2" data-trust-file={file.path}>
      <div className="flex items-center gap-3">
        <Checkbox checked={checked} onCheckedChange={(on) => onCheck(on === true)} aria-label={text(`Use ${file.path}`, `使用 ${file.path}`)} />
        <Button variant="ghost" className="h-auto min-w-0 flex-1 justify-start gap-2 px-2 py-1 text-left whitespace-normal"
          aria-expanded={open} aria-controls={id} onClick={() => setOpen((now) => !now)}>
          <span className="flex min-w-0 flex-1 flex-col">
            <span className="break-all">{file.path}{file.changed ? <span className="text-[var(--accent-orange)]"> · {text("changed", "有改动")}</span> : null}</span>
            <span className="text-fs-sm font-normal break-all text-text-muted">{kindName(file.kind, text)}{file.named_by?.length
              ? text(` · named by ${file.named_by.join(", ")}, not used without it`, ` · 由 ${file.named_by.join("、")} 引用；不使用此文件时，引用它的文件也不会使用`) : null}</span>
          </span>
          <SolarIcon name="alt-arrow-down" size={16} aria-hidden="true" className="op-disclosure-chev" />
        </Button>
      </div>
      <MotionDrawer open={open} id={id}>
        <pre className="mt-1 max-h-[280px] overflow-auto rounded-md bg-muted p-3 font-mono text-fs-xs whitespace-pre-wrap break-words" tabIndex={0}>{shown.text}</pre>
        {shown.marked ? <p className="mt-1 text-fs-sm text-[var(--accent-orange)]">{text(
          "This file holds characters that are not visible to you but are read by the agent. They are written as [U+…] above.",
          "这个文件中有你看不到、但 Agent 会读取的字符，上面以 [U+…] 的形式写出。")}</p> : null}
        {shown.cut ? (
          <div className="mt-1 flex flex-wrap items-center gap-2 text-fs-sm text-text-muted">
            <span>{text(`Only the beginning is shown; the file has ${countText(text, file.size)} bytes.`, `只显示开头部分，文件共 ${countText(text, file.size)} 字节。`)}</span>
            {all ? null : <Button variant="ghost" size="xs" onClick={() => void showAll()}>{text("Show All of It", "显示全部")}</Button>}
            {failed ? <span role="alert">{text("The rest could not be read.", "无法读取其余部分。")}</span> : null}
          </div>
        ) : null}
      </MotionDrawer>
    </li>
  );
}

/** The files a folder brings, each with its text, and the answers to them. With nothing waiting it says what holds
 *  now and changes it. */
export function FolderTrustDialog({ state, onClose }: { state: ReviewState; onClose: () => void }) {
  const { text } = useTranslation();
  const { review, error, busy, decide } = state;
  /** Files the person took off the list; by text, so that a file changed meanwhile counts as another. */
  const [left, setLeft] = useState<ReadonlySet<string>>(new Set());
  const { refresh } = state;
  useEffect(() => { void refresh(); }, [refresh]);
  if (!review) {
    return (
      <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="pr-8">{text("Files This Folder Brings", "这个文件夹带有的文件")}</DialogTitle>
            <DialogDescription role={error ? "alert" : "status"}>
              {error ? text(`They could not be read: ${error}`, `无法读取：${error}`) : text("Reading…", "正在读取…")}</DialogDescription>
          </DialogHeader>
          {error ? <DialogFooter><Button onClick={() => void refresh()}>{text("Try Again", "重试")}</Button></DialogFooter> : null}
        </DialogContent>
      </Dialog>
    );
  }
  const chosen = review.pending.filter((file) => !left.has(file.path + file.sha256));
  const answer = async (value: TrustAnswer) => { if (await decide(value, chosen, review.pending.filter((file) => !chosen.includes(file))) && value !== "reset") onClose(); };
  const waiting = review.state === "ask" && review.pending.length > 0;
  const settled = review.agreed.length + (review.declined?.length ?? 0) > 0;
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] grid-rows-[auto_minmax(0,1fr)_auto] sm:max-w-2xl" data-folder-trust={review.state}>
        <DialogHeader>
          <DialogTitle className="pr-8">{waiting ? text("Use the Files This Folder Brings?", "使用这个文件夹带有的文件？") : text("Files This Folder Brings", "这个文件夹带有的文件")}</DialogTitle>
          <DialogDescription className="break-words">
            <code>{review.folder}</code>{review.computer ? text(` on ${review.computer}`, `（位于 ${review.computer}）`) : null}<br />
            {waiting ? text(
              "Whoever wrote these files decides what they say. They instruct the agent or run programs on that computer without asking again. Until you agree they are not used.",
              "这些文件的内容由编写它们的人决定。它们会向 Agent 下达指令，或在该电脑上直接运行程序。在你同意之前不会使用它们。",
            ) : reviewWords(review, text)}
          </DialogDescription>
        </DialogHeader>
        <div className="min-h-0 overflow-y-auto">
          {waiting ? (
            <ul className="divide-y divide-border">
              {review.pending.map((file, index) => (
                <FileRow key={file.path + file.sha256} file={file} whole={state.whole} startOpen={index === 0} checked={!left.has(file.path + file.sha256)}
                  onCheck={(on) => setLeft((now) => {
                    const next = new Set(now);
                    if (on) next.delete(file.path + file.sha256); else next.add(file.path + file.sha256);
                    return next;
                  })} />
              ))}
            </ul>
          ) : review.state === "ask" && settled ? (
            <ul className="grid gap-1">
              {review.agreed.map((path) => <li key={path} className="break-all"><code>{path}</code></li>)}
              {(review.declined ?? []).map((path) => (
                <li key={path} className="break-all text-text-muted"><code>{path}</code> · {text("not used", "不使用")}</li>))}
            </ul>
          ) : null}
          {review.partial ? <p className="mt-2 text-fs-sm text-text-muted">{text(
            "The folder is too large to be looked through completely: the agent may come upon a file that is not listed here.",
            "文件夹过大，无法完整查看：Agent 可能会遇到未在此列出的文件。")}</p> : null}
          {error ? <p role="alert" className="mt-2 text-[var(--accent-orange)]">{error}</p> : null}
        </div>
        {review.by === "setting" && review.state === "all" ? null : (
          <DialogFooter>
            {review.state !== "off" ? <Button variant="ghost" disabled={busy} onClick={() => void answer("off")}>{text("Never Use Them", "不使用")}</Button> : null}
            {review.state !== "all" ? <Button variant="elevated" disabled={busy} onClick={() => void answer("always")}>{text("Always Trust This Folder", "始终信任此文件夹")}</Button> : null}
            {waiting ? (
              <Button disabled={busy || !chosen.length} onClick={() => void answer("files")}>
                {chosen.length === review.pending.length ? text("Use These Files", "使用这些文件")
                  : text(`Use ${chosen.length} of ${review.pending.length}`, `使用其中 ${chosen.length} 个`)}
              </Button>
            ) : review.state !== "ask" || settled ? (
              <Button disabled={busy} onClick={() => void answer("reset")}>{text("Review Again", "重新查看")}</Button>
            ) : null}
          </DialogFooter>
        )}
      </DialogContent>
    </Dialog>
  );
}
