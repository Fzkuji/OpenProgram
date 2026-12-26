"use client";

import { useState } from "react";
import { Eraser, GripVertical, MousePointer2, Pause, Play, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { HoverTip } from "@/components/ui/tooltip";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { liveControlJobRuns } from "@/lib/live-control/live-control-application";
import { isLiveControlTalking, useLiveControlStore } from "@/lib/live-control/live-control-store";

import styles from "./live-control-strip.module.css";
import { LiveControlStatusLine, useLiveControlStatus } from "./live-control-status";

/**
 * Skydive-minimal 38px header strip docked inside the top of `.inputWrapper`.
 * Reports honest real mic/planner/model state (never fakes "Listening" while
 * mic is off) and exposes the drag grip when floating over the desktop.
 */
export function LiveControlStrip() {
  const { text } = useTranslation();
  const active = useLiveControlStore((s) => s.active);
  const starting = useLiveControlStore((s) => s.starting);
  const floatingSurface = useLiveControlStore((s) => s.floatingSurface);
  const floatingRemote = useLiveControlStore((s) => s.floatingRemote);
  const floatingRevealed = useLiveControlStore((s) => s.floatingRevealed);
  const snapshot = useLiveControlStore((s) => s.snapshot);
  const micOn = useLiveControlStore((s) => s.micOn);
  const micConnecting = useLiveControlStore((s) => s.micConnecting);
  const sending = useLiveControlStore((s) => s.sending);
  const transcribing = useLiveControlStore((s) => s.transcribing);
  const clearOverlay = useLiveControlStore((s) => s.clearOverlay);
  const pause = useLiveControlStore((s) => s.pause);
  const resume = useLiveControlStore((s) => s.resume);
  const stop = useLiveControlStore((s) => s.stop);
  const leaveRealPointer = useLiveControlStore((s) => s.leaveRealPointer);
  const talking = useLiveControlStore(isLiveControlTalking);
  const status = useLiveControlStatus();
  // It keeps its text while it folds away.
  const problem = status.problem && !talking ? status : null;
  const [lastProblem, setLastProblem] = useState(problem);
  if (problem && problem !== lastProblem) setLastProblem(problem);

  const paused = snapshot?.state === "paused";
  const targetApp = snapshot?.target_app?.trim() || "";
  // The model picked under the input box does the work. Where it cannot, the user reads which one does.
  const standIn = snapshot?.job?.stand_in;
  const hasOverlayItems = Boolean(snapshot?.annotations && snapshot.annotations.length > 0);
  const aside = standIn ? text(`Using ${standIn}`, `换用 ${standIn}`) : targetApp;
  const working = !paused && !starting
    && (liveControlJobRuns(snapshot?.job) || snapshot?.state === "working");
  const busy =
    !paused &&
    (working || starting || sending || micConnecting || micOn || transcribing || snapshot?.state === "connecting");

  const stripBody = (
    <div className={styles.strip} data-live-control-strip="" data-floating={floatingSurface ? "true" : undefined}>
      {floatingSurface ? (
        <HoverTip label={text("Drag to move", "按住拖动位置")}>
          <span className={styles.dragGrip} aria-hidden="true">
            <GripVertical size={14} />
          </span>
        </HoverTip>
      ) : null}
      <span
        className={styles.dot}
        data-paused={paused ? "true" : "false"}
        data-busy={busy ? "true" : "false"}
        aria-hidden="true"
      />
      <div className={styles.status}>
        <span className={styles.title}>
          <MorphLabel
            text={paused ? text("Paused", "已暂停") : text("Live Control", "实时控制")}
          />
        </span>
        {aside ? <span className={styles.app}>· {aside}</span> : null}
        {/* The conversation below has it in its last line. */}
        {talking || problem ? null : <LiveControlStatusLine status={status} className={styles.step} />}
      </div>
      {working ? (
        <span className="mr-0.5 hidden shrink-0 text-fs-xs leading-[18px] text-text-muted min-[681px]:inline">
          {snapshot?.mode === "drive"
            ? text("It waits while you use the mouse. Press Esc twice to stop", "你用鼠标时它会等待，连按两次 Esc 停止")
            : text("Press Esc twice to stop", "连按两次 Esc 停止")}
        </span>
      ) : null}
      <div className="flex shrink-0 items-center gap-1">
        {hasOverlayItems ? (
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => void clearOverlay()}
            title={text("Clear screen drawings", "清除屏幕画布")}
            aria-label={text("Clear screen drawings", "清除屏幕画布")}
          >
            <Eraser />
            <span>{text("Clear", "清屏")}</span>
          </Button>
        ) : null}
        {snapshot?.mode === "drive" ? (
          <Button type="button" variant="ghost" size="xs" onClick={() => void leaveRealPointer()}>
            <MousePointer2 aria-hidden="true" />
            <span>{text("Take back mouse", "收回鼠标")}</span>
          </Button>
        ) : null}
        {snapshot ? (
          <Button
            type="button"
            variant={paused ? "default" : "ghost"}
            size="xs"
            onClick={() => void (paused ? resume() : pause())}
            aria-label={paused ? text("Resume live control", "继续实时控制") : text("Pause live control", "暂停实时控制")}
          >
            {paused ? <Play /> : <Pause />}
            <MorphLabel text={paused ? text("Resume", "继续") : text("Pause", "暂停")} />
          </Button>
        ) : null}
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          onClick={() => void stop()}
          title={text("Stop Live Control", "结束实时控制")}
          aria-label={text("Stop Live Control", "结束实时控制")}
        >
          <X />
        </Button>
      </div>
    </div>
  );

  // On the main window while handing off to the floating window (`floatingRemote`),
  // keep the strip closed so the main Composer stays 100% motionless at 1:1 height.
  // On the floating surface, wait for `floatingRevealed` so the strip expands
  // smoothly into pre-allocated transparent headroom (0 window resizes) after
  // overlaying the main Composer, and collapses smoothly during the glide back.
  const stripOpen = floatingSurface
    ? (active && floatingRevealed)
    : (active && !floatingRemote);

  return (
    <MotionDrawer
      open={stripOpen}
      slidePx={4}
      openMs={floatingSurface ? 220 : undefined}
      closeMs={floatingSurface ? 160 : undefined}
      fadeOutMs={floatingSurface ? 120 : undefined}
    >
      {stripBody}
      <MotionDrawer open={problem !== null} slidePx={4}>
        {lastProblem ? <div role="alert"><LiveControlStatusLine status={lastProblem} className={styles.problem} /></div> : null}
      </MotionDrawer>
    </MotionDrawer>
  );
}
