"use client";
import { useMemo, type RefObject } from "react";
import { useShallow } from "zustand/react/shallow";
import {
  collectAlwaysLive, decideLiveRows, heightsFor, topOfPlace, type WindowNode, type WindowOptions,
} from "@/lib/chat/history/message-window";
import { useSessionStore } from "@/lib/session-store";
import { selectRowStructure } from "@/lib/chat/history/row-structure";
import { useMessageViewport } from "./use-message-viewport";
import { useTranscriptOpening } from "./use-transcript-opening";

/**
 * The rows a transcript draws, for the main chat and a split pane alike:
 * the ones in and near the view, the last one, any still running, the ones
 * the reader is using, and `targets` (a match, a message being sought).
 * `liveRows` is null while every row is drawn (a short transcript, or a
 * list that paints none).
 */
export function useRowWindow({ viewKey, chatKey, ids, paintRows, targets, areaRef }: {
  viewKey: string | null;
  chatKey: string | null;
  ids: readonly string[];
  paintRows: boolean;
  targets: readonly (string | null | undefined)[];
  areaRef?: RefObject<HTMLElement | null>;
}): { liveRows: ReadonlySet<string> | null; notifyMeasured: () => void } {
  const nodes = useMemo<WindowNode[]>(() => ids.map((id) => ({ kind: "row", id })), [ids]);
  const selectStanding = useMemo(() => selectRowStructure(viewKey, (_, rows) =>
    paintRows ? [...collectAlwaysLive(ids, (id) => rows[id])] : [],
  ), [ids, paintRows, viewKey]);
  const standing = useSessionStore(useShallow(selectStanding));
  const { view, measureGen, notifyMeasured } = useMessageViewport(chatKey, nodes, paintRows, areaRef);
  const opts = useMemo<WindowOptions | null>(() => {
    // The height cache changes in place; the count says when it did.
    void measureGen;
    if (!paintRows || !chatKey) return null;
    const heights = heightsFor(chatKey);
    return {
      nodes, heights,
      // A view whose row is gone (the window was read again) stands at the end.
      scrollTop: topOfPlace(nodes, heights, view.place) ?? Infinity,
      viewH: view.h,
      overscan: view.overscan,
      always: new Set([...standing, ...view.inUse, ...targets.filter((id): id is string => !!id)]),
      listLen: nodes.length,
    };
  }, [nodes, standing, view, measureGen, paintRows, chatKey, targets]);
  // A conversation just shown paints its latest screen first and the rows
  // above it next.
  const tailRows = useTranscriptOpening(chatKey, opts);
  const liveRows = useMemo(() => (opts ? decideLiveRows({ ...opts, tailRows }) : null), [opts, tailRows]);
  return { liveRows, notifyMeasured };
}
