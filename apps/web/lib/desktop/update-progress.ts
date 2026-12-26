import type { DesktopUpdateState } from "./desktop-bridge-types";

export interface UpdateProgressView {
  label: string;
  shortLabel: string;
  detail: string | null;
  percent: number | null;
  indeterminate: boolean;
}

/** Human-readable byte count for update download progress. */
export function formatUpdateBytes(bytes: number): string {
  const safe = Number.isFinite(bytes) && bytes > 0 ? bytes : 0;
  if (safe < 1024) return `${Math.round(safe)} B`;
  if (safe < 1024 * 1024) return `${(safe / 1024).toFixed(1)} KB`;
  if (safe < 1024 ** 3) return `${(safe / (1024 * 1024)).toFixed(1)} MB`;
  return `${(safe / (1024 ** 3)).toFixed(2)} GB`;
}

/** Turn desktop updater progress and phase into labels, counts, and bar state. */
export function describeUpdateProgress(
  progress: DesktopUpdateState["progress"] | undefined,
  text: (en: string, zh: string) => string,
): UpdateProgressView {
  switch (progress?.phase) {
    case "checking":
      return {
        label: text("Checking update…", "正在检查更新…"),
        shortLabel: text("Checking…", "正在检查…"),
        detail: null,
        percent: null,
        indeterminate: true,
      };
    case "retrying":
      if (progress.total > 0) {
        const percent = Math.min(100, Math.max(0, Math.floor((progress.downloaded / progress.total) * 100)));
        const downloadedText = formatUpdateBytes(progress.downloaded);
        const totalText = formatUpdateBytes(progress.total);
        return {
          label: text(
            `Reconnecting… ${downloadedText} / ${totalText} (${percent}%)`,
            `网络波动，正在自动续传… ${downloadedText} / ${totalText}（${percent}%）`,
          ),
          shortLabel: text(`Reconnecting… ${percent}%`, `自动续传… ${percent}%`),
          detail: `${downloadedText} / ${totalText}`,
          percent,
          indeterminate: false,
        };
      }
      return {
        label: text("Reconnecting…", "正在重新连接…"),
        shortLabel: text("Reconnecting…", "重新连接中…"),
        detail: null,
        percent: null,
        indeterminate: true,
      };
    case "staging_app":
      return {
        label: text("Preparing app update…", "正在准备应用更新…"),
        shortLabel: text("Preparing…", "正在准备…"),
        detail: null,
        percent: null,
        indeterminate: true,
      };
    case "building":
      return {
        label: text("Building new version…", "正在构建新版本…"),
        shortLabel: text("Building…", "正在构建…"),
        detail: null,
        percent: null,
        indeterminate: true,
      };
    case "verifying":
      return {
        label: text("Verifying update…", "正在校验更新…"),
        shortLabel: text("Verifying…", "正在校验…"),
        detail: null,
        percent: null,
        indeterminate: true,
      };
    case "quiescing":
      return {
        label: text("Saving running tasks…", "正在保存运行中的任务…"),
        shortLabel: text("Saving…", "正在保存…"),
        detail: null,
        percent: null,
        indeterminate: true,
      };
    case "switching":
      return {
        label: text("Switching to new version…", "正在切换到新版本…"),
        shortLabel: text("Switching…", "正在切换…"),
        detail: null,
        percent: null,
        indeterminate: true,
      };
    default:
      break;
  }

  if (progress && progress.total > 0) {
    const percent = Math.min(100, Math.max(0, Math.floor((progress.downloaded / progress.total) * 100)));
    const downloadedText = formatUpdateBytes(progress.downloaded);
    const totalText = formatUpdateBytes(progress.total);
    return {
      label: text(
        `Downloading… ${downloadedText} / ${totalText} (${percent}%)`,
        `正在下载… ${downloadedText} / ${totalText}（${percent}%）`,
      ),
      shortLabel: text(`Downloading… ${percent}%`, `正在下载… ${percent}%`),
      detail: `${downloadedText} / ${totalText}`,
      percent,
      indeterminate: false,
    };
  }

  return {
    label: text("Preparing update…", "正在准备更新…"),
    shortLabel: text("Preparing…", "正在准备…"),
    detail: null,
    percent: null,
    indeterminate: true,
  };
}
