"use client";
import { startTransition, useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { flushSync } from "react-dom";
import {
  OVERSCAN_PX, heightsFor, noteChatWidth, placeAt, topOfPlace, type ViewPlace, type WindowNode,
} from "@/lib/chat/history/message-window";
import { AT_LATEST_PX } from "@/lib/chat/history/chat-scroll";
import { rowsInUse, watchRowsInUse } from "@/lib/chat/history/rows-in-use";
import { measurePartsAgain } from "@/lib/chat/markdown/written-parts";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { onViewportMotionChange, viewportMoving } from "@/lib/tabs/canvas/rail-motion";

const WIDTH_SETTLE_MS = 120;
const FOLLOW_SLACK_PX = 400;
const MAX_OVERSCAN_PX = 12_000;
/** Set on the chat area while its width is changing so off-screen rows skip
 *  layout under `content-visibility: auto` (transcript.css). */
export const WIDTH_SETTLING_ATTR = "data-width-settling";
/** Matches transcript rows in both peer panes (direct `.msg-slot`/`.message`)
 *  and main chat (`#messages-mount > .msg-slot`), matching `transcript.css`. */
export const ROW_SELECTOR =
  ":scope > .msg-slot, :scope > .message, :scope > #messages-mount > .msg-slot, :scope > div[style*=contents] > :is(.msg-slot, .message)";

interface MeasuredView {
  key: string | null;
  place: ViewPlace;
  h: number;
  overscan: number;
  inUse: readonly string[];
}

type Plan = {
  el: HTMLElement;
  s: boolean;
  c: boolean;
  w: number;
  h: number;
  t: number;
  sh: number;
  a: { el: HTMLElement; top: number } | null;
  d: number;
  wr: (p: Plan) => void;
  cm: (p: Plan) => void;
};
type PaneJob = () => Plan | null;

const pendingSettle = new Set<PaneJob>();
let settleTimer: ReturnType<typeof setTimeout> | undefined;

/** Locate the first row intersecting or below `top` in O(log N) rect reads,
 *  falling back to linear scan if any zero-rect row breaks order. */
export function findVisibleAnchor(list: HTMLElement, top: number): { el: HTMLElement; top: number } | null {
  const rows = list.querySelectorAll<HTMLElement>(ROW_SELECTOR);
  let lo = 0, hi = rows.length - 1, hit: { el: HTMLElement; top: number } | null = null;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1, row = rows[mid]!, box = row.getBoundingClientRect();
    if (!(box.width || box.height || box.top || box.bottom)) {
      for (let i = lo; i <= hi; i += 1) {
        const b = rows[i]!.getBoundingClientRect();
        if (b.bottom > top) return { el: rows[i]!, top: b.top };
      }
      break;
    }
    if (box.bottom > top) { hit = { el: row, top: box.top }; hi = mid - 1; }
    else lo = mid + 1;
  }
  return hit;
}

function flushSettledPanes(): void {
  settleTimer = undefined;
  if (viewportMoving() || !pendingSettle.size) {
    pendingSettle.clear();
    return;
  }
  const plans: Plan[] = [];
  pendingSettle.forEach((prep) => { const p = prep(); if (p) plans.push(p); });
  pendingSettle.clear();
  if (!plans.length) return;
  for (const p of plans) if (p.s) p.el.removeAttribute(WIDTH_SETTLING_ATTR);
  for (const p of plans) {
    if (!p.s || !p.a?.el.isConnected) continue;
    p.d = p.a.el.getBoundingClientRect().top - p.a.top;
    if (p.c) p.sh = p.el.scrollHeight;
  }
  for (const p of plans) {
    if (p.s) {
      if (p.d) p.el.scrollTop += p.d;
      measurePartsAgain(p.el);
    }
    if (p.c) p.wr(p);
  }
  for (const p of plans) if (p.c) p.cm(p);
}

const toggleSettle = (job: PaneJob, on: boolean) => {
  if (on) {
    pendingSettle.add(job);
    clearTimeout(settleTimer);
    settleTimer = setTimeout(flushSettledPanes, WIDTH_SETTLE_MS);
  } else {
    pendingSettle.delete(job);
    if (!pendingSettle.size) { clearTimeout(settleTimer); settleTimer = undefined; }
  }
};

/** Where the view stands in the transcript, kept as a place in a row, so it
 *  holds when turns join or leave the window at either end. */
export function useMessageViewport(chatKey: string | null, nodes: readonly WindowNode[], paintRows: boolean, areaRef?: RefObject<HTMLElement | null>) {
  const nodesRef = useRef(nodes);
  const [measured, setView] = useState<MeasuredView>(() => ({
    key: null,
    place: null,
    h: typeof document !== "undefined" ? document.getElementById("chatArea")?.clientHeight || 800 : 800,
    overscan: OVERSCAN_PX,
    inUse: [],
  }));
  const view = measured.key === chatKey ? measured : { ...measured, place: null, inUse: [] };
  const viewRef = useRef(view);
  useLayoutEffect(() => {
    nodesRef.current = nodes;
    viewRef.current = view;
  });
  const measureGate = useRef(false);
  const [measureGen, setMeasureGen] = useState(0);
  const known = useRef<{ area: HTMLElement; bw: number; bh: number; w: number; h: number } | null>(null);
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
    let raf = 0, repaintRaf = 0, repaintTargets: HTMLElement[] = [];
    let cancelRepaint: (() => void) | null = null;
    let size = known.current?.area === area ? known.current : null;
    let lastWidth = size?.w ?? area.clientWidth;
    let widthChanged = false;
    let idle: ReturnType<typeof setTimeout> | undefined;
    const getList = () => area.querySelector<HTMLElement>(".chat-messages");
    const clearRepaint = () => {
      cancelRepaint?.();
      cancelAnimationFrame(repaintRaf);
      repaintRaf = 0;
      for (const b of repaintTargets) if (b.isConnected) b.style.willChange = "";
      repaintTargets = [];
    };
    const scheduleRepaint = () => {
      clearRepaint();
      // Run post-paint after `data-width-settling` clears so `.chat-text`
      // `offsetHeight` reads never unlock skipped off-screen `content-visibility`
      // slots during Phase 1 or force a synchronous layout.
      cancelRepaint = afterNextPaint(() => {
        cancelRepaint = null;
        if (!area.isConnected || viewportMoving() || area.hasAttribute(WIDTH_SETTLING_ATTR)) return;
        const list = getList();
        if (!list || list.scrollHeight <= 4000) return;
        const tall = [...list.querySelectorAll<HTMLElement>(".chat-text")].filter((b) => b.offsetHeight > 4000);
        if (!tall.length) return;
        for (const b of (repaintTargets = tall)) b.style.willChange = "transform";
        repaintRaf = requestAnimationFrame(() => {
          repaintRaf = requestAnimationFrame(() => { repaintRaf = 0; clearRepaint(); });
        });
      });
    };
    const beginSettling = () => {
      clearRepaint();
      if (!area.hasAttribute(WIDTH_SETTLING_ATTR)) area.setAttribute(WIDTH_SETTLING_ATTR, "");
    };
    const syncView = (snap?: { h: number; top: number; sh: number }) => {
      if (!chatKey) return;
      const h = snap?.h ?? size?.h ?? area.clientHeight;
      if (h <= 0) return;
      const was = viewRef.current;
      const top = snap ? snap.top : area.scrollTop;
      const end = (snap ? snap.sh : area.scrollHeight) - h;
      const heights = heightsFor(chatKey);
      const moved = Math.abs(top - Math.min(topOfPlace(nodesRef.current, heights, was.place) ?? end, end));
      const inUse = rowsInUse(area);
      if (was.key === chatKey && moved < FOLLOW_SLACK_PX && Math.abs(h - was.h) < FOLLOW_SLACK_PX
        && was.inUse.length === inUse.length && was.inUse.every((id, i) => id === inUse[i])) return;
      const next: MeasuredView = {
        key: chatKey, h, inUse,
        place: end - top <= AT_LATEST_PX ? null : placeAt(nodesRef.current, heights, top),
        overscan: Math.min(MAX_OVERSCAN_PX, Math.max(OVERSCAN_PX, moved * 3)),
      };
      if (moved > was.overscan) {
        viewRef.current = { ...next, overscan: OVERSCAN_PX };
        flushSync(() => setView(viewRef.current));
        startTransition(() => setView((s) => (s.place === next.place && s.key === next.key ? next : s)));
        return;
      }
      viewRef.current = next;
      setView(next);
    };
    const wr = (p: Plan) => {
      if (p.w) size = known.current = { area, bw: p.w, bh: p.h, w: (lastWidth = p.w), h: p.h };
      scheduleRepaint();
    };
    const cm = (p: Plan) => {
      const top = p.d ? Math.max(0, Math.min(Math.max(0, p.sh - p.h), p.t + p.d)) : p.t;
      syncView({ h: p.h, top, sh: p.sh });
      if (chatKey && p.w && noteChatWidth(chatKey, p.w)) setMeasureGen((n) => n + 1);
    };
    const job: PaneJob = () => {
      if (!area.isConnected) return null;
      const s = area.hasAttribute(WIDTH_SETTLING_ATTR), c = widthChanged;
      widthChanged = false;
      if (!s && !c) return null;
      const list = getList(), t = area.scrollTop, sh = area.scrollHeight, h = area.clientHeight;
      const w = c ? area.clientWidth : (size?.w ?? lastWidth);
      const a = s && list && sh - t - h >= 2 ? findVisibleAnchor(list, area.getBoundingClientRect().top) : null;
      return { el: area, s, c, w, h, t, sh, a, d: 0, wr, cm };
    };
    const schedule = () => { if (!raf) raf = requestAnimationFrame(() => { raf = 0; syncView(); }); };
    if (size && chatKey && size.w && noteChatWidth(chatKey, size.w)) setMeasureGen((n) => n + 1);
    const onScroll = (event: Event) => {
      if (event.isTrusted) {
        if (viewportMoving()) return;
        schedule();
      } else {
        syncView();
      }
      clearTimeout(idle);
      idle = setTimeout(() => setView((p) => (p.overscan === OVERSCAN_PX ? p : { ...p, overscan: OVERSCAN_PX })), 180);
    };
    area.addEventListener("scroll", onScroll, { passive: true });
    const offRowsInUse = watchRowsInUse(area, schedule);
    const ro = new ResizeObserver((entries) => {
      const box = entries.findLast((e) => e.target === area)?.contentRect;
      if (box && !box.width && !box.height) return;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      if (viewportMoving()) {
        beginSettling();
        if (box && box.width && box.width !== lastWidth) { lastWidth = box.width; widthChanged = true; }
        return;
      }
      if (!box || (size && size.bw === box.width && size.bh === box.height)) { syncView(); return; }
      const w = area.clientWidth;
      size = known.current = { area, bw: box.width, bh: box.height, w, h: area.clientHeight };
      if (w && w !== lastWidth) {
        lastWidth = w;
        widthChanged = true;
        beginSettling();
        toggleSettle(job, true);
      } else if (!pendingSettle.has(job) && chatKey && w && noteChatWidth(chatKey, w)) {
        setMeasureGen((n) => n + 1);
      }
      syncView();
    });
    ro.observe(area);
    const column = getList();
    if (column) ro.observe(column);
    const offMotion = onViewportMotionChange(() => {
      if (viewportMoving()) { toggleSettle(job, false); beginSettling(); }
      else if ((!settleTimer || !pendingSettle.has(job)) && area.hasAttribute(WIDTH_SETTLING_ATTR)) toggleSettle(job, true);
    });
    if (viewportMoving()) beginSettling();
    return () => {
      offMotion();
      offRowsInUse();
      toggleSettle(job, false);
      area.removeAttribute(WIDTH_SETTLING_ATTR);
      area.removeEventListener("scroll", onScroll);
      ro.disconnect();
      cancelAnimationFrame(raf);
      clearRepaint();
      clearTimeout(idle);
    };
  }, [chatKey, paintRows, areaRef]);
  return { view, measureGen, notifyMeasured };
}
