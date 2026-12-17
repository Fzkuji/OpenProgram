"use client";

/** The running OpenProgram's version and its updates, shown at the top of
 *  Settings > Versions and Updates. */
import { type ReactNode, useState } from "react";

import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useDesktopUpdateState } from "@/lib/desktop/use-desktop-update";
import { describeUpdateProgress, formatUpdateError } from "@/lib/desktop/update-progress";
import { type DesktopUpdateState } from "@/lib/desktop/desktop-bridge";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import { sessionsWithBranchRun, useOtherBranchRuns } from "@/lib/chat/run/other-branch-runs";
import { useTranslation } from "@/lib/i18n";
import { useSettingsData } from "@/lib/prefs/settings-cache";
import { useSessionStore } from "@/lib/session-store";
import { SYSTEM_VERSION_URL } from "@/lib/settings/settings-urls";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { SettingsRow, SettingsSection } from "../settings-ui";

/** What /api/system/version answers; checked field by field before use. */
interface HostVersion {
  currentVersion?: unknown;
  installType?: unknown;
}

/** Render inline backtick spans in release notes as code chips instead of raw Markdown. */
function renderInlineCode(source: string): ReactNode {
  return source.split(/(`[^`\n]+`)/g).map((part, index) =>
    part.startsWith("`") && part.endsWith("`") && part.length > 2 ? (
      <code
        key={index}
        className="rounded-sm bg-bg-hover px-1 py-0.5 font-mono text-fs-sm text-text-primary"
      >
        {part.slice(1, -1)}
      </code>
    ) : (
      part
    ),
  );
}

export function ApplicationSection() {
  const { t, text } = useTranslation();
  const [updateState, setUpdateState, updateResolved] = useDesktopUpdateState();
  const bridge = useDesktopBridge();
  const updaterUnavailable = Boolean(bridge?.updates && updateResolved && !updateState);
  const hasRunningTasks = useSessionStore((s) => Object.keys(s.runningTasks).length > 0);
  const hasBranchRuns = useOtherBranchRuns((s) => Object.keys(sessionsWithBranchRun(s.runs)).length > 0);
  const hasAppActive = useAppActivity((s) => Object.keys(s.bySession).length > 0);
  // An update that only brings new pages leaves what runs alone.
  const running = (hasRunningTasks || hasBranchRuns || hasAppActive) && updateState?.restart !== "none";
  // In the browser or in a dev desktop App (where release auto-updates are
  // disabled), the server says which version runs.
  const host = useSettingsData<HostVersion>(!bridge?.updates || updaterUnavailable ? SYSTEM_VERSION_URL : null);
  const hostVersion = typeof host?.currentVersion === "string" ? host.currentVersion : "";
  const rawInstallType = typeof host?.installType === "string" ? host.installType : "";
  // The backend reports an enum (openprogram/updater/detect.py); show words.
  const installType = !host ? ""
    : rawInstallType === "source_checkout"
      ? text("Source checkout", "源码检出")
      : rawInstallType === "managed_release"
        ? text("Managed release", "托管发行版")
        : text("Unknown", "未知");
  const [updateActionError, setUpdateActionError] = useState<string | null>(null);
  const [checkingNow, setCheckingNow] = useState(false);

  const runUpdateAction = async (action: () => Promise<DesktopUpdateState | null | void>) => {
    setUpdateActionError(null);
    try {
      const state = await action();
      if (state) setUpdateState(state);
    } catch (error) {
      setUpdateActionError(error instanceof Error ? error.message : String(error));
    }
  };

  const effectiveStatus = checkingNow
    && updateState?.status !== "downloading"
    && updateState?.status !== "installing"
    && updateState?.status !== "ready"
    && !updateActionError
    ? "checking"
    : updateState?.status;

  const failedStatusText = (() => {
    switch (effectiveStatus === "error" ? updateState?.errorActivity : null) {
      case "download": return text("Download failed", "下载失败");
      case "update":
      case "install": return text("Update failed", "更新失败");
      default: return text("Update check failed", "更新检查失败");
    }
  })();
  const statusDetail = updateActionError
    || (effectiveStatus === "error" && updateState ? formatUpdateError(updateState.error, updateState, text) : null)
    || undefined;
  const isDownloading = effectiveStatus === "downloading";
  const progress = updateState?.progress;
  const progressView = isDownloading ? describeUpdateProgress(progress, text) : null;
  const hasDeterminateProgress = Boolean(isDownloading && progress && progress.total > 0);
  const readyVersion = updateState?.readyVersion;
  const requiresRestart = updateState?.requiresRestart !== false;
  const scheduledInstall = Boolean(updateState?.scheduledInstall);
  const statusText = (() => {
    if (updateActionError) return failedStatusText;
    switch (effectiveStatus) {
      case "checking": return text("Checking…", "正在检查…");
      case "up-to-date": return text("Up to date", "已是最新版本");
      case "available": return text(`OpenProgram ${updateState?.release?.latestVersion} is available`, `OpenProgram ${updateState?.release?.latestVersion} 可用`);
      case "downloading": return progressView!.label;
      case "downloaded": return text("Installer opened", "安装程序已打开");
      case "ready":
        if (scheduledInstall && !updateState?.quiet) {
          return readyVersion
            ? text(
              `OpenProgram ${readyVersion} is ready. Waiting for running tasks to finish…`,
              `OpenProgram ${readyVersion} 已就绪，等待运行中的任务结束后自动更新…`,
            )
            : text("Waiting for running tasks to finish…", "等待运行中的任务结束后自动更新…");
        }
        if (updateState?.requiresRestart === false) {
          return text(
            `OpenProgram ${readyVersion} is ready to apply.`,
            `OpenProgram ${readyVersion} 已就绪，可直接应用`,
          );
        }
        return text(
          `OpenProgram ${readyVersion} is ready. Restart to update.`,
          `OpenProgram ${readyVersion} 已就绪，重启即可更新`,
        );
      case "installing": return updateState?.progress
        ? describeUpdateProgress(updateState.progress, text).label
        : (updateState?.requiresRestart === false
          ? text("Applying update…", "正在应用更新…")
          : text("Restarting to update…", "正在重启以更新…"));
      case "not-published": return updateState?.release?.latestVersion
        ? text(
          `OpenProgram ${updateState.release.latestVersion} has no file for this computer yet`,
          `OpenProgram ${updateState.release.latestVersion} 还没有这台电脑的安装文件`,
        )
        : text(
          "This release has no installer for this computer yet",
          "当前版本还没有这台电脑的安装文件",
        );
      case "error": return failedStatusText;
      default: return text("Not checked", "尚未检查");
    }
  })();

  const busy = effectiveStatus === "checking" || isDownloading
    || effectiveStatus === "installing";
  const showReleaseNotesRow = Boolean(
    updateState?.release?.status === "available"
    && (updateState.release.releaseNotes || updateState.release.publishedAt),
  );
  const autoInstall = updateState?.autoInstall ?? "small";
  const autoInstallHint = {
    small: text(
      "Updates that stop nothing install while you work; ones that restart the background service wait until you are away. Larger updates are downloaded and ask you.",
      "不影响使用的更新随时安装；需要重启后台服务的，等你离开电脑时再装。较大的更新会先下载好，再由你决定。",
    ),
    all: text("Every update installs by itself while you are away and no task is running.", "所有更新都会在你离开电脑、且没有任务运行时自动安装。"),
    off: text("Updates are only offered.", "只提示有更新，不自动下载和安装。"),
  }[autoInstall];
  const statusHint = (() => {
    if (updateState?.quiet && readyVersion && effectiveStatus !== "installing") {
      return text("Installs by itself while you are away.", "会在你离开电脑时自动安装。");
    }
    if (isDownloading && scheduledInstall) {
      return text(
        "Will apply automatically once running tasks finish.",
        "下载完成且运行中的任务结束后自动更新。",
      );
    }
    if (readyVersion && !scheduledInstall && effectiveStatus !== "installing") {
      if (running) {
        return requiresRestart
          ? text("A task is running now; restarting stops it.", "现在有任务在运行，重启会中断它。")
          : text("A task is running now; applying interrupts it.", "现在有任务在运行，立即更新会中断它。");
      }
      if (!requiresRestart) {
        return text("Applies in place without restarting the app window.", "可无感应用，无需重启应用窗口。");
      }
    }
    return undefined;
  })();

  const updates = bridge?.updates;
  const viewReleaseButton = updates && updateState?.release ? (
    <Button
      variant="link"
      size="xs"
      className="h-auto self-start p-0 font-normal text-text-muted hover:text-text-primary"
      onClick={() => { void runUpdateAction(() => updates.openRelease()); }}
    >
      {text("View release", "查看 Release")}
    </Button>
  ) : null;

  const statusAction = (() => {
    if (!updates) return null;
    if (effectiveStatus === "installing") {
      return (
        <Button disabled>
          {requiresRestart ? text("Restarting…", "正在重启…") : text("Updating…", "正在更新…")}
        </Button>
      );
    }
    if (readyVersion && updates.install) {
      if (scheduledInstall) {
        return (
          <>
            {updates.cancelScheduledInstall && (
              <Button
                variant="elevated"
                disabled={busy}
                onClick={() => { void runUpdateAction(() => updates.cancelScheduledInstall!()); }}
              >
                {text("Cancel auto-update", "取消自动更新")}
              </Button>
            )}
            <Button disabled={busy} onClick={() => { void runUpdateAction(() => updates.install!()); }}>
              {requiresRestart ? text("Restart now", "立即重启更新") : text("Update now", "立即更新")}
            </Button>
          </>
        );
      }
      return (
        <>
          {running && updates.installWhenIdle && (
            <Button
              variant="elevated"
              disabled={busy}
              onClick={() => { void runUpdateAction(() => updates.installWhenIdle!()); }}
            >
              {text("Update when idle", "任务结束后更新")}
            </Button>
          )}
          <Button disabled={busy} onClick={() => { void runUpdateAction(() => updates.install!()); }}>
            {requiresRestart ? text("Restart to update", "重启以更新") : text("Update now", "立即更新")}
          </Button>
        </>
      );
    }
    if (isDownloading) {
      if (scheduledInstall && updates.cancelScheduledInstall) {
        return (
          <Button
            variant="elevated"
            onClick={() => { void runUpdateAction(() => updates.cancelScheduledInstall!()); }}
          >
            {text("Cancel auto-update", "取消自动更新")}
          </Button>
        );
      }
      return (
        <Button variant="elevated" disabled>
          {progressView?.shortLabel || text("Downloading…", "正在下载…")}
        </Button>
      );
    }
    if (updateState?.release?.status === "available") {
      return (
        <Button disabled={busy} onClick={() => { void runUpdateAction(() => updates.download()); }}>
          {updateState.installsInPlace
            ? text("Download update", "下载更新")
            : text("Download and open installer", "下载并打开安装程序")}
        </Button>
      );
    }
    return (
      <Button
        variant="elevated"
        disabled={busy || checkingNow || !updateResolved}
        onClick={() => {
          setCheckingNow(true);
          void runUpdateAction(() => updates.check()).finally(() => {
            setCheckingNow(false);
          });
        }}
      >
        {text("Check now", "立即检查")}
      </Button>
    );
  })();

  return (
    <SettingsSection title={t("general.section.application")}>
      <SettingsRow label={t("general.version")}>
        <span className="text-fs-base text-text-muted">{updateState?.currentVersion || hostVersion}</span>
      </SettingsRow>
      {bridge?.updates && !updaterUnavailable ? (
        <>
          <SettingsRow
            label={text("Update status", "更新状态")}
            description={(
              <span className="flex flex-col gap-1.5">
                <span
                  className="flex flex-col gap-1.5"
                  role={isDownloading ? "progressbar" : "status"}
                  aria-live={isDownloading ? undefined : "polite"}
                  aria-atomic="true"
                  aria-valuemin={hasDeterminateProgress ? 0 : undefined}
                  aria-valuemax={hasDeterminateProgress ? progress?.total : undefined}
                  aria-valuenow={hasDeterminateProgress ? progress?.downloaded : undefined}
                  aria-valuetext={isDownloading ? statusText : undefined}
                >
                  <span className="text-text-primary">{statusText}</span>
                  {progressView && (
                    <span
                      className="block h-1.5 w-48 max-w-full overflow-hidden rounded-full bg-bg-hover"
                      aria-hidden="true"
                    >
                      <span
                        className={progressView.indeterminate
                          ? "block h-full rounded-full bg-accent updateProgressIndeterminate"
                          : "block h-full rounded-full bg-accent transition-[width] duration-200 ease-out"}
                        style={progressView.percent !== null ? { width: `${progressView.percent}%` } : undefined}
                      />
                    </span>
                  )}
                </span>
                {statusHint && <span>{statusHint}</span>}
                {statusDetail && <span>{statusDetail}</span>}
                {!showReleaseNotesRow && viewReleaseButton}
              </span>
            )}
          >
            {statusAction}
          </SettingsRow>
          {showReleaseNotesRow && (
            <SettingsRow label={text("Release notes", "版本说明")} stacked>
              <div className="flex flex-col gap-2">
                {(updateState?.release?.publishedAt || viewReleaseButton) && (
                  <div className="flex items-center justify-between gap-2 text-fs-sm text-text-muted">
                    <span>
                      {updateState?.release?.publishedAt
                        ? text(
                          `Published ${new Date(updateState.release.publishedAt).toLocaleDateString()}`,
                          `发布于 ${new Date(updateState.release.publishedAt).toLocaleDateString()}`,
                        )
                        : null}
                    </span>
                    {viewReleaseButton}
                  </div>
                )}
                {updateState?.release?.releaseNotes && (
                  <p className="max-h-60 overflow-y-auto text-fs-base whitespace-pre-wrap text-text-muted">
                    {renderInlineCode(updateState.release.releaseNotes)}
                  </p>
                )}
              </div>
            </SettingsRow>
          )}
          {bridge.updates.setChannel && (
            <SettingsRow
              label={text("Update channel", "更新通道")}
              description={updateState?.updateChannel === "preview"
                ? text("Gets every new build.", "接收每个新构建。")
                : text("Gets releases only.", "只接收正式版。")}
            >
              <ToggleGroup
                type="single"
                variant="segmented"
                value={updateState?.updateChannel ?? "stable"}
                aria-label={text("Update channel", "更新通道")}
                onValueChange={(value) => {
                  if (value === "stable" || value === "preview") {
                    void runUpdateAction(() => bridge.updates.setChannel!(value));
                  }
                }}
              >
                {/* Without an updater (a copy run from source) the channel cannot change:
                    the other option is there but cannot be chosen. */}
                {(["stable", "preview"] as const).map((channel) => (
                  <ToggleGroupItem
                    key={channel}
                    value={channel}
                    disabled={!updateState && channel !== "stable"}
                  >
                    {channel === "stable" ? text("Stable", "正式版") : text("Preview", "Preview")}
                  </ToggleGroupItem>
                ))}
              </ToggleGroup>
            </SettingsRow>
          )}
          <SettingsRow label={text("Automatically check for updates", "自动检查更新")} htmlFor="automatic-update-checks">
            <Switch
              id="automatic-update-checks"
              checked={updateState?.automaticChecks ?? true}
              onCheckedChange={(checked) => { void runUpdateAction(() => bridge.updates.setAutomaticChecks(checked)); }}
            />
          </SettingsRow>
          {bridge.updates.setAutoInstall && (
            <SettingsRow label={text("Install updates automatically", "自动安装更新")} description={autoInstallHint}>
              <ToggleGroup
                type="single"
                variant="segmented"
                value={autoInstall}
                aria-label={text("Install updates automatically", "自动安装更新")}
                onValueChange={(value) => {
                  if (value === "small" || value === "all" || value === "off") {
                    void runUpdateAction(() => bridge.updates.setAutoInstall!(value));
                  }
                }}
              >
                <ToggleGroupItem value="small">{text("Small updates", "小更新")}</ToggleGroupItem>
                <ToggleGroupItem value="all">{text("All", "全部")}</ToggleGroupItem>
                <ToggleGroupItem value="off">{text("Off", "关闭")}</ToggleGroupItem>
              </ToggleGroup>
            </SettingsRow>
          )}
        </>
      ) : updaterUnavailable ? (
        <>
          <SettingsRow label={text("Installation", "安装类型")}>
            <span className="text-fs-base text-text-muted">{text("Development build", "开发版")}</span>
          </SettingsRow>
          <SettingsRow label={text("Updates", "更新方式")}>
            <span className="text-fs-base text-text-muted">
              {text("Updated via ", "通过 ")}
              <code className="font-mono">openprogram dev deploy</code>
              {text(" (release auto-updates are disabled in Dev).", " 更新（开发版不走正式版自动更新）。")}
            </span>
          </SettingsRow>
        </>
      ) : (
        <>
          <SettingsRow label={text("Installation", "安装类型")}>
            <span className="text-fs-base text-text-muted">{installType}</span>
          </SettingsRow>
          <SettingsRow label={text("Check for updates", "检查更新")}>
            <div className="grid gap-1 text-right font-mono text-fs-base text-text-muted">
              <code>openprogram upgrade --check</code>
              <code>openprogram upgrade</code>
            </div>
          </SettingsRow>
        </>
      )}
    </SettingsSection>
  );
}
