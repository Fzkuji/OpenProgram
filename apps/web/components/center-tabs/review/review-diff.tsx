"use client";

/**
 * The Review pane's diff body. Same parse as the chat's inline diff
 * (parseUnifiedDiff), laid out for reading a whole file: the file
 * headers (---/+++/diff/index) are dropped because the pane's file
 * header already names the file, each hunk header becomes "Lines a–b",
 * long lines wrap instead of running off the edge, and an added or
 * deleted file shows only the line-number column it has.
 *
 * A hunk header can revert that hunk in the working file and, in the
 * Unstaged and Staged scopes, stage or unstage it. The line under the
 * pointer offers a comment; a saved comment stays pinned under its line
 * as a card (the line gets a dot at its end) until the pane sends all of
 * them. Findings of Review with agent sit under their lines the same way.
 * The same line opens the whole file at it, here or in the code editor.
 * Line buttons reveal via pure CSS `:hover` / `:focus-within`, so pointer
 * movement across large diffs triggers zero React re-renders. Keys on a
 * focused line: Enter or C comments, F shows the file, E opens the editor.
 */
import { Fragment, useMemo, useState, type ReactNode } from "react";
import { FileText, MessageSquarePlus, Minus, Plus, SquareCode, Undo2 } from "lucide-react";

import { renderDiffCode, useDiffHighlights } from "@/components/chat/messages/turn-files/use-diff-highlight";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import {
  hunkFirstChange,
  hunkRange,
  reviewHunks,
  reviewRows,
  reviewSplitRows,
  rowLine,
  workingLine,
  type DiffLine,
  type ReviewDiffLayout,
  type ReviewHunk,
  type SplitDiffCell,
} from "./review-diff-rows.ts";
import type { ReviewComment, ReviewFinding } from "./review-tab-types";
import styles from "./review-diff.module.css";

const lineKey = (side: "old" | "new", line: number) => `${side}:${line}`;

export function ReviewDiff({
  diff,
  filePath,
  layout = "unified",
  activeHunk = -1,
  continued,
  op,
  onRevertHunk,
  staging,
  onStageHunk,
  onOpenLine,
  openLineLabel,
  onShowLine,
  onComment,
  commentPlaceholder,
  comments = [],
  onEditComment,
  onDeleteComment,
  findings = [],
  onDismissFinding,
  onFixFinding,
}: {
  diff: string;
  /** File path or filename for lazy syntax highlighting by extension. */
  filePath?: string;
  /** Unified single-column or side-by-side split layout. */
  layout?: ReviewDiffLayout;
  /** Keyboard-focused hunk index (`j` / `k`), or -1 when none is active. */
  activeHunk?: number;
  /** The page begins inside a hunk of the page before it. */
  continued?: boolean;
  op?: string;
  /** Resolves once the revert finished, whatever its outcome. */
  onRevertHunk?: (hunk: ReviewHunk) => Promise<void>;
  /** "stage" in the Unstaged scope, "unstage" in the Staged one. */
  staging?: "stage" | "unstage";
  onStageHunk?: (hunk: ReviewHunk) => Promise<void>;
  /** Opens the working file at a line in the code editor `openLineLabel` names. */
  onOpenLine?: (line: number) => void;
  openLineLabel?: string;
  /** Shows the working file, in the pane, at a line. */
  onShowLine?: (line: number) => void;
  onComment?: (row: DiffLine, comment: string) => void;
  /** Who reads the comments, when that is not the agent. */
  commentPlaceholder?: string;
  /** Pending comments on this file in this scope. */
  comments?: readonly ReviewComment[];
  onEditComment?: (id: string, body: string) => void;
  onDeleteComment?: (id: string) => void;
  /** Agent findings on this file in this scope. */
  findings?: readonly ReviewFinding[];
  onDismissFinding?: (id: string) => void;
  onFixFinding?: (finding: ReviewFinding) => void;
}) {
  const { text } = useTranslation();
  const rows = useMemo(() => reviewRows(diff), [diff]);
  const splitRows = useMemo(
    () => (layout === "split" ? reviewSplitRows(rows) : null),
    [layout, rows],
  );
  const hunks = useMemo(() => reviewHunks(diff, op, continued), [diff, op, continued]);
  const hunkIndexByRow = useMemo(() => {
    const map = new Map<number, number>();
    let at = -1;
    for (let i = 0; i < rows.length; i += 1) {
      if (rows[i].kind === "hunk") {
        at += 1;
        map.set(i, at);
      }
    }
    return map;
  }, [rows]);
  const { wordHighlights, syntaxByRow } = useDiffHighlights(rows, filePath, diff);
  const [commenting, setCommenting] = useState(-1);
  const [draft, setDraft] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const [busyHunk, setBusyHunk] = useState(-1);
  const showOld = op !== "add";
  const showNew = op !== "delete";
  const lineActions = Boolean(onComment || onOpenLine || onShowLine);
  const columns = layout === "split" ? styles.split : (showOld && showNew ? "" : styles.oneNumber);

  // Cards by the line they sit under. A finding names a new-file line,
  // or an old one for a removed line; one on no shown line goes on top.
  const placed = useMemo(() => {
    const keys = new Set<string>();
    for (const row of rows) {
      if (row.kind === "add" || row.kind === "del" || row.kind === "ctx") {
        const { side, line } = rowLine(row);
        keys.add(lineKey(side, line));
      }
    }
    const commentsAt = new Map<string, ReviewComment[]>();
    for (const comment of comments) {
      const key = lineKey(comment.side, comment.line);
      commentsAt.set(key, [...(commentsAt.get(key) ?? []), comment]);
    }
    const findingsAt = new Map<string, ReviewFinding[]>();
    const loose: ReviewFinding[] = [];
    for (const finding of findings) {
      const key = [lineKey("new", finding.line), lineKey("old", finding.line)].find((candidate) => keys.has(candidate));
      if (key) findingsAt.set(key, [...(findingsAt.get(key) ?? []), finding]);
      else loose.push(finding);
    }
    return { commentsAt, findingsAt, loose };
  }, [rows, comments, findings]);

  if (rows.length === 0) return null;

  const closeComment = () => {
    setCommenting(-1);
    setDraft("");
  };
  const submitComment = (row: DiffLine) => {
    if (!draft.trim() || !onComment) return;
    onComment(row, draft);
    closeComment();
  };

  const findingCard = (finding: ReviewFinding) => (
    <NoteCard
      key={finding.id}
      agent
      title={`${text("Agent review", "Agent 审阅")} · ${severityLabel(finding.severity, text)}`}
      severity={finding.severity}
      body={finding.body}
      actions={
        <>
          {onDismissFinding ? (
            <Button type="button" variant="ghost" size="xs" onClick={() => onDismissFinding(finding.id)}>
              {text("Dismiss", "忽略")}
            </Button>
          ) : null}
          {onFixFinding ? (
            <Button type="button" variant="elevated" size="xs" onClick={() => onFixFinding(finding)}>
              {text("Fix", "修复")}
            </Button>
          ) : null}
        </>
      }
    />
  );

  const commentCard = (comment: ReviewComment) => editing === comment.id ? (
    <CommentForm
      key={comment.id}
      initial={comment.body}
      placeholder={commentPlaceholder}
      submitLabel={text("Save", "保存")}
      onCancel={() => setEditing(null)}
      onSubmit={(body) => {
        onEditComment?.(comment.id, body);
        setEditing(null);
      }}
    />
  ) : (
    <NoteCard
      key={comment.id}
      title={text("You", "你")}
      body={comment.body}
      actions={
        <>
          {onEditComment ? (
            <Button type="button" variant="ghost" size="xs" onClick={() => setEditing(comment.id)}>
              {text("Edit", "编辑")}
            </Button>
          ) : null}
          {onDeleteComment ? (
            <Button type="button" variant="ghost" size="xs" onClick={() => onDeleteComment(comment.id)}>
              {text("Delete", "删除")}
            </Button>
          ) : null}
        </>
      }
    />
  );

  const renderHunkHeader = (row: DiffLine, key: string | number, at: number) => {
    const hunk = at >= 0 ? hunks[at] : undefined;
    const range = hunkRange(row.text);
    const canStage = staging && onStageHunk && hunk?.stageable;
    const canRevert = onRevertHunk && hunk?.revertible;
    return (
      <div
        key={key}
        className={styles.hunk}
        data-review-hunk={at >= 0 ? at : undefined}
        data-active-hunk={at >= 0 && activeHunk === at ? "true" : undefined}
      >
        {range
          ? text(`Lines ${range.from}–${range.to}`, `第 ${range.from}–${range.to} 行`)
          : row.text}
        {range?.context ? <span className={styles.hunkContext}>{range.context}</span> : null}
        {canStage || canRevert || (onOpenLine && hunk) ? (
          <span className={styles.hunkActions}>
            {onOpenLine && hunk ? (
              <HoverTip label={openLineLabel}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  className={styles.hunkAction}
                  aria-label={openLineLabel}
                  onClick={() => onOpenLine(hunkFirstChange(hunk))}
                >
                  <SquareCode aria-hidden="true" />
                </Button>
              </HoverTip>
            ) : null}
            {canRevert ? (
              <HoverTip label={text("Put these lines back as they were", "把这些行恢复成改动前的样子")}>
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  className={styles.hunkAction}
                  disabled={busyHunk !== -1}
                  onClick={() => {
                    setBusyHunk(at);
                    void onRevertHunk(hunk).finally(() => setBusyHunk(-1));
                  }}
                >
                  <Undo2 aria-hidden="true" />
                  {text("Revert", "撤销")}
                </Button>
              </HoverTip>
            ) : null}
            {canStage ? (
              <HoverTip
                label={staging === "stage"
                  ? text("Add these lines to the next commit", "把这些行加入下一次提交")
                  : text("Take these lines out of the next commit", "把这些行移出下一次提交")}
              >
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  className={styles.hunkAction}
                  disabled={busyHunk !== -1}
                  onClick={() => {
                    setBusyHunk(at);
                    void onStageHunk(hunk).finally(() => setBusyHunk(-1));
                  }}
                >
                  {staging === "stage" ? <Plus aria-hidden="true" /> : <Minus aria-hidden="true" />}
                  {staging === "stage" ? text("Stage", "暂存") : text("Unstage", "取消暂存")}
                </Button>
              </HoverTip>
            ) : null}
          </span>
        ) : null}
      </div>
    );
  };

  const renderLineActionButtons = (index: number) => (
    lineActions && commenting !== index ? (
      // Revealed via pure CSS :hover / :focus-within; a tap focuses the row too.
      <span className={`${styles.lineActions} flex gap-[2px] [@media(hover:none)]:gap-[10px]`}>
        {onShowLine ? (
          <LineButton label={text("Show this line in the file", "在文件中显示这一行")} onClick={() => onShowLine(workingLine(rows, index))}>
            <FileText aria-hidden="true" />
          </LineButton>
        ) : null}
        {onOpenLine && openLineLabel ? (
          <LineButton label={openLineLabel} onClick={() => onOpenLine(workingLine(rows, index))}>
            <SquareCode aria-hidden="true" />
          </LineButton>
        ) : null}
        {onComment ? (
          <LineButton label={text("Comment on this line", "评论这一行")} onClick={() => { setCommenting(index); setDraft(""); }}>
            <MessageSquarePlus aria-hidden="true" />
          </LineButton>
        ) : null}
      </span>
    ) : null
  );

  const lineClickHandler = lineActions ? (event: React.MouseEvent<HTMLDivElement>) => {
    if ((event.target as Element).closest("button")) return;
    if (window.getSelection?.()?.toString()) return;
    if (document.activeElement !== event.currentTarget) {
      event.currentTarget.focus({ preventScroll: true });
    }
  } : undefined;

  const lineKeyHandler = (index: number) => (lineActions ? (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.target !== event.currentTarget || event.metaKey || event.ctrlKey || event.altKey) return;
    const pressed = event.key.toLowerCase();
    if (onComment && (pressed === "enter" || pressed === "c") && commenting !== index) {
      event.preventDefault();
      setCommenting(index);
      setDraft("");
    } else if (onShowLine && pressed === "f") {
      event.preventDefault();
      onShowLine(workingLine(rows, index));
    } else if (onOpenLine && pressed === "e") {
      event.preventDefault();
      onOpenLine(workingLine(rows, index));
    }
  } : undefined);

  const renderSplitCell = (cell: SplitDiffCell | null, column: "old" | "new") => {
    if (!cell) {
      return <div className={styles.splitEmpty} data-split-side={column} data-split-empty="" aria-hidden="true" />;
    }
    const { row, index } = cell;
    const sign = row.kind === "add" ? "+" : row.kind === "del" ? "−" : "";
    const code = row.text.slice(1);
    const markClass = row.kind === "add" ? styles.wordAdd : row.kind === "del" ? styles.wordDel : "";
    const lineNo = column === "old" ? row.oldNo : row.newNo;
    const { side, line } = rowLine(row);
    const hasComments = (column === "old" ? side === "old" : side === "new")
      && (placed.commentsAt.get(lineKey(side, line))?.length ?? 0) > 0;
    return (
      <div
        className={`${styles.splitCell} ${styles[row.kind] ?? ""}`}
        data-split-side={column}
        tabIndex={lineActions ? 0 : undefined}
        onClick={lineClickHandler}
        onKeyDown={lineKeyHandler(index)}
      >
        <span className={styles.number}>{lineNo}</span>
        <span className={styles.sign} aria-hidden="true">{sign}</span>
        <span className={styles.text}>
          {code ? renderDiffCode(code, syntaxByRow?.get(index), wordHighlights.get(index), markClass) : " "}
        </span>
        {hasComments ? <span className={styles.dot} aria-hidden="true" /> : null}
        {renderLineActionButtons(index)}
      </div>
    );
  };

  if (layout === "split" && splitRows) {
    return (
      <div className={`${styles.diff} ${columns}`} data-diff-layout="split">
        {placed.loose.map(findingCard)}
        {splitRows.map((entry, entryIndex) => {
          if (entry.kind === "hunk") {
            return renderHunkHeader(entry.row, `h-${entry.index}`, entry.hunkIndex);
          }
          if (entry.kind === "meta") {
            return <div key={`m-${entry.index}`} className={styles.note}>{entry.row.text.replace(/^\\\s*/, "")}</div>;
          }
          const cells = entry.left && entry.right && entry.left.index === entry.right.index
            ? [entry.left]
            : [entry.left, entry.right].filter((c): c is SplitDiffCell => c !== null);
          const pairFindings: ReviewFinding[] = [];
          const pairComments: ReviewComment[] = [];
          const seenFindingIds = new Set<string>();
          const seenCommentIds = new Set<string>();
          for (const cell of cells) {
            const { side, line } = rowLine(cell.row);
            const key = lineKey(side, line);
            for (const f of placed.findingsAt.get(key) ?? []) {
              if (!seenFindingIds.has(f.id)) {
                seenFindingIds.add(f.id);
                pairFindings.push(f);
              }
            }
            for (const c of placed.commentsAt.get(key) ?? []) {
              if (!seenCommentIds.has(c.id)) {
                seenCommentIds.add(c.id);
                pairComments.push(c);
              }
            }
          }
          const commentingCell = cells.find((c) => c.index === commenting);
          return (
            <Fragment key={`p-${entryIndex}`}>
              <div className="grid grid-cols-2" data-split-row="">
                {renderSplitCell(entry.left, "old")}
                {renderSplitCell(entry.right, "new")}
              </div>
              {pairFindings.map(findingCard)}
              {pairComments.map(commentCard)}
              {commentingCell ? (
                <CommentForm
                  value={draft}
                  onChange={setDraft}
                  placeholder={commentPlaceholder}
                  submitLabel={text("Comment", "评论")}
                  onCancel={closeComment}
                  onSubmit={() => submitComment(commentingCell.row)}
                />
              ) : null}
            </Fragment>
          );
        })}
      </div>
    );
  }

  return (
    <div className={`${styles.diff} ${columns}`} data-diff-layout="unified">
      {placed.loose.map(findingCard)}
      {rows.map((row, index) => {
        if (row.kind === "hunk") {
          const at = hunkIndexByRow.get(index) ?? -1;
          return renderHunkHeader(row, index, at);
        }
        if (row.kind === "meta") {
          return <div key={index} className={styles.note}>{row.text.replace(/^\\\s*/, "")}</div>;
        }
        const sign = row.kind === "add" ? "+" : row.kind === "del" ? "−" : "";
        const code = row.text.slice(1);
        const markClass = row.kind === "add" ? styles.wordAdd : row.kind === "del" ? styles.wordDel : "";
        const { side, line } = rowLine(row);
        const key = lineKey(side, line);
        const lineComments = placed.commentsAt.get(key) ?? [];
        const lineFindings = placed.findingsAt.get(key) ?? [];
        return (
          <Fragment key={index}>
            <div
              className={`${styles.line} ${styles[row.kind] ?? ""}`}
              tabIndex={lineActions ? 0 : undefined}
              onClick={lineClickHandler}
              onKeyDown={lineKeyHandler(index)}
            >
              {showOld ? <span className={styles.number}>{row.oldNo}</span> : null}
              {showNew ? <span className={styles.number}>{row.newNo}</span> : null}
              <span className={styles.sign} aria-hidden="true">{sign}</span>
              <span className={styles.text}>
                {code ? renderDiffCode(code, syntaxByRow?.get(index), wordHighlights.get(index), markClass) : " "}
              </span>
              {lineComments.length ? <span className={styles.dot} aria-hidden="true" /> : null}
              {renderLineActionButtons(index)}
            </div>
            {lineFindings.map(findingCard)}
            {lineComments.map(commentCard)}
            {commenting === index ? (
              <CommentForm
                value={draft}
                onChange={setDraft}
                placeholder={commentPlaceholder}
                submitLabel={text("Comment", "评论")}
                onCancel={closeComment}
                onSubmit={() => submitComment(row)}
              />
            ) : null}
          </Fragment>
        );
      })}
    </div>
  );
}

function LineButton({ label, onClick, children }: { label: string; onClick: () => void; children: ReactNode }) {
  return (
    <HoverTip label={label}>
      <Button type="button" variant="ghost" size="icon-xs" className={styles.lineAction} aria-label={label} onClick={onClick}>
        {children}
      </Button>
    </HoverTip>
  );
}

function severityLabel(severity: ReviewFinding["severity"], text: (en: string, zh: string) => string): string {
  return severity === "high" ? text("high", "高") : severity === "medium" ? text("medium", "中") : text("low", "低");
}

/** A note pinned under a line: your comment, or a finding of the agent. */
function NoteCard({ agent = false, title, severity, body, actions }: {
  agent?: boolean;
  title: string;
  severity?: ReviewFinding["severity"];
  body: string;
  actions: ReactNode;
}) {
  return (
    <div className={styles.card} data-note={agent ? "finding" : "comment"} data-severity={severity}>
      <span className={agent ? styles.avatarAgent : styles.avatar} aria-hidden="true">{agent ? "✦" : title.slice(0, 1)}</span>
      <div className="min-w-0 flex-1">
        <div className={styles.cardTitle}>{title}</div>
        <div className={styles.cardBody}>{body}</div>
        <div className="mt-1.5 flex justify-end gap-1">{actions}</div>
      </div>
    </div>
  );
}

/** Writing or editing a line comment. ⌘Enter saves, Escape cancels. */
function CommentForm({ initial, value, onChange, placeholder, submitLabel, onCancel, onSubmit }: {
  initial?: string;
  value?: string;
  onChange?: (value: string) => void;
  placeholder?: string;
  submitLabel: string;
  onCancel: () => void;
  onSubmit: (body: string) => void;
}) {
  const { text } = useTranslation();
  const [own, setOwn] = useState(initial ?? "");
  const current = value ?? own;
  const change = onChange ?? setOwn;
  const submit = () => {
    if (current.trim()) onSubmit(current.trim());
  };
  return (
    <form
      className={styles.comment}
      data-line-comment=""
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <Textarea
        autoFocus
        value={current}
        onChange={(event) => change(event.target.value)}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) return;
          if (event.key === "Escape") {
            event.preventDefault();
            onCancel();
          } else if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
            event.preventDefault();
            submit();
          }
        }}
        placeholder={placeholder ?? text("Comment for the agent", "给 Agent 的评论")}
        aria-label={text("Comment on this line", "评论这一行")}
      />
      <div className="flex justify-end gap-1.5">
        <Button type="button" variant="ghost" size="sm" onClick={onCancel}>
          {text("Cancel", "取消")}
        </Button>
        <Button type="submit" size="sm" disabled={!current.trim()}>
          {submitLabel}
        </Button>
      </div>
    </form>
  );
}
