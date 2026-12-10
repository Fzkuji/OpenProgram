"use client";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { RECYCLE_MIN_ROWS, noteChatWidth } from "@/lib/chat/history/message-window";
import { canvasPanesMoving, onCanvasMotionChange } from "@/lib/tabs/canvas/canvas-motion";

const WIDTH_SETTLE_MS = 120;
/** How far the view may drift mid-move before the rows follow it. */
const MOVE_SLACK = 400;
/** Set on the chat area while its width is changing. Rows off screen then
 *  keep their last laid-out size and skip layout (transcript.css), so a
 *  drag re-wraps only what is visible; everything re-wraps once at rest. */
export const WIDTH_SETTLING_ATTR = "data-width-settling";
const ROW_SELECTOR = ":scope > .msg-slot, :scope > .message, :scope > div[style*=contents] > .message";

/** Measured viewport with extra mounted content for large scroll deltas. */
export function useMessageViewport(chatKey: string | null, rowCount: number, paintRows: boolean, areaRef?: RefObject<HTMLElement | null>) {
  const recycleActive = rowCount >= RECYCLE_MIN_ROWS;
  const recycleActiveRef = useRef(recycleActive);
  recycleActiveRef.current = recycleActive;
  const [measured, setView] = useState<{ key: string | null; top: number; h: number; overscan: number }>(() => {
    const h = typeof document !== "undefined"
      ? (areaRef?.current ?? document.getElementById("chatArea"))?.clientHeight || 800
      : 800;
    return { key: null, top: Infinity, h, overscan: 1600 };
  });
  // The first render of a conversation has no measurement of its own, only
  // the one left by the conversation shown before. It opens at the end, so
  // that is where its rows are mounted (decideLiveRows reads Infinity so).
  const view = measured.key === chatKey ? measured : { ...measured, top: Infinity };
  const measureGate = useRef(false);
  const [, setMeasureGen] = useState(0);
  // The area's box as its observer last reported it, with the client size
  // read then. A scroll moves the view and never the size, and an area shown
  // again (back from Settings) has the size it had: only a box that changed
  // reads the size again, since reading it lays the page out.
  const known = useRef<{ area: HTMLElement; boxWidth: number; boxHeight: number; width: number; height: number } | null>(null);
  const notifyMeasured = useCallback(() => {
    if (!recycleActiveRef.current || measureGate.current) return;
    measureGate.current = true;
    requestAnimationFrame(() => {
      measureGate.current = false;
      if (recycleActiveRef.current) setMeasureGen((n) => n + 1);
    });
  }, []);
  useLayoutEffect(() => {
    if (!paintRows || rowCount < RECYCLE_MIN_ROWS) return;
    const area = areaRef?.current ?? document.getElementById("chatArea");
    if (!area) return;
    const next = { key: chatKey, top: area.scrollTop, h: area.clientHeight, overscan: 1600 };
    setView((prev) => (prev.key === next.key && prev.top === next.top && prev.h === next.h ? prev : next));
  }, [chatKey, rowCount, paintRows, areaRef]);
  useEffect(() => {
    if (!paintRows) return;
    const area = areaRef?.current ?? document.getElementById("chatArea");
    if (!area) return;
    let raf = 0;
    let repaintRaf = 0;
    let size = known.current?.area === area ? known.current : null;
    let lastWidth = size?.width ?? area.clientWidth;
    let idle: ReturnType<typeof setTimeout> | undefined;
    let widthSettle: ReturnType<typeof setTimeout> | undefined;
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
      if (anchor?.isConnected) area.scrollTop += anchor.getBoundingClientRect().top - before;
    };
    // A new width changes every row's height. While a pane or window is
    // being resized only the visible rows re-wrap (see beginSettling), and
    // the remembered heights and the repaint layer wait until the width
    // holds still instead of re-rendering the list each frame.
    const settleWidth = () => {
      widthSettle = undefined;
      if (canvasPanesMoving()) return;
      endSettling();
      syncView();
      repaint();
      if (chatKey && area.clientWidth > 0 && noteChatWidth(chatKey, area.clientWidth) && recycleActiveRef.current) {
        setMeasureGen((n) => n + 1);
      }
    };
    // While the panes move the box changes a little every frame. The
    // overscan covers that, so the rows re-render once at rest
    // (settleWidth) rather than on every frame of the move.
    const syncView = () => {
      if (!recycleActiveRef.current) return;
      setView(prev => {
        const overscan = prev.key === chatKey && Number.isFinite(prev.top)
          ? Math.min(12000, Math.max(1600, Math.abs(area.scrollTop - prev.top) * 3))
          : 1600;
        const next = { key: chatKey, top: area.scrollTop, h: size?.height ?? area.clientHeight, overscan };
        if (prev.key===next.key && prev.top===next.top && prev.h===next.h) return prev;
        if (canvasPanesMoving() && Math.abs(next.top-prev.top) < MOVE_SLACK && Math.abs(next.h-prev.h) < MOVE_SLACK) return prev;
        return next;
      });
    };
    const noteWidth = (width: number) => {
      if (width > 0 && width !== lastWidth) {
        lastWidth = width;
        beginSettling();
        clearTimeout(widthSettle);
        widthSettle = setTimeout(settleWidth, WIDTH_SETTLE_MS);
      } else if (!widthSettle && chatKey && width > 0 && noteChatWidth(chatKey, width) && recycleActiveRef.current) {
        setMeasureGen((n) => n + 1);
      }
    };
    const sync = () => {
      raf = 0;
      syncView();
    };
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
    if (size && chatKey && size.width > 0 && noteChatWidth(chatKey, size.width) && recycleActiveRef.current) {
      setMeasureGen((n) => n + 1);
    }
    const onScroll = () => {
      if (!recycleActiveRef.current) return;
      if (!raf) raf = requestAnimationFrame(sync);
      clearTimeout(idle);
      idle = setTimeout(() => setView(prev => prev.overscan===1600 ? prev : {...prev,overscan:1600}), 180);
    };
    area.addEventListener("scroll", onScroll, { passive: true });
    const ro = new ResizeObserver((entries) => {
      const box = entries[entries.length - 1]?.contentRect;
      // An area under a hidden ancestor reports no box; it keeps its view.
      if (!box || (!box.width && !box.height)) return;
      if (size && size.boxWidth === box.width && size.boxHeight === box.height) return;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      resized(box.width, box.height);
    });
    ro.observe(area);
    // A canvas drag may resize this pane from its first frame on. Start
    // settling with it rather than one frame late; it ends at rest.
    const offCanvasMotion = onCanvasMotionChange(() => {
      if (canvasPanesMoving()) beginSettling();
      else if (!widthSettle) widthSettle = setTimeout(settleWidth, WIDTH_SETTLE_MS);
    });
    return () => {
      offCanvasMotion();
      area.removeAttribute(WIDTH_SETTLING_ATTR);
      area.removeEventListener("scroll", onScroll);
      ro.disconnect();
      if (raf) cancelAnimationFrame(raf);
      cancelAnimationFrame(repaintRaf);
      clearTimeout(idle);
      clearTimeout(widthSettle);
    };
  }, [chatKey, paintRows, areaRef]);
  return {view, notifyMeasured};
}
