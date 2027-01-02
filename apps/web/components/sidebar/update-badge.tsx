"use client";

/**
 * Compact update icon button inside the sidebar footer (UserMenuFooter) plus a
 * structured Popover card covering every desktop self-update state: available,
 * checking, downloading, reconnecting, verifying, ready, busy (running local
 * tasks), queued for idle, applying, and error. Nothing renders for quiet
 * background updates, in the browser, or when no update is available/ready.
 */
import { useMemo, useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import type { SolarIconName } from "@/components/solar-icons/bodies";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner, Turning } from "@/components/ui/spinner";
import { useHasLocalOpenProgramWork } from "@/lib/chat/run/local-running";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useDesktopUpdateState } from "@/lib/desktop/use-desktop-update";
import { describeUpdateProgress } from "@/lib/desktop/update-progress";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";

type UpdateTone = "accent" | "progress" | "success" | "warning" | "danger";

const TRIGGER_TONE: Record<UpdateTone, string> = {
  accent:
    "text-(--theme-accent) bg-[color-mix(in_srgb,var(--theme-accent)_11%,transparent)] " +
    "hover:bg-[color-mix(in_srgb,var(--theme-accent)_19%,transparent)] " +
    "data-[state=open]:bg-[color-mix(in_srgb,var(--theme-accent)_19%,transparent)]",
  progress:
    "text-(--theme-accent) bg-[color-mix(in_srgb,var(--theme-accent)_9%,transparent)] " +
    "hover:bg-[color-mix(in_srgb,var(--theme-accent)_17%,transparent)] " +
    "data-[state=open]:bg-[color-mix(in_srgb,var(--theme-accent)_17%,transparent)]",
  success:
    "text-(--success-soft) bg-[color-mix(in_srgb,var(--success-soft)_14%,transparent)] " +
    "hover:bg-[color-mix(in_srgb,var(--success-soft)_22%,transparent)] " +
    "data-[state=open]:bg-[color-mix(in_srgb,var(--success-soft)_22%,transparent)]",
  warning:
    "text-(--warning-soft) bg-[color-mix(in_srgb,var(--warning-soft)_14%,transparent)] " +
    "hover:bg-[color-mix(in_srgb,var(--warning-soft)_22%,transparent)] " +
    "data-[state=open]:bg-[color-mix(in_srgb,var(--warning-soft)_22%,transparent)]",
  danger:
    "text-destructive bg-destructive/10 hover:bg-destructive/20 data-[state=open]:bg-destructive/20",
};

const TILE_TONE: Record<Exclude<UpdateTone, "progress">, string> = {
  accent: "text-(--theme-accent) bg-[color-mix(in_srgb,var(--theme-accent)_12%,transparent)]",
  success: "text-(--success-soft) bg-[color-mix(in_srgb,var(--success-soft)_14%,transparent)]",
  warning: "text-(--warning-soft) bg-[color-mix(in_srgb,var(--warning-soft)_14%,transparent)]",
  danger: "text-destructive bg-destructive/10",
};

const TAG_TONE: Record<"accent" | "success" | "warning", string> = {
  accent: "text-(--theme-accent) bg-[color-mix(in_srgb,var(--theme-accent)_11%,transparent)]",
  success: "text-(--success-soft) bg-[color-mix(in_srgb,var(--success-soft)_13%,transparent)]",
  warning: "text-(--warning-soft) bg-[color-mix(in_srgb,var(--warning-soft)_13%,transparent)]",
};

/** Extract the short numbered summary lines authored at the top of release notes
 *  (`.github/release-notes/vX.Y.Z.md`) for quick scanning inside the popover. */
export function parseReleaseHighlights(raw: string | null | undefined, maxItems = 3): {
  items: string[];
  extraCount: number;
} {
  if (!raw) return { items: [], extraCount: 0 };
  const numbered: string[] = [];
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) {
      if (numbered.length > 0) break;
      continue;
    }
    if (trimmed.startsWith("#")) {
      if (numbered.length > 0) break;
      continue;
    }
    const match = trimmed.match(/^\d+\.\s+(.+)$/);
    if (match) {
      const cleaned = match[1].replace(/`([^`]+)`/g, "$1").replace(/\*\*([^*]+)\*\*/g, "$1").trim();
      if (cleaned) numbered.push(cleaned);
    } else if (numbered.length > 0) {
      break;
    }
  }
  return {
    items: numbered.slice(0, maxItems),
    extraCount: Math.max(0, numbered.length - maxItems),
  };
}

const RING_RADIUS = 9.5;
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;

function ProgressRingGlyph({
  percent,
  spin,
  kind,
}: {
  percent: number | null;
  spin: boolean;
  kind: "download" | "restart";
}) {
  const dash = RING_CIRCUMFERENCE * 0.32;
  const clamped = percent !== null ? Math.max(5, Math.min(100, percent)) : 0;
  const offset = RING_CIRCUMFERENCE * (1 - clamped / 100);
  return (
    <>
      {/* glyph: 20px circular progress ring inside 30px footer update button */}
      <Turning active={spin}>
        <svg
          viewBox="0 0 24 24"
          fill="none"
          className="size-5 block overflow-visible"
          aria-hidden="true"
        >
          <circle
            cx="12"
            cy="12"
            r={RING_RADIUS}
            stroke="currentColor"
            strokeOpacity="0.2"
            strokeWidth="1.8"
          />
          {spin ? (
            <circle
              cx="12"
              cy="12"
              r={RING_RADIUS}
              stroke="currentColor"
              strokeWidth="1.9"
              strokeLinecap="round"
              strokeDasharray={`${dash.toFixed(2)} ${(RING_CIRCUMFERENCE - dash).toFixed(2)}`}
              className="-rotate-90 origin-center"
            />
          ) : percent !== null ? (
            <circle
              cx="12"
              cy="12"
              r={RING_RADIUS}
              stroke="currentColor"
              strokeWidth="1.9"
              strokeLinecap="round"
              strokeDasharray={RING_CIRCUMFERENCE.toFixed(2)}
              strokeDashoffset={offset.toFixed(2)}
              className="-rotate-90 origin-center transition-[stroke-dashoffset] duration-200 ease-out"
            />
          ) : null}
        </svg>
      </Turning>
      <span className="pointer-events-none absolute inset-0 inline-flex items-center justify-center">
        {kind === "restart" ? (
          <SolarIcon name="restart" size={12} motionPreset="none" aria-hidden="true" />
        ) : (
          /* glyph: compact 12px down-arrow centered inside the progress ring */
          <svg
            viewBox="0 0 12 12"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
            className="size-3"
            aria-hidden="true"
          >
            <path d="M6 2.5v6.2M3.4 6.4 6 9l2.6-2.6" />
          </svg>
        )}
      </span>
    </>
  );
}

function StepDot({ state }: { state: "done" | "active" | "pending" }) {
  if (state === "done") {
    return (
      /* glyph: 12px checkmark for completed update stage */
      <svg
        viewBox="0 0 12 12"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        className="size-3 shrink-0"
        aria-hidden="true"
      >
        <path d="M2.5 6.2 5 8.7 9.5 3.5" />
      </svg>
    );
  }
  return (
    <span
      className={cn(
        "size-1.5 shrink-0 rounded-full bg-current",
        state === "pending" && "opacity-45",
      )}
      aria-hidden="true"
    />
  );
}

function ReleaseHighlightsList({
  items,
  extraCount,
  version,
}: {
  items: string[];
  extraCount: number;
  version: string;
}) {
  const { text } = useTranslation();
  if (items.length === 0) return null;
  return (
    <div className="flex flex-col gap-1.5 rounded-md bg-bg-secondary px-3 py-2.5">
      <ul className="m-0 flex list-none flex-col gap-1.5 p-0">
        {items.map((line) => (
          <li
            key={line}
            className="flex items-start gap-2 text-fs-xs leading-[1.45] text-text-secondary"
          >
            <span className="mt-1.5 size-1 shrink-0 rounded-full bg-text-muted opacity-70" aria-hidden="true" />
            <span className="line-clamp-2">{line}</span>
          </li>
        ))}
      </ul>
      {extraCount > 0 && (
        <div className="pl-3 text-fs-2xs text-text-muted">
          {text(`+${extraCount} more changes in ${version}`, `另有 ${extraCount} 项更新内容`)}
        </div>
      )}
    </div>
  );
}

export function UpdateBadge() {
  const { text } = useTranslation();
  const bridge = useDesktopBridge();
  const [state] = useDesktopUpdateState();
  const [open, setOpen] = useState(false);

  // The restart starts a new local worker, which only stops local OpenProgram
  // turns (not synced external apps or remote machines). An update that only
  // brings new pages leaves what runs alone.
  const hasLocalWork = useHasLocalOpenProgramWork();
  const running = hasLocalWork && state?.restart !== "none";
  const readyVersion = state?.readyVersion;
  const found = state?.release?.status === "available" ? state.release.latestVersion : null;
  const version = readyVersion || found;
  const updates = bridge?.updates;

  const rawNotes = state?.release?.releaseNotes;
  const maxNotes = readyVersion ? 2 : 3;
  const highlights = useMemo(
    () => parseReleaseHighlights(rawNotes, maxNotes),
    [rawNotes, maxNotes],
  );

  if (!version || !updates || state?.quiet) return null;
  const install = updates.install;
  if (readyVersion && !install) return null;

  const currentVersion = state?.currentVersion || "";
  const installing = state?.status === "installing";
  const downloading = state?.status === "downloading";
  const requiresRestart = state?.requiresRestart !== false;
  const scheduledInstall = Boolean(state?.scheduledInstall);
  const progressPhase = state?.progress?.phase;
  const progressView = downloading ? describeUpdateProgress(state?.progress, text) : null;
  const installPhaseLabel = installing && state?.progress
    ? describeUpdateProgress(state.progress, text).label
    : requiresRestart
      ? text("Restarting to update…", "正在重启以更新…")
      : text("Applying update…", "正在应用更新…");
  const errorMessage = state?.status === "error" ? state.error : null;

  // Determine semantic tone, icon, and accessible label for the compact footer button.
  const triggerTone: UpdateTone = installing
    ? "progress"
    : progressView
      ? "progress"
      : errorMessage && !readyVersion
        ? "danger"
        : scheduledInstall
          ? "warning"
          : readyVersion
            ? "success"
            : "accent";

  const triggerLabel = installing
    ? installPhaseLabel
    : scheduledInstall
      ? text("Update queued until tasks finish", "已安排空闲后自动更新")
      : readyVersion
        ? text(`OpenProgram ${version} is ready`, `OpenProgram ${version} 已就绪`)
        : progressView
          ? progressView.label
          : errorMessage
            ? text(`Update to ${version} failed`, `更新至 ${version} 失败`)
            : text(`OpenProgram ${version} is available`, `OpenProgram ${version} 可以更新`);

  const tileTone: Exclude<UpdateTone, "progress"> =
    triggerTone === "progress" ? "accent" : triggerTone;

  const tileGlyph: SolarIconName = readyVersion
    ? (scheduledInstall ? "clock-circle" : "shield-check")
    : errorMessage
      ? "danger-triangle"
      : "download-minimalistic";

  const headerTitle = installing
    ? text("Applying update", "正在应用更新")
    : readyVersion
      ? (scheduledInstall
        ? text("Update queued", "已安排自动更新")
        : text("Ready to update", "更新已就绪"))
      : progressView
        ? text("Updating OpenProgram", "正在更新 OpenProgram")
        : errorMessage
          ? text("Download failed", "下载失败")
          : text("Update available", "有可用更新");

  const headerTag: { tone: "accent" | "success" | "warning"; label: string } | null =
    installing
      ? null
      : readyVersion
        ? (scheduledInstall
          ? { tone: "warning", label: text("Auto", "自动") }
          : { tone: "success", label: text("Verified", "已校验") })
        : progressView && progressView.percent !== null
          ? { tone: "accent", label: `${progressView.percent}%` }
          : null;

  // Stage states for the 3-step pipeline during downloading/checking/verifying.
  const stageCheck: "done" | "active" | "pending" =
    progressPhase === "checking" ? "active" : "done";
  const stageDownload: "done" | "active" | "pending" =
    progressPhase === "checking"
      ? "pending"
      : progressPhase === "verifying" || progressPhase === "staging_app" || progressPhase === "building"
        ? "done"
        : "active";
  const stageVerify: "done" | "active" | "pending" =
    progressPhase === "verifying" || progressPhase === "staging_app" || progressPhase === "building"
      ? "active"
      : "pending";

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-update-trigger=""
          data-tone={triggerTone}
          aria-label={triggerLabel}
          data-tip={open ? undefined : triggerLabel}
          className={cn(
            "user-menu-footer-update relative inline-flex size-(--ui-button-h) shrink-0 items-center justify-center rounded-md border-0 p-0 outline-none transition-colors duration-150 focus-visible:ring-[1.5px] focus-visible:ring-ring",
            TRIGGER_TONE[triggerTone],
          )}
        >
          {installing ? (
            <ProgressRingGlyph percent={null} spin kind="restart" />
          ) : progressView ? (
            <ProgressRingGlyph
              percent={progressView.percent}
              spin={progressView.indeterminate}
              kind="download"
            />
          ) : (
            <>
              <SolarIcon
                name={readyVersion
                  ? (scheduledInstall ? "clock-circle" : requiresRestart ? "restart" : "refresh")
                  : errorMessage
                    ? "danger-triangle"
                    : "download-minimalistic"}
                size={16}
                motionPreset="none"
                aria-hidden="true"
              />
              {!readyVersion && !errorMessage && !scheduledInstall && (
                <span
                  aria-hidden="true"
                  className="pointer-events-none absolute top-0.5 right-0.5 size-1.5 rounded-full bg-(--theme-accent) ring-[1.5px] ring-bg-input"
                />
              )}
            </>
          )}
        </button>
      </PopoverTrigger>
      <PopoverContent
        side="top"
        align="center"
        sideOffset={8}
        collisionPadding={12}
        className="w-[304px] gap-0 overflow-hidden rounded-2xl p-0"
      >
        {/* Header — 8px inset around 8px-radius icon tile = 16px concentric outer corner */}
        <div className="flex items-center gap-2.5 p-2 pr-3">
          <div
            className={cn(
              "inline-flex size-(--ui-button-h-lg) shrink-0 items-center justify-center rounded-md",
              TILE_TONE[tileTone],
            )}
            aria-hidden="true"
          >
            {installing || (progressView && progressView.indeterminate) ? (
              <Spinner variant="ring" className="size-4" />
            ) : (
              <SolarIcon name={tileGlyph} size={16} motionPreset="none" />
            )}
          </div>
          <div className="min-w-0 flex-1">
            <div className="flex items-center justify-between gap-2">
              <div className="truncate text-fs-base font-semibold text-text-bright">
                {headerTitle}
              </div>
              {headerTag && (
                <span
                  className={cn(
                    "shrink-0 rounded-full px-1.5 py-0.5 text-fs-2xs leading-none font-semibold",
                    TAG_TONE[headerTag.tone],
                  )}
                >
                  {headerTag.label}
                </span>
              )}
            </div>
            <div className="mt-0.5 flex items-center gap-1 text-fs-xs text-text-muted">
              {currentVersion ? (
                <>
                  <span>{currentVersion}</span>
                  <span className="opacity-65" aria-hidden="true">→</span>
                  <span className="font-medium text-text-primary">{version}</span>
                </>
              ) : (
                <span className="font-medium text-text-primary">{version}</span>
              )}
            </div>
          </div>
        </div>

        {/* Body — 8px side/bottom inset around 8px-radius inset cards = 16px concentric rhythm */}
        <div className="flex flex-col gap-2 px-2 pb-2">
          {installing ? (
            <div
              className="flex flex-col gap-2 rounded-md bg-bg-secondary p-3"
              role="progressbar"
              aria-valuetext={installPhaseLabel}
            >
              <div className="flex items-center justify-between gap-2 text-fs-xs">
                <span className="font-medium text-text-primary">{installPhaseLabel}</span>
                <span className="shrink-0 text-fs-2xs text-text-muted">
                  {requiresRestart ? text("Switching", "切换中") : text("Applying", "应用中")}
                </span>
              </div>
              <div className="relative h-1 w-full overflow-hidden rounded-full bg-(--meter-track)" aria-hidden="true">
                <div className="h-full rounded-full updateProgressIndeterminate" />
              </div>
            </div>
          ) : readyVersion && install ? (
            <>
              {scheduledInstall ? (
                <>
                  <p className="m-0 rounded-md bg-[color-mix(in_srgb,var(--warning-soft)_10%,transparent)] px-3 py-2.5 text-fs-xs leading-[1.45] text-text-primary whitespace-normal break-words [overflow-wrap:anywhere]">
                    {text(
                      "Waiting for running tasks to finish. Will update automatically once idle.",
                      "等待运行中的任务结束，空闲后将自动更新。",
                    )}
                  </p>
                  <div className="flex items-center gap-2">
                    {updates.cancelScheduledInstall && (
                      <Button
                        variant="elevated"
                        size="sm"
                        className="flex-1"
                        onClick={() => { void updates.cancelScheduledInstall!(); }}
                      >
                        <SolarIcon name="close-circle" size={14} motionPreset="none" aria-hidden="true" />
                        <span>{text("Cancel", "取消")}</span>
                      </Button>
                    )}
                    <Button
                      variant="default"
                      size="sm"
                      className="flex-1"
                      onClick={() => {
                        setOpen(false);
                        void install();
                      }}
                    >
                      <SolarIcon name={requiresRestart ? "restart" : "refresh"} size={14} motionPreset="none" aria-hidden="true" />
                      <span>{requiresRestart ? text("Restart now", "立即重启") : text("Update now", "立即更新")}</span>
                    </Button>
                  </div>
                </>
              ) : running && updates.installWhenIdle ? (
                <>
                  <div className="flex items-start gap-2 rounded-md bg-[color-mix(in_srgb,var(--warning-soft)_10%,transparent)] px-3 py-2.5 text-fs-xs leading-[1.45] text-text-primary">
                    <SolarIcon
                      name="clock-circle"
                      size={14}
                      motionPreset="none"
                      className="mt-0.5 shrink-0 text-(--warning-soft)"
                      aria-hidden="true"
                    />
                    <p className="m-0 whitespace-normal break-words [overflow-wrap:anywhere]">
                      {text(
                        "A task is running now. Queue the update to apply automatically once it finishes, or restart now.",
                        "现在有任务在运行，可安排在任务结束后自动更新，或立即重启。",
                      )}
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <Button
                      variant="elevated"
                      size="sm"
                      className="flex-1"
                      onClick={() => {
                        setOpen(false);
                        void install();
                      }}
                    >
                      <SolarIcon name={requiresRestart ? "restart" : "refresh"} size={14} motionPreset="none" aria-hidden="true" />
                      <span>{requiresRestart ? text("Restart now", "立即重启") : text("Update now", "立即更新")}</span>
                    </Button>
                    <Button
                      variant="default"
                      size="sm"
                      className="flex-1"
                      onClick={() => { void updates.installWhenIdle!(); }}
                    >
                      <SolarIcon name="clock-circle" size={14} motionPreset="none" aria-hidden="true" />
                      <span>{text("Update when idle", "空闲后更新")}</span>
                    </Button>
                  </div>
                </>
              ) : (
                <>
                  <p
                    className={cn(
                      "m-0 text-fs-xs leading-[1.5] whitespace-normal break-words [overflow-wrap:anywhere]",
                      running
                        ? "rounded-md bg-[color-mix(in_srgb,var(--warning-soft)_10%,transparent)] px-3 py-2.5 text-(--warning-soft)"
                        : "px-1 text-text-secondary",
                    )}
                  >
                    {running
                      ? text(
                        "Downloaded and checked. A task is running now; restarting stops it.",
                        "已下载并校验。现在有任务在运行，重启会中断它。",
                      )
                      : !requiresRestart
                        ? text(
                          "Downloaded and checked. Applies in place without restarting the app.",
                          "已下载并校验，可无感应用，无需重启窗口。",
                        )
                        : text(
                          "Downloaded and checked. Restarting switches OpenProgram to it.",
                          "已下载并校验，重启后即切换到新版本。",
                        )}
                  </p>
                  <ReleaseHighlightsList
                    items={highlights.items}
                    extraCount={0}
                    version={version}
                  />
                </>
              )}
            </>
          ) : progressView ? (
            <>
              <div
                className="flex flex-col gap-2 rounded-md bg-bg-secondary p-3"
                role="progressbar"
                aria-valuemin={progressView.indeterminate ? undefined : 0}
                aria-valuemax={progressView.indeterminate ? undefined : state?.progress?.total}
                aria-valuenow={progressView.indeterminate ? undefined : state?.progress?.downloaded}
                aria-valuetext={progressView.label}
              >
                <div className="flex items-center justify-between gap-2 text-fs-xs">
                  <span className="truncate font-medium text-text-primary">{progressView.shortLabel}</span>
                  <span className="shrink-0 text-fs-2xs text-text-muted">
                    {progressView.detail ?? text("Connecting", "连接中")}
                  </span>
                </div>
                <div className="relative h-1 w-full overflow-hidden rounded-full bg-(--meter-track)" aria-hidden="true">
                  <div
                    className={progressView.indeterminate
                      ? "h-full rounded-full updateProgressIndeterminate"
                      : "h-full rounded-full bg-(--meter-fill) transition-[width] duration-200 ease-out"}
                    style={progressView.percent !== null ? { width: `${progressView.percent}%` } : undefined}
                  />
                </div>
                <div className="flex items-center justify-between gap-2 pt-0.5 text-fs-2xs">
                  <span
                    className={cn(
                      "inline-flex items-center gap-1",
                      stageCheck === "done" ? "text-(--success-soft)" : "font-medium text-text-bright",
                    )}
                  >
                    <StepDot state={stageCheck} />
                    <span>{text("Check", "检查")}</span>
                  </span>
                  <span className="h-px flex-1 bg-border" aria-hidden="true" />
                  <span
                    className={cn(
                      "inline-flex items-center gap-1",
                      stageDownload === "done"
                        ? "text-(--success-soft)"
                        : stageDownload === "active"
                          ? "font-medium text-text-bright"
                          : "text-text-muted",
                    )}
                  >
                    <StepDot state={stageDownload} />
                    <span>{text("Download", "下载")}</span>
                  </span>
                  <span className="h-px flex-1 bg-border" aria-hidden="true" />
                  <span
                    className={cn(
                      "inline-flex items-center gap-1",
                      stageVerify === "active" ? "font-medium text-text-bright" : "text-text-muted",
                    )}
                  >
                    <StepDot state={stageVerify} />
                    <span>{text("Verify", "校验")}</span>
                  </span>
                </div>
              </div>
              {scheduledInstall && (
                <p className="m-0 px-1 text-fs-xs text-text-secondary whitespace-normal break-words [overflow-wrap:anywhere]">
                  {text("Will apply automatically once running tasks finish.", "下载完成且任务空闲后自动更新。")}
                </p>
              )}
            </>
          ) : (
            <>
              {errorMessage ? (
                <p className="m-0 rounded-md bg-destructive/10 px-3 py-2.5 text-fs-xs leading-[1.45] text-destructive whitespace-normal break-words [overflow-wrap:anywhere]">
                  {errorMessage}
                </p>
              ) : highlights.items.length > 0 ? (
                <ReleaseHighlightsList
                  items={highlights.items}
                  extraCount={highlights.extraCount}
                  version={version}
                />
              ) : (
                <p className="m-0 px-1 text-fs-xs leading-[1.5] text-text-secondary">
                  {text(
                    `OpenProgram ${version} is available to download.`,
                    `OpenProgram ${version} 已发布，可立即下载更新。`,
                  )}
                </p>
              )}
              {running && state?.installsInPlace && updates.installWhenIdle && (
                <div className="flex items-center gap-2">
                  <Button
                    variant="elevated"
                    size="sm"
                    className="flex-1"
                    disabled={downloading}
                    onClick={() => { void updates.download(); }}
                  >
                    <SolarIcon name="download-minimalistic" size={14} motionPreset="none" aria-hidden="true" />
                    <span>{text("Download", "下载更新")}</span>
                  </Button>
                  <Button
                    variant="default"
                    size="sm"
                    className="flex-1"
                    disabled={downloading}
                    onClick={() => { void updates.installWhenIdle!(); }}
                  >
                    <SolarIcon name="clock-circle" size={14} motionPreset="none" aria-hidden="true" />
                    <span>{text("When idle", "空闲后更新")}</span>
                  </Button>
                </div>
              )}
            </>
          )}
        </div>

        {/* Footer — 8px padding around 8px-radius Buttons = 16px concentric outer corners */}
        <div className="flex items-center justify-between gap-2 border-t border-border bg-muted/40 p-2">
          <Button
            variant="ghost"
            size="sm"
            className="gap-1.5 px-2 text-fs-xs text-text-secondary hover:text-text-bright"
            onClick={() => {
              setOpen(false);
              void updates.openRelease();
            }}
          >
            <SolarIcon name="document-text" size={14} motionPreset="none" aria-hidden="true" />
            <span>{text("What's new", "更新说明")}</span>
          </Button>

          {installing ? (
            <Button variant="elevated" size="sm" disabled>
              <Spinner variant="ring" className="size-3" />
              <span>{requiresRestart ? text("Restarting…", "正在重启…") : text("Updating…", "正在更新…")}</span>
            </Button>
          ) : readyVersion && install ? (
            scheduledInstall ? (
              <span className="pr-1 text-fs-2xs text-text-muted">
                {text("Waiting for idle", "等待空闲")}
              </span>
            ) : running && updates.installWhenIdle ? (
              <span className="pr-1 text-fs-2xs text-text-muted">
                {text("Task running", "任务运行中")}
              </span>
            ) : (
              <Button
                variant="default"
                size="sm"
                onClick={() => {
                  setOpen(false);
                  void install();
                }}
              >
                <SolarIcon name={requiresRestart ? "restart" : "refresh"} size={14} motionPreset="none" aria-hidden="true" />
                <span>{requiresRestart ? text("Restart to update", "重启以更新") : text("Update now", "立即更新")}</span>
              </Button>
            )
          ) : progressView ? (
            scheduledInstall && updates.cancelScheduledInstall ? (
              <Button
                variant="elevated"
                size="sm"
                onClick={() => { void updates.cancelScheduledInstall!(); }}
              >
                <span>{text("Cancel auto-update", "取消自动更新")}</span>
              </Button>
            ) : running && updates.installWhenIdle ? (
              <Button
                variant="elevated"
                size="sm"
                onClick={() => { void updates.installWhenIdle!(); }}
              >
                <SolarIcon name="clock-circle" size={14} motionPreset="none" aria-hidden="true" />
                <span>{text("Update when idle", "空闲后更新")}</span>
              </Button>
            ) : (
              <span className="pr-1 text-fs-2xs text-text-muted">
                {text("Running in background", "后台进行中")}
              </span>
            )
          ) : running && state?.installsInPlace && updates.installWhenIdle ? (
            <span className="pr-1 text-fs-2xs text-text-muted">
              {text("Task running", "任务运行中")}
            </span>
          ) : (
            <Button
              variant="default"
              size="sm"
              disabled={downloading}
              onClick={() => { void updates.download(); }}
            >
              <SolarIcon name={errorMessage ? "refresh" : "download-minimalistic"} size={14} motionPreset="none" aria-hidden="true" />
              <span>
                {errorMessage
                  ? text("Retry", "重试")
                  : state?.installsInPlace === false
                    ? text("Download installer", "下载安装程序")
                    : text("Download", "下载更新")}
              </span>
            </Button>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
