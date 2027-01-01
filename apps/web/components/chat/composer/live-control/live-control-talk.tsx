"use client";

/** The transcript and current action expand above the editable text row while listening. */
import { memo, useLayoutEffect, useMemo, useRef } from "react";

import { DISCLOSURE_EASING, MotionDrawer, prefersReducedMotion } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { isLiveControlTalking, useLiveControlStore } from "@/lib/live-control/live-control-store";
import { liveControlTalk, type LiveControlLine } from "@/lib/live-control/live-control-talk";

import { STRIP_ROOM, VoiceStrip } from "../voice/voice-controls";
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
    // Batch all layout reads before mutating view.scrollTop so no write-then-read
    // forced layout occurs when new transcript lines arrive.
    const listHeight = list.offsetHeight;
    const targetScrollTop = followRef.current ? view.scrollHeight : null;
    const moved = followRef.current && before?.node.isConnected
      ? listHeight - before.node.offsetTop - before.fromEnd
      : 0;
    lastRef.current = node && { node, fromEnd: listHeight - node.offsetTop };
    if (targetScrollTop === null) return;
    view.scrollTop = targetScrollTop;
    if (moved <= 0 || prefersReducedMotion() || typeof list.animate !== "function") return;
    // Added to a glide still under way, so that neither starts with a jump.
    list.animate(
      [{ transform: `translateY(${moved}px)` }, { transform: "translateY(0)" }],
      { duration: MOVE_MS, easing: DISCLOSURE_EASING, composite: "add" },
    );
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

function LiveMeter() {
  const levels = useLiveControlStore((s) => s.levels);
  const micOn = useLiveControlStore((s) => s.micOn);
  return micOn ? <div className={STRIP_ROOM}><VoiceStrip levels={levels} state="recording" /></div> : null;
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
      <div className="flex shrink-0 items-center gap-2">
        <div className={styles.doing} data-problem={status.problem ? "" : undefined} data-live-control-doing="">
          <LiveControlStatusLine status={status} />
        </div>
        <LiveMeter />
      </div>
    </>
  );
}, (_, next) => !next.shown);

export function LiveControlTalk() {
  const { text } = useTranslation();
  const shown = useLiveControlStore(isLiveControlTalking);
  const returning = useLiveControlStore((s) => s.returningDetails);
  const snapshot = useLiveControlStore((s) => s.snapshot);
  const status = useLiveControlStatus();
  // The meter and the state of the microphone redraw this many times a second; the lines only change with what is said.
  const { lines } = useMemo(() => liveControlTalk(snapshot?.talk), [snapshot]);

  return (
    <div data-shown={shown ? "" : undefined} data-live-control-talk="" inert={!shown}>
      <MotionDrawer open={shown || returning === "talk"} paused={returning !== null} openMs={220} closeMs={160}>
        <div className="flex h-[120px] flex-col px-[14px]">
          <TalkBody shown={shown} lines={lines} hint={text("Say what you want done", "说出你要做的事")} status={status} />
        </div>
      </MotionDrawer>
    </div>
  );
}
