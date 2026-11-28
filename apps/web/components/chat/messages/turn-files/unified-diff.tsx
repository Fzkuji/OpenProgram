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

/** The `<pre>` of coloured, numbered diff rows. Empty diff → null. */
export function UnifiedDiff({ diff }: { diff: string }) {
  const rows = useMemo(() => (diff ? parseUnifiedDiff(diff) : []), [diff]);
  if (rows.length === 0) return null;
  return (
    <pre className="file-diff-body">
      {rows.map((r, i) => (
        <div key={i} className={`file-diff-line is-${r.kind}`}>
          <span className="file-diff-no">{r.oldNo}</span>
          <span className="file-diff-no">{r.newNo}</span>
          <span className="file-diff-text">{r.text || " "}</span>
        </div>
      ))}
    </pre>
  );
}
