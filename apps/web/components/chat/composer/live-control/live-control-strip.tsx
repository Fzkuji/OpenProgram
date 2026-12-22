"use client";

import { ChevronDown, Eraser, GripVertical, Pause, Play, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { HoverTip } from "@/components/ui/tooltip";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuCheck } from "@/components/ui/menu/menu-check";
import { CHECK_SLOT_PAD, itemCls, MENU_ITEM_STATES, MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import { useLiveControlStore } from "@/lib/live-control/live-control-store";
import { cn } from "@/lib/utils";

import styles from "./live-control-strip.module.css";

function shortModelName(modelId: string | null | undefined): string {
  const raw = (modelId || "").trim();
  if (!raw) return "";
  const parts = raw.split("/");
  return parts[parts.length - 1] || raw;
}

function latestSummary(opts: {
  starting: boolean;
  paused: boolean;
  micOn: boolean;
  speaking: boolean;
  transcribing: boolean;
  lastTranscript?: string;
  spoken?: string;
  lastStep?: string;
  state?: string;
  error?: string | null;
  text: (en: string, zh: string) => string;
}): string {
  const { starting, paused, micOn, speaking, transcribing, lastTranscript, spoken, lastStep, state, error, text } = opts;
  if (starting) return text("Connecting…", "正在连接…");
  if (paused) return text("Paused — hands off desktop", "已松手让位，不触碰桌面");
  if (error && error.trim()) return text("Action failed — see details above", "执行出错，请看上方提示");
  if (transcribing) return text("Transcribing speech…", "正在转写语音…");
  if (state === "thinking") {
    return lastTranscript?.trim()
      ? text(`“${lastTranscript.trim()}” · Looking at screen…`, `“${lastTranscript.trim()}” · 正在观察屏幕…`)
      : text("Looking at screen…", "正在观察屏幕…");
  }
  if (state === "working") return lastStep?.trim() || text("Working on desktop…", "正在操作桌面…");
  if (state === "confirming") return text("Waiting for confirmation", "等待确认敏感操作");
  if (micOn && speaking) return text("Hearing you…", "正在听你说话…");
  if (spoken && spoken.trim()) return spoken.trim();
  if (lastStep && lastStep.trim()) return lastStep.trim();
  if (lastTranscript && lastTranscript.trim()) return text(`Heard: “${lastTranscript.trim()}”`, `已识别：“${lastTranscript.trim()}”`);
  if (micOn) return text("Listening…", "正在聆听…");
  return text("Ready — click mic or type", "已就绪，点麦克风或输入指令");
}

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
  const plannerModels = useLiveControlStore((s) => s.plannerModels);
  const micOn = useLiveControlStore((s) => s.micOn);
  const speaking = useLiveControlStore((s) => s.speaking);
  const transcribing = useLiveControlStore((s) => s.transcribing);
  const lastTranscript = useLiveControlStore((s) => s.lastTranscript);
  const setPlannerModel = useLiveControlStore((s) => s.setPlannerModel);
  const clearOverlay = useLiveControlStore((s) => s.clearOverlay);
  const pause = useLiveControlStore((s) => s.pause);
  const resume = useLiveControlStore((s) => s.resume);
  const stop = useLiveControlStore((s) => s.stop);

  const paused = snapshot?.state === "paused";
  const targetApp = snapshot?.target_app?.trim() || "";
  const activePlannerId = snapshot?.planner_model || "";
  const modelLabel = shortModelName(snapshot?.realtime_model || activePlannerId);
  const hasOverlayItems = Boolean(snapshot?.annotations && snapshot.annotations.length > 0);
  const lastStepObj = snapshot?.steps && snapshot.steps.length > 0
    ? snapshot.steps[snapshot.steps.length - 1]
    : undefined;
  const summary = latestSummary({
    starting,
    paused,
    micOn,
    speaking,
    transcribing,
    lastTranscript,
    spoken: snapshot?.spoken,
    lastStep: lastStepObj?.spoken || lastStepObj?.command,
    state: snapshot?.state,
    error: snapshot?.error,
    text,
  });

  const metaTag = targetApp || modelLabel;
  const busy =
    !paused &&
    (starting || micOn || transcribing || snapshot?.state === "thinking" || snapshot?.state === "working");

  const stripBody = (
    <div className={styles.strip} data-live-control-strip="" data-floating={floatingSurface ? "true" : undefined}>
      {floatingSurface ? (
        <HoverTip label={text("Drag to move", "按住拖动位置")}>
          <span
            className={styles.dragGrip}
            aria-hidden="true"
          >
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
        {!snapshot?.realtime_model && plannerModels.length > 1 && modelLabel ? (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                className={styles.modelTrigger}
                title={text("Switch Live Control model", "切换 Live Control 视觉模型")}
              >
                <span>· {modelLabel}</span>
                <ChevronDown size={12} aria-hidden="true" />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              side="top"
              align="start"
              sideOffset={8}
              className={cn(MENU_PANEL, "z-[220] max-h-[260px] min-w-[220px]")}
            >
              {plannerModels.map((opt) => {
                const selected = opt.id === activePlannerId;
                return (
                  <DropdownMenuItem
                    key={opt.id}
                    className={cn(itemCls(selected), MENU_ITEM_STATES)}
                    onSelect={() => void setPlannerModel(opt.id)}
                  >
                    <span className="min-w-0 flex-1 truncate">{opt.name || shortModelName(opt.id)}</span>
                    <span className="text-fs-2xs text-text-muted shrink-0">{opt.provider || ""}</span>
                    {selected ? <MenuCheck /> : <span className={CHECK_SLOT_PAD} />}
                  </DropdownMenuItem>
                );
              })}
            </DropdownMenuContent>
          </DropdownMenu>
        ) : metaTag ? (
          <span className={styles.app}>· {metaTag}</span>
        ) : null}
        <span className={styles.step}>{summary}</span>
      </div>
      {!paused && !starting && (snapshot?.state === "working" || snapshot?.state === "thinking") ? (
        <span className="mr-0.5 hidden shrink-0 text-fs-xs leading-[18px] text-text-muted min-[681px]:inline">
          {text("Move mouse or Esc to take over", "动鼠标或按 Esc 接管")}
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
    </MotionDrawer>
  );
}
