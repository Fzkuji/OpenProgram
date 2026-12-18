"use client";

import { memo, useContext, type ReactNode } from "react";
import type { ConvSummary } from "@/lib/session-store/types";
import { ListContext } from "./list-context";
import { drawRun, GAP, INITIAL_ROWS, useRun } from "./list-window";
import { SessionRow } from "./session-row";
import { standsFor } from "./undrawn";

interface RowRunProps {
  rows: readonly ConvSummary[];
  /** Rows of the list above this run, for what is drawn before anything is
   *  measured. Read when the run mounts; later it changes nothing. */
  start: number;
  className?: string;
  /** The block under the run has a footer (sidebar.module.css). */
  hasMore?: boolean;
  /** Drawn after the rows, in the same column. */
  children?: ReactNode;
}

/** A column of conversations, of which those near the view are drawn (list-window.ts). */
export const RowRun = memo(function RowRun({ rows, start, className = "", hasMore, children }: RowRunProps) {
  const { window: list, windowed, keep, view } = useContext(ListContext);
  const [element, shown] = useRun(list, "data-conv-row", () => Math.max(0, INITIAL_ROWS - start), (run, { row }) => {
    const { top } = run.getBoundingClientRect();
    const pitch = row + GAP;
    const within = (index: number) => Math.max(0, Math.min(rows.length, index));
    return (from, to) => ({ from: within(Math.floor((from - top) / pitch)), to: within(Math.ceil((to - top) / pitch)) });
  }, rows.length);
  const draw = (index: number) => <SessionRow key={rows[index].id} conv={rows[index]} />;
  return (
    <div ref={element} data-row-run="" data-has-more={hasMore ? "" : undefined} className={`flex flex-col gap-px ${className}`}>
      {windowed ? drawRun(
        rows.length, shown,
        (shown.focused ? [...keep, shown.focused] : keep).map((id) => view.indexIn(rows, id)),
        draw,
        (from, to) => (
          <div
            key={`box:${from}`}
            ref={(box) => standsFor(box, { rows: rows.slice(from, to) })}
            aria-hidden="true"
            data-undrawn="rows"
            data-count={to - from}
            className="shrink-0"
            style={{ height: (to - from) * (shown.metrics.row + GAP) - GAP }}
          />
        ),
      ) : rows.map((_, index) => draw(index))}
      {children}
    </div>
  );
}, (a, b) => a.rows === b.rows && a.className === b.className && a.hasMore === b.hasMore && a.children === b.children);
