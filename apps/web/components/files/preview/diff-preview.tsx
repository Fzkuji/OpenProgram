"use client";

import { ChevronRight, FileDiff, FileText } from "lucide-react";
import { PreviewToolbar, ToolbarChoice, ToolbarSeparator } from "./toolbar/preview-toolbar";
import { useMemo, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { parseUnifiedDiff, type DiffLine } from "@/lib/documents/diff-parser";
import { cn } from "@/lib/utils";
import previewStyles from "./preview.module.css";

const DIFF_CHUNK_LINES = 60;
const DIFF_ROW_ESTIMATE_PX = 20;

function chunkLines(lines: DiffLine[]): DiffLine[][] {
  if (lines.length <= DIFF_CHUNK_LINES) return [lines];
  const chunks: DiffLine[][] = [];
  for (let i = 0; i < lines.length; i += DIFF_CHUNK_LINES) {
    chunks.push(lines.slice(i, i + DIFF_CHUNK_LINES));
  }
  return chunks;
}

/** Syntax-colored unified diff / git patch preview for `.diff` and `.patch`
 *  files, chunked with `content-visibility: auto` so multi-thousand-line
 *  patches stay smooth at 120Hz. */
export function DiffPreview({
  source,
  fallback,
  inDocumentWindow = false,
  readOnly = false,
}: {
  source: string;
  fallback: React.ReactNode;
  inDocumentWindow?: boolean;
  readOnly?: boolean;
}) {
  const { text } = useTranslation();
  const [showRaw, setShowRaw] = useState(false);
  const [collapsed, setCollapsed] = useState<Record<number, boolean>>({});
  const parsed = useMemo(() => parseUnifiedDiff(source), [source]);
  const showModeToggle = !(inDocumentWindow && !readOnly);
  const manyFiles = parsed.files.length > 8;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("Diff controls", "差异控制")}>
        {showModeToggle ? (
          <>
            <ToolbarChoice showLabels label={text("View", "视图")} value={showRaw ? "raw" : "diff"} onChange={(value) => setShowRaw(value === "raw")}
              options={[{ value: "diff", label: text("Diff", "差异视图"), icon: FileDiff }, { value: "raw", label: text("Raw", "原始文本"), icon: FileText }]} />
            <ToolbarSeparator />
          </>
        ) : null}
        <span className={previewStyles.meta}>
          {text(parsed.files.length === 1 ? "1 file" : `${parsed.files.length} files`, `${parsed.files.length} 个文件`)}
        </span>
        <span className="font-mono text-fs-xs text-(--git-added)">+{parsed.additions}</span>
        <span className="font-mono text-fs-xs text-(--git-removed)">−{parsed.deletions}</span>
      </PreviewToolbar>
      {showRaw || parsed.files.length === 0 ? (
        <div className="min-h-0 flex-1 overflow-auto">{fallback}</div>
      ) : (
        <div className="min-h-0 flex-1 space-y-4 overflow-auto p-4">
          {parsed.files.map((file, fileIdx) => {
            const isCollapsed = Boolean(collapsed[fileIdx]);
            const chunks = chunkLines(file.lines);
            const useChunkVisibility = chunks.length > 1;
            return (
              <section
                key={`${file.header}-${fileIdx}`}
                className="overflow-hidden rounded-md border border-(--border-light)"
                style={manyFiles ? {
                  contentVisibility: "auto",
                  containIntrinsicSize: `auto ${isCollapsed ? 32 : Math.min(800, 32 + file.lines.length * DIFF_ROW_ESTIMATE_PX)}px`,
                } : undefined}
              >
                <button
                  type="button"
                  data-slot="diff-header"
                  aria-expanded={!isCollapsed}
                  onClick={() => setCollapsed((prev) => ({ ...prev, [fileIdx]: !prev[fileIdx] }))}
                  className={cn(
                    "flex w-full cursor-pointer items-center justify-between gap-2 rounded-none border-0 bg-(--bg-secondary) px-3 py-1.5 font-mono text-fs-xs hover:bg-(--bg-hover)",
                    !isCollapsed && "border-b border-(--border-light)",
                  )}
                >
                  <span className="flex min-w-0 items-center gap-1.5 font-medium text-text-primary">
                    <ChevronRight className={cn("size-3.5 shrink-0 text-text-muted op-disclosure-chev", !isCollapsed && "rotate-90")} data-open={!isCollapsed ? "true" : undefined} aria-hidden="true" />
                    <span className="truncate">{file.header}</span>
                  </span>
                  <span className="inline-flex shrink-0 items-center gap-2">
                    <span className="text-(--git-added)">+{file.additions}</span>
                    <span className="text-(--git-removed)">−{file.deletions}</span>
                  </span>
                </button>
                <MotionDrawer open={!isCollapsed}>
                  <div className="overflow-x-auto font-mono text-fs-xs">
                    {chunks.map((chunk, chunkIdx) => (
                      <div
                        key={chunkIdx}
                        data-diff-chunk={String(chunkIdx)}
                        style={useChunkVisibility ? {
                          contentVisibility: "auto",
                          containIntrinsicSize: `auto ${chunk.length * DIFF_ROW_ESTIMATE_PX}px`,
                          contain: "layout style",
                        } : undefined}
                      >
                        {chunk.map((line, lineIdx) => {
                          const rowStyle =
                            line.kind === "add"
                              ? { backgroundColor: "color-mix(in srgb, var(--git-added) 14%, transparent)" }
                              : line.kind === "del"
                                ? { backgroundColor: "color-mix(in srgb, var(--git-removed) 14%, transparent)" }
                                : line.kind === "hunk"
                                  ? { backgroundColor: "color-mix(in srgb, var(--accent-blue) 10%, transparent)" }
                                  : undefined;
                          const prefix = line.kind === "add" ? "+" : line.kind === "del" ? "−" : line.kind === "hunk" ? "" : " ";
                          return (
                            <div key={lineIdx} style={rowStyle} className="flex min-w-full w-max">
                              <span className="w-10 shrink-0 select-none border-r border-(--border-light) px-2 py-0.5 text-right text-text-muted">
                                {line.oldLine ?? ""}
                              </span>
                              <span className="w-10 shrink-0 select-none border-r border-(--border-light) px-2 py-0.5 text-right text-text-muted">
                                {line.newLine ?? ""}
                              </span>
                              <span
                                className={`flex-1 whitespace-pre px-2 py-0.5 ${
                                  line.kind === "add"
                                    ? "text-(--git-added)"
                                    : line.kind === "del"
                                      ? "text-(--git-removed)"
                                      : line.kind === "hunk" || line.kind === "meta"
                                        ? "text-text-muted"
                                        : "text-text-primary"
                                }`}
                              >
                                {prefix}{line.text}
                              </span>
                            </div>
                          );
                        })}
                      </div>
                    ))}
                  </div>
                </MotionDrawer>
              </section>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default DiffPreview;
