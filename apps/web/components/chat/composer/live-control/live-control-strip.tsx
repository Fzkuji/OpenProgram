"use client";

import { Pause, Play, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { useLiveControlStore } from "@/lib/live-control/live-control-store";

import styles from "./live-control-strip.module.css";

function latestSummary(
  starting: boolean,
  paused: boolean,
  spoken: string | undefined,
  lastStep: string | undefined,
  state: string | undefined,
  text: (en: string, zh: string) => string,
): string {
  if (starting) return text("Connecting…", "正在连接…");
  if (paused) return text("Hands off desktop until resumed", "已松手让位，不触碰桌面");
  if (spoken && spoken.trim()) return spoken.trim();
  if (lastStep && lastStep.trim()) return lastStep.trim();
  if (state === "thinking") return text("Looking at screen…", "正在观察屏幕…");
  if (state === "working") return text("Working on desktop…", "正在操作桌面…");
  if (state === "confirming") return text("Waiting for confirmation", "等待确认敏感操作");
  return text("Listening — speak or type anytime", "随时说话或打字，可随时打断");
}

/**
 * Skydive-minimal 38px header strip docked inside the top of `.inputWrapper`.
 * No mode switches, no telemetry clutter, no second floating window.
 */
export function LiveControlStrip() {
  const { text } = useTranslation();
  const active = useLiveControlStore((s) => s.active);
  const starting = useLiveControlStore((s) => s.starting);
  const snapshot = useLiveControlStore((s) => s.snapshot);
  const pause = useLiveControlStore((s) => s.pause);
  const resume = useLiveControlStore((s) => s.resume);
  const stop = useLiveControlStore((s) => s.stop);

  const paused = snapshot?.state === "paused";
  const targetApp = snapshot?.target_app?.trim() || "";
  const lastStepObj = snapshot?.steps && snapshot.steps.length > 0
    ? snapshot.steps[snapshot.steps.length - 1]
    : undefined;
  const summary = latestSummary(
    starting,
    paused,
    snapshot?.spoken,
    lastStepObj?.spoken || lastStepObj?.command,
    snapshot?.state,
    text,
  );

  return (
    <MotionDrawer open={active} slidePx={4}>
      <div className={styles.strip} data-live-control-strip="">
        <span className={styles.dot} data-paused={paused ? "true" : "false"} aria-hidden="true" />
        <div className={styles.status}>
          <span className={styles.title}>
            <MorphLabel
              text={paused ? text("Paused", "已暂停") : text("Live Control", "实时控制中")}
            />
          </span>
          {targetApp ? <span className={styles.app}>· {targetApp}</span> : null}
          <span className={styles.step}>{summary}</span>
        </div>
        {!paused && !starting ? (
          <span className={styles.hint}>
            {text("Move mouse or press Esc to take over", "动鼠标或按 Esc 接管")}
          </span>
        ) : null}
        <div className={styles.actions}>
          {snapshot ? (
            paused ? (
              <Button
                type="button"
                variant="default"
                size="xs"
                onClick={() => void resume()}
                aria-label={text("Resume live control", "继续实时控制")}
              >
                <Play />
                <span>{text("Resume", "继续")}</span>
              </Button>
            ) : (
              <Button
                type="button"
                variant="ghost"
                size="xs"
                onClick={() => void pause()}
                aria-label={text("Pause live control", "暂停实时控制")}
              >
                <Pause />
                <span>{text("Pause", "暂停")}</span>
              </Button>
            )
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
    </MotionDrawer>
  );
}
