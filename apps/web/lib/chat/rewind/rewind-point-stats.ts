/**
 * Pure formatting helpers for checkpoint rows in RewindPicker (Web) and
 * RewindPanel (CLI): file counts, +N −M line stats, and timestamps.
 * Kept separate from rewind-logic.ts so the initial chat shell bundle stays slim.
 */
import { agoText, dateText, daysSince, type Text } from "../../i18n/format.ts";
import type { RewindPoint } from "./rewind-logic.ts";

export type PointDiffStats = {
  files: number;
  additions: number;
  deletions: number;
};

/** Number of files changed in a rewind point's turn. */
export function pointFileCount(point: Pick<RewindPoint, "file_count" | "files_affected">): number {
  if (typeof point.file_count === "number" && Number.isFinite(point.file_count) && point.file_count >= 0) {
    return Math.floor(point.file_count);
  }
  return Array.isArray(point.files_affected) ? point.files_affected.length : 0;
}

/** Summarized file count and +N / −M line stats for a checkpoint row, or null when none. */
export function pointDiffStats(
  point: Pick<RewindPoint, "file_count" | "files_affected" | "additions" | "deletions">,
): PointDiffStats | null {
  const files = pointFileCount(point);
  const additions = typeof point.additions === "number" && Number.isFinite(point.additions) && point.additions > 0
    ? Math.floor(point.additions)
    : 0;
  const deletions = typeof point.deletions === "number" && Number.isFinite(point.deletions) && point.deletions > 0
    ? Math.floor(point.deletions)
    : 0;
  if (files === 0 && additions === 0 && deletions === 0) return null;
  return { files, additions, deletions };
}

export function pointFilesLabel(files: number, text: Text): string {
  return text(`${files} ${files === 1 ? "file" : "files"}`, `${files} 个文件`);
}

/** Compact human-readable timestamp for a checkpoint row; empty when unknown. */
export function pointTimeText(
  point: Pick<RewindPoint, "created_at">,
  text: Text,
  now: number = Date.now(),
): string {
  const at = point.created_at;
  if (typeof at !== "number" || !Number.isFinite(at) || at <= 0) return "";
  const days = daysSince(at, now);
  if (Number.isNaN(days)) return "";
  if (days >= 0 && days < 7) return agoText(text, at, now);
  return dateText(text, at, "dayTime");
}

/** Full timestamp string for tooltips; empty when unknown. */
export function pointExactTimeText(
  point: Pick<RewindPoint, "created_at">,
  text: Text,
): string {
  const at = point.created_at;
  if (typeof at !== "number" || !Number.isFinite(at) || at <= 0) return "";
  return dateText(text, at, "full");
}
