"use client";
import { startTransition, useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { flushSync } from "react-dom";
import {
  OVERSCAN_PX, heightsFor, noteChatWidth, placeAt, topOfPlace, type ViewPlace, type WindowNode,
} from "@/lib/chat/history/message-window";
import { AT_LATEST_PX } from "@/lib/chat/history/chat-scroll";
import { rowsInUse, watchRowsInUse } from "@/lib/chat/history/rows-in-use";
import { measurePartsAgain } from "@/lib/chat/markdown/written-parts";
import { canvasPanesMoving, onCanvasMotionChange } from "@/lib/tabs/canvas/canvas-motion";
import { onRailMotionChange, railsMoving } from "@/lib/tabs/canvas/rail-motion";

const WIDTH_SETTLE_MS = 120;
/** How far the view moves before the rows follow it. The overscan covers
 *  the difference, so small moves, and a reply growing under a view that
 *  follows it, do not render the list. */
const FOLLOW_SLACK_PX = 400;
/** The widest the overscan gets, for a view thrown a long way. */
const MAX_OVERSCAN_PX = 12_000;
/** Set on the chat area while its width is changing. Rows off screen then
 *  keep their last laid-out size and skip layout (transcript.css), so a
 *  drag re-wraps only what is visible; everything re-wraps once at rest. */
export const WIDTH_SETTLING_ATTR = "data-width-settling";
const ROW_SELECTOR = ":scope > .msg-slot, :scope > .message, :scope > div[style*=contents] > .message";

interface MeasuredView {
  key: string | null;
  place: ViewPlace;
  h: number;
  overscan: number;
  /** Rows the reader is using, drawn wherever the view is (rows-in-use.ts). */
  inUse: readonly string[];
}

function sameIds(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((id, at) => id === b[at]);
}

/** Where the view stands in the transcript, kept as a place in a row, so it
 *  holds when turns join or leave the window at either end. */
export function useMessageViewport(chatKey: string | null, nodes: readonly WindowNode[], paintRows: boolean, areaRef?: RefObject<HTMLElement | null>) {
  const nodesRef = useRef(nodes);
  const [measured, setView] = useState<MeasuredView>(() => {
    const h = typeof document !== "undefined"
      ? document.getElementById("chatArea")?.clientHeight || 800
      : 800;
    return { key: null, place: null, h, overscan: OVERSCAN_PX, inUse: [] };
  });
  // The first render of a conversation has no measurement of its own, only
  // the one left by the conversation shown before. It opens at the end, so
  // that is where its rows are mounted.
  const view = measured.key === chatKey ? measured : { ...measured, place: null, inUse: [] };
  const viewRef = useRef(view);
  useLayoutEffect(() => {
    nodesRef.current = nodes;
    viewRef.current = view;
  });
  const measureGate = useRef(false);
  // Counts the changes of measured heights the rows drawn depend on.
  const [measureGen, setMeasureGen] = useState(0);
  // The area's box as its observer last reported it, with the client size
  // read then. A scroll moves the view and never the size, and an area shown
  // again (back from Settings) has the size it had: only a box that changed
  // reads the size again, since reading it lays the page out.
  const known = useRef<{ area: HTMLElement; boxWidth: number; boxHeight: number; width: number; height: number } | null>(null);
  const notifyMeasured = useCallback(() => {
    if (measureGate.current) return;
    measureGate.current = true;
    requestAnimationFrame(() => {
      measureGate.current = false;
      setMeasureGen((n) => n + 1);
    });
  }, []);
  useEffect(() => {
    if (!paintRows) return;
    const area = areaRef?.current ?? document.getElementById("chatArea");
    if (!area) return;
    let raf = 0;
    let repaintRaf = 0;
    let size = known.current?.area === area ? known.current : null;
    let lastWidth = size?.width ?? area.clientWidth;
    let widthChanged = false;
    let idle: ReturnType<typeof setTimeout> | undefined;
    let widthSettle: ReturnType<typeof setTimeout> | undefined;
    const panesMoving = () => canvasPanesMoving() || railsMoving();
    // Chromium can keep a stale raster for one very tall text block (a
    // multi-thousand-line reply) after a width change, leaving the view
    // blank until the next scroll. Re-layering the list for one frame
    // forces a fresh raster without touching scroll position.
    const repaint = () => {
      const list = area.querySelector<HTMLElement>("#chatMessages");
      if (!list) return;
      list.style.willChange = "transform";
      cancelAnimationFrame(repaintRaf);
      repaintRaf = requestAnimationFrame(() => {
        repaintRaf = requestAnimationFrame(() => { list.style.willChange = ""; });
      });
    };
    const beginSettling = () => {
      if (!area.hasAttribute(WIDTH_SETTLING_ATTR)) area.setAttribute(WIDTH_SETTLING_ATTR, "");
    };
    // Rows above the viewport re-wrap when the attribute goes. The chat
    // area has no native scroll anchoring, so hold the first visible row
    // where it is, unless the view sits at the bottom (the stick hook
    // keeps it there).
    const endSettling = () => {
      if (!area.hasAttribute(WIDTH_SETTLING_ATTR)) return;
      const list = area.querySelector<HTMLElement>(".chat-messages");
      const atBottom = area.scrollHeight - area.scrollTop - area.clientHeight < 2;
      let anchor: HTMLElement | null = null;
      let before = 0;
      if (list && !atBottom) {
        const top = area.getBoundingClientRect().top;
        for (const row of list.querySelectorAll<HTMLElement>(ROW_SELECTOR)) {
          const box = row.getBoundingClientRect();
          if (box.bottom > top) { anchor = row; before = box.top; break; }
        }
      }
      area.removeAttribute(WIDTH_SETTLING_ATTR);
      measurePartsAgain(area);
      if (anchor?.isConnected) area.scrollTop += anchor.getBoundingClientRect().top - before;
    };
    // A new width changes every row's height. While a pane or window is
    // being resized only the visible rows re-wrap (see beginSettling), and
    // the remembered heights and the repaint layer wait until the width
    // holds still instead of re-rendering the list each frame.
    const settleWidth = () => {
      widthSettle = undefined;
      if (panesMoving()) return;
      const changed = widthChanged;
      widthChanged = false;
      endSettling();
      if (!changed) return;
      const settledWidth = area.clientWidth;
      if (settledWidth > 0) {
        size = known.current = { area, boxWidth: settledWidth, boxHeight: area.clientHeight, width: settledWidth, height: area.clientHeight };
        lastWidth = settledWidth;
      }
      syncView();
      repaint();
      if (chatKey && settledWidth > 0 && noteChatWidth(chatKey, settledWidth)) setMeasureGen((n) => n + 1);
    };
    const syncView = () => {
      if (!chatKey) return;
      const h = size?.height ?? area.clientHeight;
      if (h <= 0) return;
      const was = viewRef.current;
      const top = area.scrollTop;
      const end = area.scrollHeight - h;
      const heights = heightsFor(chatKey);
      const stood = topOfPlace(nodesRef.current, heights, was.place) ?? end;
      const moved = Math.abs(top - Math.min(stood, end));
      const inUse = rowsInUse(area);
      if (was.key === chatKey && moved < FOLLOW_SLACK_PX && Math.abs(h - was.h) < FOLLOW_SLACK_PX
        && sameIds(was.inUse, inUse)) return;
      const next: MeasuredView = {
        key: chatKey, h, inUse,
        place: end - top <= AT_LATEST_PX ? null : placeAt(nodesRef.current, heights, top),
        overscan: Math.min(MAX_OVERSCAN_PX, Math.max(OVERSCAN_PX, moved * 3)),
      };
      // A view that left the drawn rows behind draws its own before this
      // frame is painted, and the wider overscan, for where the throw may go
      // on to, when there is time. Otherwise both can wait.
      if (moved > was.overscan) {
        viewRef.current = { ...next, overscan: OVERSCAN_PX };
        flushSync(() => setView(viewRef.current));
        startTransition(() => setView((shown) => (shown.place === next.place && shown.key === next.key ? next : shown)));
        return;
      }
      viewRef.current = next;
      setView(next);
    };
    const noteWidth = (width: number) => {
      if (width > 0 && width !== lastWidth) {
        lastWidth = width;
        widthChanged = true;
        beginSettling();
        clearTimeout(widthSettle);
        widthSettle = panesMoving() ? undefined : setTimeout(settleWidth, WIDTH_SETTLE_MS);
      } else if (!widthSettle && !panesMoving() && chatKey && width > 0 && noteChatWidth(chatKey, width)) {
        setMeasureGen((n) => n + 1);
      }
    };
    const sync = () => {
      raf = 0;
      syncView();
    };
    const schedule = () => { if (!raf) raf = requestAnimationFrame(sync); };
    // Called where the observer reports, after layout, so the reads here
    // do not lay the page out again.
    const resized = (boxWidth: number, boxHeight: number) => {
      const width = area.clientWidth;
      size = known.current = { area, boxWidth, boxHeight, width, height: area.clientHeight };
      noteWidth(width);
      syncView();
    };
    // Another conversation in an area of a known size: its heights are
    // keyed by the width already read.
    if (size && chatKey && size.width > 0 && noteChatWidth(chatKey, size.width)) setMeasureGen((n) => n + 1);
    const onScroll = (event: Event) => {
      // Width changes during a rail or canvas move re-wrap text and emit
      // trusted scroll events; settleWidth() syncs the viewport once the move ends.
      if (event.isTrusted && panesMoving()) return;
      // The app announces a view it placed itself (restoreHistoryAnchor) with
      // an event of its own, from a task: the rows there are drawn at once.
      if (!event.isTrusted) syncView();
      else schedule();
      clearTimeout(idle);
      idle = setTimeout(() => setView(prev => prev.overscan === OVERSCAN_PX ? prev : { ...prev, overscan: OVERSCAN_PX }), 180);
    };
    area.addEventListener("scroll", onScroll, { passive: true });
    const offRowsInUse = watchRowsInUse(area, schedule);
    const ro = new ResizeObserver((entries) => {
      const box = entries.findLast((entry) => entry.target === area)?.contentRect;
      // An area under a hidden ancestor reports no box; it keeps its view.
      if (box && !box.width && !box.height) return;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      // While a rail or canvas pane is moving, record width changes straight
      // from the observer's contentRect without reading clientWidth/scrollHeight
      // or scanning rowsInUse on every frame; settleWidth() catches up once.
      if (panesMoving()) {
        beginSettling();
        if (box && box.width > 0 && box.width !== lastWidth) {
          lastWidth = box.width;
          widthChanged = true;
        }
        return;
      }
      // The rows alone grew or shrank: the view may stand elsewhere in them.
      if (!box || (size && size.boxWidth === box.width && size.boxHeight === box.height)) syncView();
      else resized(box.width, box.height);
    });
    ro.observe(area);
    const column = area.querySelector<HTMLElement>(".chat-messages");
    if (column) ro.observe(column);
    // A canvas drag or rail resize/transition may resize this pane from its
    // first frame on. Start settling with it rather than one frame late, and
    // keep off-screen rows skipped until the move finishes.
    const onMotion = () => {
      if (panesMoving()) {
        clearTimeout(widthSettle);
        widthSettle = undefined;
        beginSettling();
      } else if (!widthSettle && area.hasAttribute(WIDTH_SETTLING_ATTR)) {
        widthSettle = setTimeout(settleWidth, WIDTH_SETTLE_MS);
      }
    };
    if (panesMoving()) beginSettling();
    const offCanvasMotion = onCanvasMotionChange(onMotion);
    const offRailMotion = onRailMotionChange(onMotion);
    return () => {
      offCanvasMotion();
      offRailMotion();
      offRowsInUse();
      area.removeAttribute(WIDTH_SETTLING_ATTR);
      area.removeEventListener("scroll", onScroll);
      ro.disconnect();
      if (raf) cancelAnimationFrame(raf);
      cancelAnimationFrame(repaintRaf);
      clearTimeout(idle);
      clearTimeout(widthSettle);
    };
  }, [chatKey, paintRows, areaRef]);
  return { view, measureGen, notifyMeasured };
}
