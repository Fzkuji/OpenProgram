"use client";

/**
 * The files a pull request changes, with the diff the Review pane draws. A
 * page of them is read when the section is opened. A comment on a line is
 * kept with the ones of the person's review and sent with it.
 */
import { useCallback, useEffect, useId, useRef, useState } from "react";

import { rowLine, type DiffLine } from "@/components/center-tabs/review/review-diff-rows";
import { ReviewDiff } from "@/components/center-tabs/review/review-diff";
import type { ReviewComment } from "@/components/center-tabs/review/review-tab-types";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { openInBrowser } from "@/lib/desktop/open-in-browser";
import { changesPage, hostWords } from "@/lib/git/hosts";
import type { ChangedFile, LineComment, PullRequest, PullRequestChanges } from "@/lib/git/pull-requests";
import { useTranslation } from "@/lib/i18n";

import type { Ask } from "./pull-request-detail";

/** So few files are shown with their diffs open. */
const FEW_FILES = 3;

type ChangeLines = (change: (lines: LineComment[]) => LineComment[]) => void;

function File({ file, head, url, lines, onLines, startOpen }: {
  file: ChangedFile;
  head: string;
  url: string;
  lines: readonly LineComment[];
  /** Absent where no comment can be written. */
  onLines?: ChangeLines;
  startOpen: boolean;
}) {
  const { text } = useTranslation();
  const { service, one, zh, gap } = hostWords(url);
  const [open, setOpen] = useState(startOpen);
  const drawer = useId();
  const mine = lines.filter((row) => row.path === file.path && row.head === head);
  const comments: ReviewComment[] = mine.map((row) => ({ ...row, scope: "branch", rel: row.path }));
  const kind = file.op === "add" ? text("new", "新增") : file.op === "delete" ? text("deleted", "已删除") : file.op === "rename" ? text("renamed", "已重命名") : null;

  function comment(row: DiffLine, body: string) {
    const { side, line } = rowLine(row);
    onLines?.((all) => [...all, {
      id: `${head.slice(0, 12)}:${file.path}:${side}:${line}:${Date.now()}`, path: file.path, side, line, quote: row.text.slice(1), body: body.trim(), head,
    }]);
  }

  return (
    <div className="rounded-md border">
      <div className="flex items-center gap-[8px] px-[10px] py-[6px]">
        <Button type="button" variant="ghost" size="sm" className="min-w-0 flex-1 justify-start px-0" aria-expanded={open} aria-controls={drawer} onClick={() => setOpen((v) => !v)}>
          <span className="truncate font-mono text-fs-xs">{file.old_path ? `${file.old_path} → ${file.path}` : file.path}</span>
        </Button>
        {mine.length ? <Badge variant="accent">{text(`${mine.length} unsent`, `${mine.length} 条未发送`)}</Badge> : null}
        {kind ? <Badge variant="muted">{kind}</Badge> : null}
        <span className="diff-badge">
          <span className="is-add"><span>+</span>{file.added}</span>
          <span className="is-del"><span>−</span>{file.removed}</span>
        </span>
      </div>
      <MotionDrawer open={open} id={drawer} innerClassName="border-t">
        {file.diff ? (
          <ReviewDiff
            diff={file.diff}
            op={file.op}
            onComment={onLines ? comment : undefined}
            commentPlaceholder={text(`Comment for the ${one}`, `给此${gap}${zh}${gap}的评论`)}
            comments={comments}
            onEditComment={onLines ? (id, body) => onLines((all) => all.map((row) => (row.id === id ? { ...row, body } : row))) : undefined}
            onDeleteComment={onLines ? (id) => onLines((all) => all.filter((row) => row.id !== id)) : undefined}
          />
        ) : (
          <div className="flex flex-wrap items-center gap-[8px] px-[10px] py-[8px] text-text-muted">
            <span className="min-w-0 flex-1">
              {file.op === "rename" && !file.added && !file.removed
                ? text("Only the name changed.", "只改了文件名。")
                : text(`${service} gives no text diff for it: a binary or a very large file.`, `${service} 没有给出它的文本差异：二进制文件或文件过大。`)}
            </span>
            <Button type="button" size="sm" variant="ghost" onClick={() => openInBrowser(changesPage(url))}>{text(`See it on ${service}`, `在 ${service} 上查看`)}</Button>
          </div>
        )}
      </MotionDrawer>
    </div>
  );
}

export function PullRequestFiles({ pull, ask, lines, onLines, onMoved }: {
  pull: PullRequest;
  ask: Ask;
  lines: readonly LineComment[];
  onLines?: ChangeLines;
  /** The files are of a newer commit than the rest of the page. */
  onMoved: () => void;
}) {
  const { text } = useTranslation();
  const [found, setFound] = useState<PullRequestChanges | null>(null);
  const [reading, setReading] = useState(false);
  const turn = useRef(0);

  const read = useCallback((page: number) => {
    const mine = ++turn.current;
    void ask<PullRequestChanges>("git_pull_request_changes", { number: pull.number, page }).then((done) => {
      if (mine !== turn.current) return;
      setReading(false);
      if (!done) return;
      if (page === 1) setFound(done);
      // A page of another commit does not go on with the ones shown: they are read again with it.
      else setFound((shown) => (shown?.head === done.head ? { ...done, files: [...shown.files, ...done.files] } : shown));
      if (done.head !== pull.head) onMoved();
    });
  }, [ask, pull.number, pull.head, onMoved]);
  const readPage = (page: number) => { setReading(true); read(page); };

  // The commit on screen changed: the open files are read again.
  const shownHead = found?.head;
  const [drawnHead, setDrawnHead] = useState(pull.head);
  if (drawnHead !== pull.head) {
    setDrawnHead(pull.head);
    if (shownHead && shownHead !== pull.head) setReading(true);
  }
  useEffect(() => {
    if (shownHead && shownHead !== pull.head) read(1);
    // Only a new commit of the page starts it: the files may be the newer ones.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pull.head]);

  if (!found) {
    return (
      <Button type="button" size="sm" variant="elevated" className="justify-self-start" disabled={reading} onClick={() => readPage(1)}>
        {reading ? text("Loading…", "正在加载…") : text("Show the changes", "显示改动")}
      </Button>
    );
  }
  return (
    <div className="grid gap-[8px]">
      {onLines ? (
        <p className="text-fs-xs text-text-muted">{text("To comment on a line, point at it or tap it, or select it with Tab and press C.", "要评论某一行：指向或点按它，或用 Tab 选中后按 C。")}</p>
      ) : null}
      {found.files.map((file) => (
        <File key={`${found.head}:${file.path}`} file={file} head={found.head} url={pull.url} lines={lines} onLines={onLines} startOpen={found.total <= FEW_FILES} />
      ))}
      {found.next ? (
        <div className="flex items-center justify-center gap-[10px]">
          <span className="text-fs-xs text-text-muted">{`${found.files.length} / ${found.total}`}</span>
          <Button type="button" size="sm" variant="elevated" disabled={reading} onClick={() => readPage(found.next!)}>
            {reading ? text("Loading…", "正在加载…") : text("Show more", "显示更多")}
          </Button>
        </div>
      ) : null}
    </div>
  );
}
