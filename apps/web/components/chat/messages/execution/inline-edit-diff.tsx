"use client";

/**
 * Expandable inline diff body for `edit`, `write`, and `apply_patch` tool rows.
 *
 * Loaded lazily from `execution-strip.tsx` so the diff builder and shared
 * `UnifiedDiff` renderer stay strictly in `page_code_on_demand` (0 B added to
 * root/shell). Reuses OpenProgram's `UnifiedDiff`, `MotionDrawer`, `MorphLabel`,
 * `.op-disclosure-chev`, `Button`, and `.turn-files-diff` tokens across all themes.
 */
import { useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUpRight,
  Check,
  ChevronRight,
  Copy,
  FileCode2,
  FileDiff,
  FileMinus2,
  FilePlus2,
  Redo2,
  Undo2,
} from "lucide-react";

import { UnifiedDiff } from "@/components/chat/messages/turn-files/unified-diff";
import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { copyText } from "@/lib/clipboard";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { isOpen } from "@/lib/chat/transcript/model/row-status";
import { selectRow, useSessionStore, type AssistantBlock } from "@/lib/session-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { cn } from "@/lib/utils";

import { TranscriptScopeContext } from "../list/transcript-view-scope";
import {
  buildInlineEditDiff,
  formatInlineDiffCopyText,
  INLINE_DIFF_PREVIEW_LINES,
  type InlineDiffOp,
  type InlineDiffSection,
} from "./inline-edit-diff-model";
import { canUndoFile, isFileUndone, isLastEditOf, undoTurnFile } from "./inline-edit-undo";

const MULTI_FILE_AUTO_OPEN_LIMIT = 3;

function splitPath(path: string): [string, string] {
  if (!path) return ["", ""];
  const pos = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return pos >= 0 ? [path.slice(0, pos + 1), path.slice(pos + 1)] : ["", path];
}

function SectionIcon({ op }: { op: InlineDiffOp }) {
  if (op === "create" || op === "write") return <FilePlus2 size={14} aria-hidden="true" />;
  if (op === "delete") return <FileMinus2 size={14} aria-hidden="true" />;
  if (op === "rename") return <FileDiff size={14} aria-hidden="true" />;
  return <FileCode2 size={14} aria-hidden="true" />;
}

function SectionStats({ added, removed }: { added: number | null; removed: number | null }) {
  if (added === null && removed === null) return null;
  return (
    <span className="turn-files-diff is-plain tl-inline-diff-stats" data-technical="">
      {added !== null ? <span className="turn-files-stat is-add"><span>+</span>{added}</span> : null}
      {removed !== null ? <span className="turn-files-stat is-del"><span>−</span>{removed}</span> : null}
    </span>
  );
}

function DiffSectionView({
  section,
  collapsible,
  defaultOpen,
  statusNote,
  canReview,
  sessionId,
  viewKey,
  assistantMsgId,
  undoable,
  isUndone,
  onOpenReview,
}: {
  section: InlineDiffSection;
  collapsible: boolean;
  defaultOpen: boolean;
  statusNote?: "not_applied" | "pending";
  canReview: boolean;
  sessionId?: string;
  /** The row list the reply is in. */
  viewKey?: string;
  assistantMsgId?: string;
  /** This is the reply's last edit of the file, the turn is over, and its history has the file. */
  undoable: boolean;
  isUndone: (path: string) => boolean | undefined;
  onOpenReview: (path?: string) => void;
}) {
  const { text } = useTranslation();
  const targetPath = section.moveTo || section.path || "";
  const [sectionOpen, setSectionOpen] = useState(defaultOpen);
  const [expandedAll, setExpandedAll] = useState(false);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);
  // For a file the reply's list has no room for.
  const [done, setDone] = useState(false);
  const undone = isUndone(targetPath) ?? done;
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
  }, []);

  const [dir, base] = splitPath(section.path);
  const [, moveBase] = splitPath(section.moveTo ?? "");
  const hasCode = section.diff.length > 0;
  // A renamed file is two of them, which the turn's list of files undoes together.
  const canUndo = Boolean(undoable && sessionId && assistantMsgId && !statusNote && targetPath
    && !section.moveTo && !targetPath.startsWith("mesh://"));
  const undoLabel = undone
    ? text("Restore this turn's changes to this file", "恢复本轮对此文件的修改")
    : text("Undo this turn's changes to this file", "撤销本轮对此文件的修改");
  const canExpandPreview = hasCode && section.renderedLines > INLINE_DIFF_PREVIEW_LINES;
  const visibleLimit = canExpandPreview && !expandedAll ? INLINE_DIFF_PREVIEW_LINES : undefined;
  const shownRows = visibleLimit ?? section.renderedLines;
  const showFooter = hasCode && (canExpandPreview || section.capped);

  const opLabel = section.op === "delete"
    ? text("deleted", "已删除")
    : section.op === "create"
      ? text("created", "新建")
      : section.op === "rename"
        ? text("renamed", "重命名")
        : "";
  const statusText = statusNote === "not_applied"
    ? text("Not applied", "未应用")
    : statusNote === "pending"
      ? text("Pending", "待应用")
      : "";

  function toggleUndo(e: React.MouseEvent) {
    e.stopPropagation();
    if (!sessionId || !assistantMsgId || busy) return;
    const name = moveBase || base || targetPath;
    const undo = !undone;
    setBusy(true);
    void undoTurnFile({ sessionId, viewKey: viewKey ?? sessionId, assistantMsgId, path: targetPath, undo, text }).then((problem) => {
      setBusy(false);
      if (!problem) setDone(undo);
      showToast(problem ?? (undo
        ? text(`${name} is as it was before this turn`, `${name} 已回到本轮之前的内容`)
        : text(`This turn's changes to ${name} are back`, `本轮对 ${name} 的修改已恢复`)), problem ? { tone: "warn" } : {});
    });
  }

  function handleCopy(e: React.MouseEvent) {
    e.stopPropagation();
    const payload = section.diff || section.path;
    void copyText(payload).then((ok) => {
      if (!ok) {
        showToast(text("Could not copy", "未能复制"), { tone: "error" });
        return;
      }
      setCopied(true);
      if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => {
        copyTimerRef.current = null;
        setCopied(false);
      }, 1200);
    });
  }

  function handleReview(e: React.MouseEvent) {
    e.stopPropagation();
    onOpenReview(section.moveTo || section.path || undefined);
  }

  const labelContent = (
    <>
      {collapsible && hasCode ? (
        <ChevronRight
          size={14}
          className={cn("op-disclosure-chev tl-inline-diff-chev", sectionOpen && "rotate-90")}
          aria-hidden="true"
        />
      ) : null}
      <span className="tl-inline-diff-ico"><SectionIcon op={section.op} /></span>
      <span className="tl-inline-diff-path">
        {section.path ? (
          <>
            {dir ? <span className="tl-inline-diff-dir">{dir}</span> : null}
            <span className="tl-inline-diff-base">{base}</span>
            {section.moveTo ? (
              <span className="tl-inline-diff-move"> → {moveBase || section.moveTo}</span>
            ) : null}
          </>
        ) : (
          <span className="tl-inline-diff-base">{text("Diff", "差异")}</span>
        )}
      </span>
      {section.symbol ? <code className="tl-inline-diff-tag">{section.symbol}</code> : null}
      {section.replacements && section.replacements > 1 ? (
        <span className="tl-inline-diff-tag">
          {text(`×${section.replacements}`, `×${section.replacements}`)}
        </span>
      ) : null}
      {opLabel ? <span className="tl-inline-diff-tag">{opLabel}</span> : null}
      {statusText ? <span className="tl-inline-diff-tag is-muted">{statusText}</span> : null}
      {undone ? (
        <span className="tl-inline-diff-tag is-reverted" data-inline-undone="">{text("Undone", "已撤销")}</span>
      ) : null}
    </>
  );

  const codeBody = hasCode ? (
    <>
      <div className="tl-inline-diff-scroll">
        <UnifiedDiff
          diff={section.diff}
          filePath={section.moveTo || section.path || undefined}
          showLineNumbers={section.numbered}
          hideFileHeaders
          maxRows={visibleLimit}
          className="is-flush"
        />
      </div>
      {showFooter ? (
        <div className="tl-inline-diff-foot">
          <span className="tl-inline-diff-meta">
            {section.capped
              ? text(
                `Showing ${shownRows} of ${section.totalLines} lines`,
                `已显示 ${shownRows} / 共 ${section.totalLines} 行`,
              )
              : expandedAll
                ? text(
                  `${section.renderedLines} lines`,
                  `共 ${section.renderedLines} 行`,
                )
                : text(
                  `Showing ${shownRows} of ${section.renderedLines} lines`,
                  `已显示 ${shownRows} / ${section.renderedLines} 行`,
                )}
          </span>
          <span className="tl-inline-diff-foot-actions">
            {canExpandPreview ? (
              <Button
                type="button"
                variant="ghost"
                size="xs"
                className="tl-inline-diff-btn"
                aria-expanded={expandedAll}
                onClick={() => setExpandedAll((prev) => !prev)}
              >
                <MorphLabel
                  text={expandedAll
                    ? text("Show fewer", "收起")
                    : text(`Show ${section.renderedLines} lines`, `展开 ${section.renderedLines} 行`)}
                />
              </Button>
            ) : null}
            {canReview ? (
              <Button
                type="button"
                variant="ghost"
                size="xs"
                className="tl-inline-diff-btn"
                onClick={handleReview}
              >
                <span>{text("Open in Review", "在审阅中打开")}</span>
                <ArrowUpRight size={12} aria-hidden="true" />
              </Button>
            ) : null}
          </span>
        </div>
      ) : null}
    </>
  ) : null;

  return (
    <div
      className="tl-inline-diff-section"
      data-op={section.op}
      data-undone={undone || undefined}
    >
      <div className="tl-inline-diff-head">
        {collapsible && hasCode ? (
          <button
            type="button"
            className="tl-inline-diff-toggle"
            aria-expanded={sectionOpen}
            onClick={() => setSectionOpen((prev) => !prev)}
          >
            {labelContent}
          </button>
        ) : (
          <div className="tl-inline-diff-title">{labelContent}</div>
        )}
        <span className="tl-inline-diff-head-right">
          <SectionStats added={section.added} removed={section.removed} />
          {canUndo ? (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="tl-inline-diff-btn"
              disabled={busy}
              aria-busy={busy || undefined}
              onClick={toggleUndo}
              aria-label={undoLabel}
            >
              {undone ? <Redo2 size={12} aria-hidden="true" /> : <Undo2 size={12} aria-hidden="true" />}
              <span className="tl-inline-diff-btn-label"><MorphLabel text={undoLabel} /></span>
            </Button>
          ) : null}
          {hasCode ? (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="tl-inline-diff-btn"
              onClick={handleCopy}
              aria-label={copied ? text("Copied diff", "已复制差异") : text("Copy diff", "复制差异")}
            >
              {copied ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
              <span className="tl-inline-diff-btn-label">
                {copied ? text("Copied", "已复制") : text("Copy", "复制")}
              </span>
            </Button>
          ) : null}
          {canReview ? (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="tl-inline-diff-btn"
              onClick={handleReview}
              aria-label={text("Review", "审阅")}
            >
              <span className="tl-inline-diff-btn-label">{text("Review", "审阅")}</span>
              <ArrowUpRight size={12} aria-hidden="true" />
            </Button>
          ) : null}
        </span>
      </div>
      {hasCode ? (
        collapsible ? (
          <MotionDrawer open={sectionOpen} slidePx={4} scaleFrom={0.995}>
            {codeBody}
          </MotionDrawer>
        ) : codeBody
      ) : null}
    </div>
  );
}

export function InlineEditDiff({
  block,
  sessionId,
  assistantMsgId,
}: {
  block: AssistantBlock;
  sessionId?: string;
  assistantMsgId?: string;
}) {
  const { text } = useTranslation();
  const [copiedAll, setCopiedAll] = useState(false);
  const copyAllTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const diff = useMemo(() => buildInlineEditDiff(block), [block]);
  const viewKey = useContext(TranscriptScopeContext)?.viewKey ?? sessionId;
  const row = useSessionStore(useMemo(() => selectRow(viewKey, assistantMsgId), [viewKey, assistantMsgId]));
  const blocks = row?.blocks;
  const turnFiles = row?.turnFiles;
  // Undoing the whole turn, or a turn that still runs, is not this button's.
  const closed = Boolean(row && !row.reverted && !isOpen(row.status));
  const undoable = useMemo(() => (diff?.sections ?? []).map((section, index, all) => closed
    && !all.slice(index + 1).some((later) => (later.moveTo || later.path) === (section.moveTo || section.path))
    && canUndoFile(turnFiles, section.moveTo || section.path || "")
    && isLastEditOf(section.moveTo || section.path || "", block, blocks ?? [])), [diff, closed, turnFiles, block, blocks]);

  useEffect(() => () => {
    if (copyAllTimerRef.current !== null) clearTimeout(copyAllTimerRef.current);
  }, []);

  const canReview = Boolean(sessionId && assistantMsgId && !diff?.statusNote);
  function openReview(filePath?: string) {
    if (!sessionId || !assistantMsgId) return;
    useCenterTabs.getState().openReviewTab(sessionId, assistantMsgId, "turn", filePath);
  }

  if (!diff) {
    return (
      <div className="tl-inline-diff tl-inline-diff-empty">
        <span className="tl-inline-diff-meta">
          {text("No inline diff available.", "暂无可展示的内联差异。")}
        </span>
        {sessionId && assistantMsgId ? (
          <Button
            type="button"
            variant="ghost"
            size="xs"
            className="tl-inline-diff-btn"
            onClick={() => openReview()}
          >
            <span>{text("Open in Review", "在审阅中打开")}</span>
            <ArrowUpRight size={12} aria-hidden="true" />
          </Button>
        ) : null}
      </div>
    );
  }

  const multi = diff.sections.length > 1;
  function handleCopyAll() {
    void copyText(formatInlineDiffCopyText(diff!)).then((ok) => {
      if (!ok) {
        showToast(text("Could not copy", "未能复制"), { tone: "error" });
        return;
      }
      setCopiedAll(true);
      if (copyAllTimerRef.current !== null) clearTimeout(copyAllTimerRef.current);
      copyAllTimerRef.current = setTimeout(() => {
        copyAllTimerRef.current = null;
        setCopiedAll(false);
      }, 1200);
    });
  }

  return (
    <div className="tl-inline-diff" data-tool={diff.tool} data-sections={diff.sections.length}>
      {multi ? (
        <div className="tl-inline-diff-summary">
          <span className="tl-inline-diff-meta">
            {text(`${diff.sections.length} files`, `${diff.sections.length} 个文件`)}
          </span>
          <span className="tl-inline-diff-head-right">
            <SectionStats added={diff.added} removed={diff.removed} />
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="tl-inline-diff-btn"
              onClick={handleCopyAll}
              aria-label={copiedAll ? text("Copied diff", "已复制差异") : text("Copy all diffs", "复制全部差异")}
            >
              {copiedAll ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
              <span className="tl-inline-diff-btn-label">
                {copiedAll ? text("Copied", "已复制") : text("Copy all", "复制全部")}
              </span>
            </Button>
            {canReview ? (
              <Button
                type="button"
                variant="ghost"
                size="xs"
                className="tl-inline-diff-btn"
                onClick={() => openReview()}
              >
                <span className="tl-inline-diff-btn-label">{text("Review", "审阅")}</span>
                <ArrowUpRight size={12} aria-hidden="true" />
              </Button>
            ) : null}
          </span>
        </div>
      ) : null}
      {diff.sections.map((section, index) => (
        <DiffSectionView
          key={`${section.path || "section"}:${index}`}
          section={section}
          collapsible={multi}
          defaultOpen={!multi || diff.sections.length <= MULTI_FILE_AUTO_OPEN_LIMIT || index === 0}
          statusNote={diff.statusNote}
          canReview={canReview}
          sessionId={sessionId}
          viewKey={viewKey}
          assistantMsgId={assistantMsgId}
          undoable={undoable[index] ?? false}
          isUndone={(path) => row?.reverted || isFileUndone(row?.turnFiles, path)}
          onOpenReview={openReview}
        />
      ))}
    </div>
  );
}
