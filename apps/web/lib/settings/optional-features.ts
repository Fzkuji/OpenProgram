/**
 * Settings > Features: what the worker's computer downloads only when asked
 * (`/api/features`), grouped by where each is used, and the user's own
 * browsers found on it (shown on Settings > Browser). No page code here, so
 * the row logic is tested without rendering.
 */

export type FeatureState = "installed" | "not_installed" | "installing" | "failed";

export interface OptionalFeature {
  id: string;
  /** The id of the group it is shown in. */
  group: string;
  label: string;
  label_zh: string;
  description: string;
  description_zh: string;
  state: FeatureState;
  /** 0 to 1 while downloading, when the download reports it. */
  progress: number | null;
  /** Whether the download is an update of what an earlier version installed. */
  updating?: boolean;
  /** What is here is an earlier version's: it downloads again by itself shortly after the server starts. */
  outdated?: boolean;
  /** Whether a download in progress can be stopped. */
  cancellable: boolean;
  /** Why the last download failed. */
  error: string;
  /** What a download brings: "about 150 MB". */
  size: string;
  size_zh: string;
  /** Bytes an installed feature takes on disk, once measured. */
  used: number | null;
  /** What is used meanwhile: "Using Google Chrome". */
  detail: string;
  /** What is already on the computer does the job, so no download is offered. */
  covered: boolean;
  detail_zh: string;
  /** Why this computer is offered no download. */
  unavailable: string;
  unavailable_zh: string;
  /** What still keeps it from working, such as the system libraries Chromium needs on Linux. */
  warning?: string;
  warning_zh?: string;
}

export interface UserBrowser {
  name: string;
  label: string;
  engine: "chromium" | "safari" | "firefox";
  ready: boolean;
  /** Where a Chromium browser gets the Playwright Extension it lacks. */
  store_url: string;
}

/** Where features are used, in the Settings sidebar's order: Agent, Memory, Voice, Applications. */
export interface FeatureGroup {
  id: string;
  label: string;
  label_zh: string;
}

export interface FeaturesReport {
  schema: number;
  groups: FeatureGroup[];
  features: OptionalFeature[];
  browsers: UserBrowser[];
  /** Bytes the features' shared packages (numpy) take, counted in no row; null until measured. */
  shared_used?: number | null;
}

type Text = (en: string, zh: string) => string;

/** Disk use in the units a file manager shows: "547 MB", "1.2 GB". */
export function diskAmount(bytes: number): string {
  const units: [string, number][] = [["GB", 1024 ** 3], ["MB", 1024 ** 2], ["KB", 1024]];
  for (const [unit, size] of units) {
    // Four digits of a unit read as the next one: 1000 MB is "1.0 GB".
    if (bytes >= size * 999.5 / 1024) {
      const amount = bytes / size;
      return `${amount < 10 ? amount.toFixed(1) : Math.round(amount)} ${unit}`;
    }
  }
  return `${bytes} B`;
}

/** The badge of an installed feature: how much disk it takes, once known. */
export function installedLabel(row: OptionalFeature, text: Text): string {
  const used = row.used == null ? "" : ` · ${diskAmount(row.used)}`;
  return text(`Installed${used}`, `已安装${used}`);
}

/** How many features are downloaded and, once any has been measured, what they take together. */
export function totalLabel(rows: OptionalFeature[], text: Text, shared = 0): string {
  const installed = rows.filter((row) => row.state === "installed");
  if (!installed.length) return "";
  const count = installed.length;
  const measured = installed.filter((row) => row.used != null);
  if (!measured.length) return text(`${count} downloaded.`, `已下载 ${count} 项。`);
  // `shared`: what the features share (numpy), counted once and in no row.
  const total = diskAmount(measured.reduce((sum, row) => sum + (row.used ?? 0), shared));
  return text(`${count} downloaded, taking ${total}.`, `已下载 ${count} 项，共占用 ${total}。`);
}

/** The groups that have rows, each with its rows, in the report's order. */
export function groupedFeatures(report: FeaturesReport): { group: FeatureGroup; rows: OptionalFeature[] }[] {
  return (report.groups ?? [])
    .map((group) => ({ group, rows: report.features.filter((row) => row.group === group.id) }))
    .filter((entry) => entry.rows.length > 0);
}

/** The download button's words: what it brings, how far it is, or that it failed before. */
export function downloadLabel(row: OptionalFeature, text: Text): string {
  if (row.state === "installing") {
    const done = row.progress == null ? "" : ` ${Math.round(row.progress * 100)}%`;
    // An update no one started here says so, instead of a download out of nowhere.
    if (row.updating) return text(`Updating…${done}`, `更新中…${done}`);
    return text(`Downloading…${done}`, `下载中…${done}`);
  }
  if (row.state === "failed") return text("Try again", "重试");
  const size = text(row.size, row.size_zh);
  // An earlier version's copy waiting for its update is no new download.
  if (row.outdated) return size ? text(`Update · ${size}`, `更新 · ${size}`) : text("Update", "更新");
  return size ? text(`Download · ${size}`, `下载 · ${size}`) : text("Download", "下载");
}

/** The line under a feature's name: the failure or the limitation when there is one, else what it is for. */
export function featureDescription(row: OptionalFeature, text: Text): string {
  if (row.unavailable) return text(row.unavailable, row.unavailable_zh || row.unavailable);
  if (row.state === "failed" && row.error) return row.error;
  if (row.warning) return text(row.warning, row.warning_zh || row.warning);
  return text(row.description, row.description_zh);
}
