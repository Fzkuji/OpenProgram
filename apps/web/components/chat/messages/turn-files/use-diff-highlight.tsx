"use client";

/**
 * Shared React hook & renderer for lazy syntax highlighting + bounded
 * intra-line word diffs across `ReviewDiff` and `UnifiedDiff`.
 *
 * Uses a module-cached dynamic `import("@/lib/documents/code-highlighter")`
 * subscribed via `useSyncExternalStore` so:
 * - `highlight.js` never enters `page_code_root`, `page_code_shell`, or `page_code_phone`.
 * - Once loaded once, switching files in Review renders syntax colors on the
 *   first frame with zero flash and zero `setState` inside `useEffect`.
 */
import { useEffect, useMemo, useSyncExternalStore, type ReactNode } from "react";

import {
  canSyntaxHighlightPath,
  computeDiffWordHighlights,
  highlightDiffRows,
  inferDiffFilePath,
  MAX_SYNTAX_HIGHLIGHT_LINES,
  mergeSyntaxAndWordDiff,
  type CodeHighlighterLike,
  type DiffLineSegment,
  type SyntaxRun,
  type TextRange,
} from "./diff-highlight.ts";
import type { DiffLine } from "./unified-diff-parse.ts";

let cachedHighlighter: CodeHighlighterLike | null = null;
let loadPromise: Promise<void> | null = null;
const listeners = new Set<() => void>();

function subscribeHighlighter(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function getHighlighterSnapshot(): CodeHighlighterLike | null {
  return cachedHighlighter;
}

function ensureHighlighterLoaded(): void {
  if (cachedHighlighter || loadPromise) return;
  loadPromise = import("@/lib/documents/code-highlighter")
    .then((mod) => {
      cachedHighlighter = mod;
      for (const listener of [...listeners]) listener();
    })
    .catch(() => {
      loadPromise = null;
    });
}

/** Test hook to reset cached lazy loader state between isolated unit tests. */
export function resetDiffHighlighterForTest(): void {
  cachedHighlighter = null;
  loadPromise = null;
}

export function useDiffHighlights(
  rows: readonly Pick<DiffLine, "kind" | "text">[],
  filePath: string | undefined,
  diff: string,
): {
  wordHighlights: Map<number, TextRange[]>;
  syntaxByRow: Map<number, SyntaxRun[]> | null;
  hasSyntax: boolean;
} {
  const effectivePath = useMemo(
    () => filePath || inferDiffFilePath(diff) || "",
    [filePath, diff],
  );
  const wantsSyntax = Boolean(
    effectivePath
    && canSyntaxHighlightPath(effectivePath)
    && rows.length > 0
    && rows.length <= MAX_SYNTAX_HIGHLIGHT_LINES,
  );

  const highlighter = useSyncExternalStore(
    subscribeHighlighter,
    getHighlighterSnapshot,
    () => null,
  );

  useEffect(() => {
    if (wantsSyntax && !highlighter) ensureHighlighterLoaded();
  }, [wantsSyntax, highlighter]);

  const wordHighlights = useMemo(() => computeDiffWordHighlights(rows), [rows]);
  const syntaxByRow = useMemo(() => {
    if (!wantsSyntax || !highlighter) return null;
    return highlightDiffRows(rows, effectivePath, highlighter);
  }, [wantsSyntax, highlighter, rows, effectivePath]);

  return {
    wordHighlights,
    syntaxByRow,
    hasSyntax: Boolean(syntaxByRow && syntaxByRow.size > 0),
  };
}

function renderSegment(segment: DiffLineSegment, key: number): ReactNode {
  return segment.className
    ? <span key={key} className={segment.className}>{segment.text}</span>
    : segment.text;
}

/** Render one diff line's code payload (without the leading +/-/space sign)
 *  with optional syntax token spans and contiguous `<mark>` word-diff spans. */
export function renderDiffCode(
  code: string,
  syntaxRuns: readonly SyntaxRun[] | undefined,
  changedRanges: readonly TextRange[] | undefined,
  markClassName: string,
): ReactNode {
  if (!code) return " ";
  if (!syntaxRuns && !changedRanges?.length) return code;
  const segments = mergeSyntaxAndWordDiff(code, syntaxRuns, changedRanges);
  if (segments.length === 0) return code;

  const nodes: ReactNode[] = [];
  let i = 0;
  while (i < segments.length) {
    if (segments[i].changed && markClassName) {
      const start = i;
      const children: ReactNode[] = [];
      while (i < segments.length && segments[i].changed) {
        children.push(renderSegment(segments[i], i));
        i += 1;
      }
      nodes.push(<mark key={`m${start}`} className={markClassName}>{children}</mark>);
    } else {
      nodes.push(renderSegment(segments[i], i));
      i += 1;
    }
  }
  return nodes;
}
