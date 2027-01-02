"use client";

/** One page per level-1 click: the top line, the head, and one track that
 *  holds the words on the left and the same rows against time on the right.
 *  Width changes write CSS variables on the element; React hears about them
 *  only when the Timeline button appears or disappears. */
import { useCallback, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { onViewportMotionSettle, viewportMoving } from "@/lib/tabs/canvas/rail-motion";
import type { ActivityPageFrameProps, ActivityPageTarget, ActivityPanelContext, Translate } from "./activity-page-types";
import { computeActivityGeometry } from "./activity-page-geometry";
import { GAP, LINE, ActivityCell, ActivityDetail, ActivityNote, ActivityPanelReact, ActivityRowStoreReact, createActivityRowStore, useActivityPanel } from "./activity-page-row";
import { useActivityPageKeys } from "./use-activity-page-keys";
import { observeSwipe } from "../sideways";
import { AgentPage } from "./agent-page";
import { ProgramPage } from "./program-page";
import { CommandPage } from "./command-page";
import { ScheduledTaskPage } from "./scheduled-task-page";
import { TaskRunsPage } from "./task-runs-page";
import { OpenWorkPage } from "./open-work-page";
import styles from "./activity-page.module.css";

const motion = (): ScrollBehavior => typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";

export function ActivityPageFrame({ kind, title, backLabel, status, tone, headExtra, axis, children }: ActivityPageFrameProps) {
  const context = useActivityPanel();
  const { text } = context;
  const [store] = useState(createActivityRowStore);
  const root = useRef<HTMLDivElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const back = useRef<HTMLButtonElement>(null);
  const [timeline, setTimeline] = useState({ shown: false, atEnd: false });
  const hasAxis = axis !== null;
  const shownTone = tone === "muted" || tone === "ok" ? undefined : tone;

  const syncTimeline = useCallback(() => {
    const list = scroller.current;
    if (!list) return;
    const max = list.scrollWidth - list.clientWidth;
    const shown = max >= 48;
    const atEnd = list.scrollLeft > max / 2;
    setTimeline(previous => previous.shown === shown && previous.atEnd === atEnd ? previous : { shown, atEnd });
  }, []);

  useLayoutEffect(() => {
    const element = root.current;
    if (!element) return;
    let dirtyTimeline = false;
    let rafId = 0;
    const scheduleSync = () => {
      if (rafId) return;
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        syncTimeline();
      });
    };
    const apply = (measuredWidth?: number) => {
      const width = measuredWidth ?? element.clientWidth;
      if (width <= 0) return;
      const computed = computeActivityGeometry(width);
      const both = hasAxis && computed.both;
      const nextBoth = both ? "1" : "0";
      if (element.dataset.both !== nextBoth) element.dataset.both = nextBoth;
      const shown = hasAxis && !both && computed.track - computed.V >= 48;
      if (!shown) {
        dirtyTimeline = false;
        setTimeline(previous => !previous.shown && !previous.atEnd ? previous : { shown: false, atEnd: false });
        return;
      }
      if (viewportMoving()) {
        dirtyTimeline = true;
        setTimeline(previous => previous.shown === shown ? previous : { shown, atEnd: previous.atEnd });
        return;
      }
      dirtyTimeline = false;
      scheduleSync();
    };
    apply();
    const observer = typeof ResizeObserver === "undefined"
      ? null
      : new ResizeObserver((entries) => {
          // .root has box-sizing: border-box and 0 8px padding; borderBoxSize
          // reports the full card width matching clientWidth (unlike contentRect
          // which already subtracts 16px).
          const borderBox = entries[0]?.borderBoxSize?.[0];
          const width = typeof borderBox?.inlineSize === "number" && borderBox.inlineSize > 0
            ? borderBox.inlineSize
            : entries[0]?.contentRect?.width;
          apply(typeof width === "number" && width > 0 ? width : undefined);
        });
    observer?.observe(element, { box: "border-box" });
    const offSettle = onViewportMotionSettle(() => {
      if (!dirtyTimeline) return;
      dirtyTimeline = false;
      syncTimeline();
    });
    return () => {
      observer?.disconnect();
      offSettle();
      if (rafId) cancelAnimationFrame(rafId);
    };
  }, [hasAxis, syncTimeline]);

  useLayoutEffect(() => { back.current?.focus({ preventScroll: true }); }, []);
  useActivityPageKeys(root, scroller, context.close);
  // A swipe towards the overview drags the page aside once the track is at its left end.
  const pull = context.pull;
  useLayoutEffect(() => {
    const list = scroller.current;
    if (!list || !pull) return;
    return observeSwipe(list, {
      begin: direction => direction < 0 && list.scrollLeft < 1,
      move: moved => pull.move(Math.max(0, -moved)),
      end: (moved, speed) => pull.end(Math.max(0, -moved), -speed),
    }, false);
  }, [pull]);

  const flip = () => {
    const list = scroller.current;
    if (!list) return;
    const max = list.scrollWidth - list.clientWidth;
    list.scrollTo({ left: list.scrollLeft > max / 2 ? 0 : max, behavior: motion() });
  };
  const glyph = typeof kind === "string" ? null : kind;
  const trackStyle = axis ? { "--axis-divisions": String(axis.divisions) } as CSSProperties : undefined;

  return <ActivityRowStoreReact.Provider value={store}>
      <div ref={root} className={`${styles.root} ${styles.fade}`} data-timeline={hasAxis ? "1" : "0"} data-both="0">
        <div className={backLabel ? styles.named : "flex h-9 flex-none items-center justify-between px-2"}>
          <Button ref={back} type="button" variant="ghost" className={styles.bk} onClick={context.close}
            aria-label={backLabel ? `${text("Back to Activity", "返回运行记录")}: ${backLabel}` : undefined}>
            <ChevronLeft size={14} strokeWidth={1.8} aria-hidden="true" />{backLabel ? <span className={styles.bkName}>{backLabel}</span> : text("Activity", "运行记录")}
          </Button>
          {hasAxis && timeline.shown ? <Button type="button" variant="ghost" className={styles.tl} onClick={flip}>
            {timeline.atEnd ? <><ChevronLeft size={14} strokeWidth={1.8} aria-hidden="true" />{text("List", "列表")}</> : <>{text("Timeline", "时间线")}<ChevronRight size={14} strokeWidth={1.8} aria-hidden="true" /></>}
          </Button> : null}
        </div>
        <div ref={scroller} className={styles.sc} data-scrollbar="none" onScroll={syncTimeline}>
          <div className={styles.track} style={trackStyle}>
            {title != null ? <div className={`${styles.ln} ${LINE} ${styles.nor}`}>
              <div className={`${styles.lc} ${styles.snap}`}>
                <ActivityCell glyph={glyph} title={title} status={status} tone={shownTone} extra={headExtra} />
              </div>
              <span className={`${styles.gp} ${GAP}`} />
              <div className={`${styles.rc} ${styles.snap}`}></div>
            </div> : null}
            {context.actionError ? <div role="alert"><ActivityDetail><ActivityNote tone="err">{context.actionError}</ActivityNote></ActivityDetail></div> : null}
            {children}
          </div>
        </div>
      </div>
  </ActivityRowStoreReact.Provider>;
}

/** The item behind a page has gone; the page stays until the reader leaves.
 *  An element, not a component: the frame already on screen must stay the same
 *  instance, because a new frame takes the focus and a poll must not. */
export function activityGoneFrame(text: Translate) {
  return <ActivityPageFrame kind={null} title={text("No longer here", "已不在这里")} axis={null}>{null}</ActivityPageFrame>;
}

function PageForTarget({ target, context }: { target: ActivityPageTarget; context: ActivityPanelContext }) {
  switch (target.kind) {
    case "agent": return <AgentPage target={target} context={context} />;
    case "program": return <ProgramPage target={target} context={context} />;
    case "command": return <CommandPage target={target} context={context} />;
    case "routine": return <ScheduledTaskPage target={target} context={context} />;
    case "task": return <TaskRunsPage target={target} context={context} />;
    case "work": return <OpenWorkPage target={target} context={context} />;
  }
}

export function ActivityPage({ target, context }: { target: ActivityPageTarget; context: ActivityPanelContext }) {
  return <ActivityPanelReact.Provider value={context}>
    <PageForTarget target={target} context={context} />
  </ActivityPanelReact.Provider>;
}
