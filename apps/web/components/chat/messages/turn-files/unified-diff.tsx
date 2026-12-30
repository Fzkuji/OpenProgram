"use client";

/**
 * Shared unified-diff renderer — the parse + the coloured rows.
 *
 * Hand-rolled on purpose: a unified diff is line-prefixed text, so
 * colouring it is a parse of the first character plus a hunk-header
 * regex. No diff library is worth the bundle for that.
 *
 * Used inline under a turn's file-edit card (turn-files-chips.tsx).
 * Styling lives on `.file-diff-*` in app/styles/detail.css.
 */
import { useMemo } from "react";

import { parseUnifiedDiff } from "./unified-diff-parse.ts";
import { renderDiffCode, useDiffHighlights } from "./use-diff-highlight.tsx";

/** The `<pre>` of coloured, numbered diff rows. Empty diff → null. */
const FILE_HEADER_LINE = /^(?:---|\+\+\+|diff |index |new file mode|deleted file mode|old mode|new mode|similarity index|rename from|rename to)/;

export interface UnifiedDiffProps {
  diff: string;
  /** Optional file path or filename for lazy syntax highlighting by extension. */
  filePath?: string;
  /** Render the old/new line-number gutter columns (default true). */
  showLineNumbers?: boolean;
  /** Hide file metadata header lines (---/+++/diff/index) when the caller draws its own header. */
  hideFileHeaders?: boolean;
  /** Optional cap on visible rows (for bounded inline previews). */
  maxRows?: number;
  /** Additional class names on the `<pre>` container. */
  className?: string;
}

export function UnifiedDiff({
  diff,
  filePath,
  showLineNumbers = true,
  hideFileHeaders = false,
  maxRows,
  className,
}: UnifiedDiffProps) {
  const rows = useMemo(() => {
    if (!diff) return [];
    const parsed = parseUnifiedDiff(diff);
    const filtered = hideFileHeaders
      ? parsed.filter((row) => row.kind !== "meta" || !FILE_HEADER_LINE.test(row.text))
      : parsed;
    return typeof maxRows === "number" && maxRows >= 0 && filtered.length > maxRows
      ? filtered.slice(0, maxRows)
      : filtered;
  }, [diff, hideFileHeaders, maxRows]);
  const { wordHighlights, syntaxByRow, hasSyntax } = useDiffHighlights(rows, filePath, diff);
  if (rows.length === 0) return null;
  const classes = [
    "file-diff-body",
    showLineNumbers ? "" : "is-unnumbered",
    hasSyntax ? "is-highlighted" : "",
    className ?? "",
  ].filter(Boolean).join(" ");
  return (
    <pre className={classes}>
      {rows.map((r, i) => {
        const isCodeLine = r.kind === "add" || r.kind === "del" || r.kind === "ctx";
        const prefix = isCodeLine ? r.text.slice(0, 1) : "";
        const code = isCodeLine ? r.text.slice(1) : "";
        const markClass = r.kind === "add"
          ? "file-diff-word-add"
          : r.kind === "del"
            ? "file-diff-word-del"
            : "";
        return (
          <div key={i} className={`file-diff-line is-${r.kind}`}>
            {showLineNumbers ? (
              <>
                <span className="file-diff-no">{r.oldNo}</span>
                <span className="file-diff-no">{r.newNo}</span>
              </>
            ) : null}
            <span className="file-diff-text">
              {isCodeLine ? (
                <>
                  {prefix ? <span className="file-diff-sign">{prefix}</span> : null}
                  {code
                    ? renderDiffCode(code, syntaxByRow?.get(i), wordHighlights.get(i), markClass)
                    : (prefix ? null : " ")}
                </>
              ) : (r.text || " ")}
            </span>
          </div>
        );
      })}
    </pre>
  );
}
