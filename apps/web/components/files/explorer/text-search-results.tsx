"use client";

import { memo, useEffect, useMemo, useRef } from "react";
import { FileTypeIcon } from "@/components/files/file-type-icon";
import { Button } from "@/components/ui/button";
import { searchProblemText } from "@/lib/files/search-problem";
import { useTranslation } from "@/lib/i18n";
import { matchPieces, matchRanges, type TextSearchOptions } from "./text-search-match";
import type { TextSearchAnswer, TextSearchFile } from "./use-text-search";
import styles from "../files-panel.module.css";

/** The line at a position in the whole list, files after one another. */
export function lineAt(files: TextSearchFile[], index: number): { path: string; line: number } | null {
  for (const file of files) {
    if (index < file.lines.length) return { path: file.path, line: file.lines[index].line };
    index -= file.lines.length;
  }
  return null;
}

const FileMatches = memo(function FileMatches({ file, first, current, query, regex, matchCase, onOpen }: {
  file: TextSearchFile;
  /** The position of its first line in the whole list. */
  first: number;
  /** The position of the current line, or -1 when it is in another file. */
  current: number;
  query: string;
  regex: boolean;
  matchCase: boolean;
  onOpen: (path: string, line: number, index: number) => void;
}) {
  const row = useRef<HTMLButtonElement>(null);
  useEffect(() => { if (current >= 0) row.current?.scrollIntoView?.({ block: "nearest" }); }, [current]);
  const cut = file.path.lastIndexOf("/");
  const folder = cut < 0 ? "" : file.path.slice(0, cut);
  return (
    <div role="listitem" className="px-[4px] pt-[2px] pb-[6px]">
      <div className={styles.textMatchFileName} data-tip={file.path}>
        <span className="inline-flex shrink-0"><FileTypeIcon name={file.path} /></span>
        <span className="min-w-0 shrink-0 max-w-[70%] truncate text-text-bright">{file.path.slice(cut + 1)}</span>
        <span className="min-w-0 flex-1 truncate">{folder}</span>
        <span className="shrink-0">{file.lines.length}</span>
      </div>
      {file.lines.map((found, at) => {
        const index = first + at;
        const pieces = matchPieces(found.text, matchRanges(found.text, query, { regex, matchCase }));
        return (
          <button key={`${found.line}:${at}`} ref={index === current ? row : undefined} type="button"
            // A finger needs the height of the other rows of the phone layout.
            className={`${styles.textMatchLine} min-h-(--ui-button-h-xs) pointer-coarse:min-h-[40px] ${index === current ? styles.treeRowSelected : ""}`}
            aria-current={index === current || undefined}
            onClick={() => onOpen(file.path, found.line, index)}>
            <span className={styles.textMatchNumber}>{found.line}</span>
            <span className="min-w-0 truncate">
              {pieces.map((piece, position) => piece.match
                ? <span key={position} className={`${styles.treeNameMatch} ${index === current ? styles.treeNameMatchCurrent : ""}`}>{piece.text}</span>
                : piece.text)}
            </span>
          </button>
        );
      })}
    </div>
  );
});

/** The lines a text search found, under the file each is in. */
export function TextSearchResults({ answer, searching, query, options, index, includeIgnored, onIncludeIgnored, onOpen }: {
  answer: TextSearchAnswer | null;
  searching: boolean;
  query: string;
  options: TextSearchOptions;
  /** The current line, which the arrow keys move and Enter opens. */
  index: number;
  includeIgnored: boolean;
  onIncludeIgnored: () => void;
  onOpen: (path: string, line: number, index: number) => void;
}) {
  const { text } = useTranslation();
  const files = answer?.files ?? NO_FILES;
  const starts = useMemo(() => {
    const positions: number[] = [];
    for (let at = 0; at < files.length; at += 1) positions.push(at ? positions[at - 1] + files[at - 1].lines.length : 0);
    return positions;
  }, [files]);
  if (!answer) return searching ? <div className={styles.treeHint} role="status">{text("Searching…", "搜索中…")}</div> : null;
  const reasons = answer.incomplete.map(code => code === "TIMEOUT"
    ? text("The search stopped after 60 seconds. Search in a folder to cover the rest.", "搜索在 60 秒后停止。可在某个文件夹中搜索以覆盖其余文件。")
    : code === "TOO_LARGE"
      ? text("Files over 2 MB were not searched, because ripgrep does not run here.", "未搜索超过 2 MB 的文件，因为 ripgrep 无法在此运行。")
      : text("Some files could not be read.", "部分文件无法读取。"));
  return (
    <div role="list" aria-label={text("Lines found", "找到的行")} aria-busy={searching} className={searching ? styles.textMatchesStale : undefined}>
      {answer.problem ? <div className={styles.treeHint} role="alert">{searchProblemText(text, answer.problem)}</div>
        : answer.count ? (
          <div className={styles.treeHint} role="status">
            {answer.more
              ? text(`The first ${answer.count} lines. Narrow the search to see the others.`, `仅显示前 ${answer.count} 行。缩小搜索范围可查看其余结果。`)
              : text(`${answer.count} ${answer.count === 1 ? "line" : "lines"} in ${files.length} ${files.length === 1 ? "file" : "files"}`, `${files.length} 个文件中的 ${answer.count} 行`)}
          </div>
        ) : (
          <div className={styles.treeHint} role="status">
            {text("No matches", "无匹配")}
            {includeIgnored ? null : (
              <Button type="button" variant="link" size="sm" onClick={onIncludeIgnored}>
                {text("Search ignored files too", "同时搜索忽略的文件")}
              </Button>
            )}
          </div>
        )}
      {reasons.map(reason => <div key={reason} className={styles.treeHint}>{reason}</div>)}
      {files.map((file, at) => (
        <FileMatches key={file.path} file={file} first={starts[at]} query={query} regex={options.regex} matchCase={options.matchCase} onOpen={onOpen}
          current={index >= starts[at] && index < starts[at] + file.lines.length ? index : -1} />
      ))}
    </div>
  );
}

const NO_FILES: TextSearchFile[] = [];
