"use client";
import { startTransition, useEffect, useMemo, useState } from "react";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { rowsToFill, type WindowOptions } from "@/lib/chat/history/message-window";

/**
 * How many rows, counted from the end, a conversation just shown may paint
 * (decideLiveRows' `tailRows`). It opens with the rows that fill the view,
 * so the first frame after a switch is the latest screen and not the whole
 * conversation; once that frame is painted, the rest the window paints
 * follow in one transition a click can interrupt. Infinity from then on
 * for that visit: rows read later (an older page) paint as the
 * window says, never held back. Two steps whatever the length, so a longer
 * conversation costs no more commits to open.
 *
 * A conversation still being read opens when its rows come. `opts` is null
 * while the list paints no rows (a tab in the background).
 */
export function useTranscriptOpening(chatKey: string | null, opts: WindowOptions | null): number {
  // A short or empty conversation in between never needs a second paint.
  // Returning through it still starts a new visit, even for the same key.
  const visibleKey = opts ? chatKey : null;
  const visit = useMemo(() => ({ key: visibleKey }), [visibleKey]);
  const [opened, setOpened] = useState<typeof visit | null>(null);
  const fill = opts && chatKey && opened !== visit && opts.nodes.length > 0
    ? rowsToFill(opts.nodes, opts.heights, opts.viewH)
    : Infinity;
  // A view the rows already fill opens at once.
  const rows = opts && fill < opts.nodes.length ? fill : Infinity;
  const opening = Number.isFinite(rows);
  useEffect(() => {
    if (!opening) return;
    return afterNextPaint(() => startTransition(() => setOpened(visit)));
  }, [opening, visit]);
  return rows;
}
