"use client";

/**
 * "New" beside the wordmark once a check found an update
 * (desktop/main/self-update/update-service.js) that needs its owner: to
 * download it, or, once that is done, to choose the moment for it
 * (readyVersion). Nothing shows for an update that installs itself unnoticed,
 * in the browser, or when there is no update.
 */
import { useState } from "react";
import * as DM from "@radix-ui/react-dropdown-menu";

import { Badge } from "@/components/ui/badge";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import {
  GROUP_LABEL, MENU_ITEM_STATES, MENU_NOTE, MENU_NOTE_ERROR, MENU_PANEL, itemCls,
} from "@/components/ui/menu/menu-styles";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useDesktopUpdateState } from "@/lib/desktop/use-desktop-update";
import { describeUpdateProgress, formatUpdateError } from "@/lib/desktop/update-progress";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import { sessionsWithBranchRun, useOtherBranchRuns } from "@/lib/chat/run/other-branch-runs";
import { useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";

const surface =
  MENU_PANEL +
  " z-(--z-popover) text-text-primary" +
  " data-[state=open]:animate-in data-[state=closed]:animate-out" +
  " data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0" +
  " data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95";

export function UpdateBadge() {
  const { text } = useTranslation();
  const bridge = useDesktopBridge();
  const [state] = useDesktopUpdateState();
  const [open, setOpen] = useState(false);
  // The restart starts a new worker, which stops what is running now.
  const hasRunningTasks = useSessionStore((s) => Object.keys(s.runningTasks).length > 0);
  const hasBranchRuns = useOtherBranchRuns((s) => Object.keys(sessionsWithBranchRun(s.runs)).length > 0);
  const hasAppActive = useAppActivity((s) => Object.keys(s.bySession).length > 0);
  // An update that only brings new pages leaves what runs alone.
  const running = (hasRunningTasks || hasBranchRuns || hasAppActive) && state?.restart !== "none";
  const readyVersion = state?.readyVersion;
  const found = state?.release?.status === "available" ? state.release.latestVersion : null;
  const version = readyVersion || found;
  const updates = bridge?.updates;
  if (!version || !updates || state?.quiet) return null;
  const install = updates.install;
  if (readyVersion && !install) return null;
  const installing = state?.status === "installing";
  const downloading = state?.status === "downloading";
  const requiresRestart = state?.requiresRestart !== false;
  const scheduledInstall = Boolean(state?.scheduledInstall);
  const progressView = downloading ? describeUpdateProgress(state?.progress, text) : null;
  const installPhaseLabel = installing && state?.progress
    ? describeUpdateProgress(state.progress, text).label
    : requiresRestart
      ? text("Restarting to update…", "正在重启以更新…")
      : text("Applying update…", "正在应用更新…");
  const errorMessage = state?.status === "error"
    ? formatUpdateError(state.error, state, text)
    : null;
  const badgeText = progressView?.percent !== null && progressView !== null
    ? `${progressView.percent}%`
    : installing
      ? "…"
      : scheduledInstall
        ? "Wait"
        : "New";
  return (
    <DM.Root open={open} onOpenChange={setOpen} modal={false}>
      <DM.Trigger asChild>
        {/* Capitals at fs-2xs in a 16px pill: the pill spans the wordmark's
            cap height, top to baseline, and the letters sit at its centre
            (lowercase "New" read as riding high). */}
        <Badge
          asChild
          variant="accent"
          className={
            "ml-1.5 h-4 px-1.5 py-0 text-fs-2xs leading-none font-semibold uppercase tracking-[0.05em] cursor-pointer pointer-events-auto"
            + (installing || scheduledInstall || progressView?.indeterminate ? " animate-pulse" : "")
          }
        >
          <button
            type="button"
            aria-label={installing
              ? installPhaseLabel
              : scheduledInstall
                ? text("Update queued until tasks finish", "已安排空闲后自动更新")
                : readyVersion
                  ? text(`OpenProgram ${version} is ready`, `OpenProgram ${version} 已就绪`)
                  : progressView
                    ? progressView.label
                    : text(`OpenProgram ${version} is available`, `OpenProgram ${version} 可以更新`)}
          >
            {badgeText}
          </button>
        </Badge>
      </DM.Trigger>
      <DM.Portal>
        <DM.Content align="start" sideOffset={6} className={surface + " min-w-[220px]"}>
          {readyVersion && install ? (
            <>
              <div className={GROUP_LABEL}>
                {installing
                  ? text(`Updating to ${version}…`, `正在更新至 ${version}…`)
                  : text(`OpenProgram ${version} is ready`, `OpenProgram ${version} 已就绪`)}
              </div>
              <p className={MENU_NOTE + (!installing && running && !scheduledInstall && !updates.installWhenIdle ? " " + MENU_NOTE_ERROR : "")}>
                {installing
                  ? installPhaseLabel
                  : scheduledInstall
                    ? text(
                      "Waiting for running tasks to finish. Will update automatically once idle.",
                      "等待运行中的任务结束，空闲后将自动更新。",
                    )
                    : running && updates.installWhenIdle
                      ? text(
                        "A task is running now. Queue the update to apply automatically once it finishes.",
                        "现在有任务在运行，可安排在任务结束后自动更新。",
                      )
                      : running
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
                            "已下载并校验，重启后就换成新版本。",
                          )}
              </p>
              {scheduledInstall && updates.cancelScheduledInstall && (
                <DM.Item
                  className={itemCls(false) + " " + MENU_ITEM_STATES}
                  disabled={installing}
                  onSelect={(event) => { event.preventDefault(); void updates.cancelScheduledInstall!(); }}
                >
                  <MenuRow
                    glyph="close-circle"
                    label={text("Cancel auto-update", "取消自动更新")}
                  />
                </DM.Item>
              )}
              {!scheduledInstall && running && updates.installWhenIdle && (
                <DM.Item
                  className={itemCls(false) + " " + MENU_ITEM_STATES}
                  disabled={installing}
                  onSelect={(event) => { event.preventDefault(); void updates.installWhenIdle!(); }}
                >
                  <MenuRow
                    glyph="clock-circle"
                    label={text("Update when idle", "任务结束后更新")}
                  />
                </DM.Item>
              )}
              <DM.Item
                className={itemCls(false) + " " + MENU_ITEM_STATES}
                disabled={installing}
                onSelect={() => { void install(); }}
              >
                <MenuRow
                  glyph={requiresRestart ? "restart" : "refresh"}
                  label={installing
                    ? (requiresRestart ? text("Restarting…", "正在重启…") : text("Updating…", "正在更新…"))
                    : (scheduledInstall || (running && updates.installWhenIdle))
                      ? (requiresRestart ? text("Restart now", "立即重启更新") : text("Update now", "立即更新"))
                      : (requiresRestart ? text("Restart to update", "重启以更新") : text("Update now", "立即更新"))}
                />
              </DM.Item>
            </>
          ) : progressView ? (
            <>
              <div className={GROUP_LABEL}>{text(`Updating to ${version}`, `正在更新至 ${version}`)}</div>
              <div
                className="px-2.5 py-2 space-y-1.5"
                role="progressbar"
                aria-valuemin={progressView.indeterminate ? undefined : 0}
                aria-valuemax={progressView.indeterminate ? undefined : state?.progress?.total}
                aria-valuenow={progressView.indeterminate ? undefined : state?.progress?.downloaded}
                aria-valuetext={progressView.label}
              >
                <div className="flex items-center justify-between gap-3 text-fs-xs">
                  <span className="text-text-primary">{progressView.shortLabel}</span>
                  {progressView.detail && (
                    <span className="text-text-muted">{progressView.detail}</span>
                  )}
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-bg-hover" aria-hidden="true">
                  <div
                    className={progressView.indeterminate
                      ? "h-full rounded-full bg-accent updateProgressIndeterminate"
                      : "h-full rounded-full bg-accent transition-[width] duration-200 ease-out"}
                    style={progressView.percent !== null ? { width: `${progressView.percent}%` } : undefined}
                  />
                </div>
              </div>
              {scheduledInstall && updates.cancelScheduledInstall ? (
                <>
                  <p className={MENU_NOTE}>
                    {text("Will apply automatically once running tasks finish.", "下载完成且任务空闲后自动更新。")}
                  </p>
                  <DM.Item
                    className={itemCls(false) + " " + MENU_ITEM_STATES}
                    onSelect={(event) => { event.preventDefault(); void updates.cancelScheduledInstall!(); }}
                  >
                    <MenuRow
                      glyph="close-circle"
                      label={text("Cancel auto-update", "取消自动更新")}
                    />
                  </DM.Item>
                </>
              ) : running && updates.installWhenIdle ? (
                <DM.Item
                  className={itemCls(false) + " " + MENU_ITEM_STATES}
                  onSelect={(event) => { event.preventDefault(); void updates.installWhenIdle!(); }}
                >
                  <MenuRow
                    glyph="clock-circle"
                    label={text("Update when idle", "下载完并在空闲后更新")}
                  />
                </DM.Item>
              ) : null}
            </>
          ) : (
            <>
              <div className={GROUP_LABEL}>{text(`OpenProgram ${version} is available`, `OpenProgram ${version} 可以更新`)}</div>
              {errorMessage && (
                <p className={MENU_NOTE + " " + MENU_NOTE_ERROR}>{errorMessage}</p>
              )}
              {running && state?.installsInPlace && updates.installWhenIdle && (
                <DM.Item
                  className={itemCls(false) + " " + MENU_ITEM_STATES}
                  disabled={downloading}
                  onSelect={(event) => { event.preventDefault(); void updates.installWhenIdle!(); }}
                >
                  <MenuRow
                    glyph="clock-circle"
                    label={text("Download & update when idle", "下载并在空闲后更新")}
                  />
                </DM.Item>
              )}
              <DM.Item
                className={itemCls(false) + " " + MENU_ITEM_STATES}
                disabled={downloading}
                onSelect={(event) => { event.preventDefault(); void updates.download(); }}
              >
                <MenuRow
                  glyph="download-minimalistic"
                  label={state?.installsInPlace === false
                    ? text("Download and open installer", "下载并打开安装程序")
                    : text("Download update", "下载更新")}
                />
              </DM.Item>
            </>
          )}
          <DM.Item
            className={itemCls(false) + " " + MENU_ITEM_STATES}
            onSelect={() => { void updates.openRelease(); }}
          >
            <MenuRow glyph="document-text" label={text("What's new", "查看更新说明")} />
          </DM.Item>
        </DM.Content>
      </DM.Portal>
    </DM.Root>
  );
}
