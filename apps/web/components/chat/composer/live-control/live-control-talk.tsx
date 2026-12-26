"use client";

/**
 * What the user and Live Control say, in place of the input box while the microphone of the floating bar is on.
 * The newest line stands at the bottom and the older ones move up, as the words of a song do;
 * one line below them says what is being done.
 */
import { memo, useLayoutEffect, useMemo, useRef } from "react";

import { DISCLOSURE_EASING, MotionDrawer, prefersReducedMotion } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { isLiveControlTalking, useLiveControlStore } from "@/lib/live-control/live-control-store";
import { liveControlTalk, type LiveControlLine } from "@/lib/live-control/live-control-talk";

import styles from "./live-control-talk.module.css";
import { LiveControlStatusLine, useLiveControlStatus, type LiveControlStatus } from "./live-control-status";

const MOVE_MS = 280;
/** This near the end counts as the end. */
const END_PX = 4;

function Lines({ lines, hint }: { lines: LiveControlLine[]; hint: string }) {
  const viewRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const followRef = useRef(true);
  const lastRef = useRef<{ node: HTMLElement; fromEnd: number } | null>(null);

  useLayoutEffect(() => {
    // layout-read: a line that was the last one glides from where it stood to where the text after it puts it,
    // so the place of one line is read, and only when a snapshot came.
    const view = viewRef.current;
    const list = listRef.current;
    if (!view || !list) return;
    const before = lastRef.current;
    const node = list.lastElementChild as HTMLElement | null;
    lastRef.current = node && { node, fromEnd: list.offsetHeight - node.offsetTop };
    if (!followRef.current) return;
    view.scrollTop = view.scrollHeight;
    if (!before?.node.isConnected || prefersReducedMotion() || typeof list.animate !== "function") return;
    const moved = list.offsetHeight - before.node.offsetTop - before.fromEnd;
    // Added to a glide still under way, so that neither starts with a jump.
    if (moved > 0) {
      list.animate(
        [{ transform: `translateY(${moved}px)` }, { transform: "translateY(0)" }],
        { duration: MOVE_MS, easing: DISCLOSURE_EASING, composite: "add" },
      );
    }
  }, [lines]);

  return (
    <div
      ref={viewRef}
      className={styles.view}
      onWheel={(event) => { if (event.deltaY < 0) followRef.current = false; }}
      onScroll={({ currentTarget: view }) => {
        if (view.scrollHeight - view.scrollTop - view.clientHeight <= END_PX) followRef.current = true;
      }}
    >
      {lines.length ? (
        <div ref={listRef} className="relative mt-auto flex flex-none flex-col gap-1.5 pt-6" role="log">
          {lines.map((line) => (
            <p key={line.id} className={styles.line} data-role={line.role}>{line.text}</p>
          ))}
        </div>
      ) : <p className={styles.hint}>{hint}</p>}
    </div>
  );
}

// While it fades it keeps what it showed, though the session is over.
const TalkBody = memo(function TalkBody({ lines, hint, status }: {
  shown: boolean;
  lines: LiveControlLine[];
  hint: string;
  status: LiveControlStatus;
}) {
  return (
    <>
      <Lines lines={lines} hint={hint} />
      <div className={styles.doing} data-problem={status.problem ? "" : undefined} data-live-control-doing="">
        <LiveControlStatusLine status={status} />
      </div>
    </>
  );
}, (_, next) => !next.shown);

export function LiveControlTalk() {
  const { text } = useTranslation();
  const shown = useLiveControlStore(isLiveControlTalking);
  const snapshot = useLiveControlStore((s) => s.snapshot);
  const status = useLiveControlStatus();
  // The meter and the state of the microphone redraw this many times a second; the lines only change with what is said.
  const { lines } = useMemo(() => liveControlTalk(snapshot?.talk), [snapshot]);

  return (
    <>
      <MotionDrawer open={shown} openMs={220} closeMs={160}>
        <div className="h-[88px]" />
      </MotionDrawer>
      <div className={styles.talk} data-shown={shown ? "" : undefined} data-live-control-talk="" inert={!shown}>
        <TalkBody shown={shown} lines={lines} hint={text("Say what you want done", "说出你要做的事")} status={status} />
      </div>
    </>
  );
}
