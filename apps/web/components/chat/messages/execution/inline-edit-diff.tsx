"use client";

/**
 * Expandable inline diff body for `edit`, `write`, and `apply_patch` tool rows.
 *
 * Loaded lazily from `execution-strip.tsx` so the diff builder and shared
 * `UnifiedDiff` renderer stay strictly in `page_code_on_demand` (0 B added to
 * root/shell). Reuses OpenProgram's `UnifiedDiff`, `MotionDrawer`, `MorphLabel`,
 * `.op-disclosure-chev`, `Button`, and `.turn-files-diff` tokens across all themes.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUpRight,
  Check,
  ChevronRight,
  Copy,
  FileCode2,
  FileDiff,
  FileMinus2,
  FilePlus2,
  Undo2,
} from "lucide-react";

import { UnifiedDiff } from "@/components/chat/messages/turn-files/unified-diff";
import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { copyText } from "@/lib/clipboard";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import type { AssistantBlock } from "@/lib/session-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { cn } from "@/lib/utils";

import {
  buildInlineEditDiff,
  formatInlineDiffCopyText,
  INLINE_DIFF_PREVIEW_LINES,
  type InlineDiffOp,
  type InlineDiffSection,
} from "./inline-edit-diff-model";
import {
  revertInlineDiffFile,
  setInlineFileDecision,
  undoInlineRevert,
  useInlineFileDecision,
} from "./inline-edit-revert";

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
  assistantMsgId,
  onOpenReview,
}: {
  section: InlineDiffSection;
  collapsible: boolean;
  defaultOpen: boolean;
  statusNote?: "not_applied" | "pending";
  canReview: boolean;
  sessionId?: string;
  assistantMsgId?: string;
  onOpenReview: (path?: string) => void;
}) {
  const { text } = useTranslation();
  const targetPath = section.moveTo || section.path || "";
  const [sectionOpen, setSectionOpen] = useState(defaultOpen);
  const [expandedAll, setExpandedAll] = useState(false);
  const [copied, setCopied] = useState(false);
  const decision = useInlineFileDecision(sessionId, assistantMsgId, targetPath);
  const [reverting, setReverting] = useState(false);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const revertControllerRef = useRef<AbortController | null>(null);

  useEffect(() => () => {
    if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
    revertControllerRef.current?.abort();
  }, []);

  const [dir, base] = splitPath(section.path);
  const [, moveBase] = splitPath(section.moveTo ?? "");
  const hasCode = section.diff.length > 0;
  const canDecide = Boolean(
    sessionId && assistantMsgId && !statusNote && targetPath && !targetPath.startsWith("mesh://"),
  );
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

  function handleKeep(e: React.MouseEvent) {
    e.stopPropagation();
    if (!sessionId || !assistantMsgId || !targetPath || reverting) return;
    setInlineFileDecision(sessionId, assistantMsgId, targetPath, "kept");
    if (collapsible) setSectionOpen(false);
  }

  function handleRevert(e: React.MouseEvent) {
    e.stopPropagation();
    if (!sessionId || !assistantMsgId || !targetPath || reverting) return;
    revertControllerRef.current?.abort();
    const controller = new AbortController();
    revertControllerRef.current = controller;
    setReverting(true);
    const displayName = moveBase || base || targetPath;
    void revertInlineDiffFile({
      sessionId,
      assistantMsgId,
      filePath: targetPath,
      signal: controller.signal,
    }).then((result) => {
      if (controller.signal.aborted) return;
      if (result.status === "reverted") {
        setInlineFileDecision(sessionId, assistantMsgId, targetPath, "reverted");
        const undos = result.undos;
        showToast(
          text(`Reverted ${displayName}`, `已撤销 ${displayName} 的改动`),
          undos?.length
            ? {
                duration: 8000,
                action: {
                  label: text("Undo", "恢复"),
                  run: () => {
                    void undoInlineRevert(undos).then((undone) => {
                      if (undone?.status === "ready") {
                        setInlineFileDecision(sessionId, assistantMsgId, targetPath, null);
                        showToast(text(`Restored changes to ${displayName}`, `已恢复 ${displayName} 的改动`));
                      } else if (undone?.status === "blocked") {
                        showToast(text("Wait for the current turn to finish, then undo", "请等当前这一轮结束后再恢复"));
                      } else {
                        showToast(
                          undone?.status === "conflict"
                            ? text(`${displayName} changed since, so the revert stays`, `${displayName} 之后又有改动，撤销保持不变`)
                            : text(`Could not undo: ${undone?.error ?? "no response"}`, `无法恢复：${undone?.error ?? "没有响应"}`),
                        );
                      }
                    });
                  },
                },
              }
            : {},
        );
      } else if (result.status === "blocked") {
        showToast(text("Wait for the current turn to finish, then revert", "请等当前这一轮结束后再撤销"));
      } else if (result.status === "conflict") {
        showToast(text("This change is no longer in the file; open Review to inspect", "文件里已没有这处改动，请在审阅中查看"));
      } else if (result.status === "multi_file_whole_op") {
        showToast(text("Use Undo on the turn card or Review to revert created/deleted files", "新建或删除的文件请在本轮文件卡片或审阅中撤回"));
      } else if (result.status === "in_progress") {
        showToast(text("A revert for this turn is already in progress", "这一轮的撤回正在进行中"));
      } else {
        showToast(
          text(`Could not revert: ${result.error ?? "no response"}`, `无法撤销：${result.error ?? "没有响应"}`),
          { tone: "error" },
        );
      }
    }).finally(() => {
      if (revertControllerRef.current === controller) {
        revertControllerRef.current = null;
      }
      setReverting(false);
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
      {decision === "kept" ? (
        <span className="tl-inline-diff-tag is-kept" data-inline-decision="kept">
          {text("Kept", "已保留")}
        </span>
      ) : decision === "reverted" ? (
        <span className="tl-inline-diff-tag is-reverted" data-inline-decision="reverted">
          {text("Reverted", "已撤销")}
        </span>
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
      data-decision={decision ?? undefined}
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
          {canDecide && !decision ? (
            <>
              <Button
                type="button"
                variant="ghost"
                size="xs"
                className="tl-inline-diff-btn"
                disabled={reverting}
                onClick={handleKeep}
                aria-label={text("Keep changes", "保留修改")}
              >
                <Check size={12} aria-hidden="true" />
                <span className="tl-inline-diff-btn-label">{text("Keep", "保留")}</span>
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="xs"
                className="tl-inline-diff-btn"
                disabled={reverting}
                aria-busy={reverting || undefined}
                onClick={handleRevert}
                aria-label={reverting ? text("Reverting…", "正在撤销…") : text("Revert file", "撤销文件")}
              >
                <Undo2 size={12} aria-hidden="true" />
                <span className="tl-inline-diff-btn-label">
                  {reverting ? text("Reverting…", "撤销中…") : text("Revert", "撤销")}
                </span>
              </Button>
            </>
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
          assistantMsgId={assistantMsgId}
          onOpenReview={openReview}
        />
      ))}
    </div>
  );
}
