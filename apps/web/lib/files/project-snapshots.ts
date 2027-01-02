/**
 * The snapshots of project folders that Rewind restores from: why a turn had
 * none, which other conversations worked in the folder, and what
 * /api/project-snapshots answers for Settings > Backup.
 */
import { countText, type Text } from "../i18n/format.ts";

export type { Text };

/** Why there was no snapshot (`NoSnapshot.reason` of the Worker). */
export type NoSnapshotReason =
  | "off" | "home" | "no_folder" | "no_git" | "too_large" | "disk_full" | "first_copy" | "expired" | "failed";

/** The largest project that gets snapshots, and the largest file kept without them. */
export interface SnapshotLimits { files: number; bytes: number; scanned_bytes?: number }

/** Another conversation that worked in the folder; null for one that cannot be named. */
export interface BesideConversation { session_id: string | null; title: string | null }

/** What Rewind and Review get with a list of changed files. */
export interface SnapshotFacts {
  no_snapshots?: NoSnapshotReason[];
  snapshot_limits?: SnapshotLimits;
  /** The large folders that are not covered because the project's Git ignores them. */
  snapshot_left_out?: string[];
  beside?: BesideConversation[];
}

export interface SnapshotProject {
  id: string;
  folder: string;
  bytes: number;
  /** Turns with recorded changes. */
  turns: number;
  /** Unix seconds of the last snapshot. */
  last: number | null;
  /** Why there are none for now. */
  refused: NoSnapshotReason | null;
  /** The large folders that are not covered because the project's Git ignores them. */
  left_out?: string[];
}

export type SnapshotMode = "snapshots" | "scan" | "compare";

export interface ProjectSnapshotsReply {
  projects: SnapshotProject[];
  bytes: number;
  mode: SnapshotMode;
  limits: SnapshotLimits & { total_bytes: number; days: number };
}

/** Those of a project itself: its user has not chosen to do without snapshots, and may not know. */
export const PROJECT_REASONS: readonly string[] = ["too_large", "no_git", "disk_full", "no_folder", "failed"];
const ORDER: readonly string[] = [...PROJECT_REASONS, "off", "home", "first_copy"];

const gigabytes = (bytes: number) => `${Math.round(bytes / 2 ** 30)} GB`;

/** One sentence for one reason. */
export function noSnapshotReason(reason: string, limits: SnapshotLimits | undefined, text: Text): string {
  switch (reason) {
    case "too_large": {
      const files = countText(text, limits?.files ?? 0);
      const size = gigabytes(limits?.bytes ?? 0);
      return limits
        ? text(`The project has more than ${files} files or ${size}, too many for snapshots.`, `项目超过 ${files} 个文件或 ${size}，超出快照的上限。`)
        : text("The project is too large for snapshots.", "项目太大，超出快照的上限。");
    }
    case "no_git": return text("Snapshots need Git, and none was found on this computer.", "快照需要 Git，但这台电脑上没有找到。");
    case "disk_full": return text("Snapshots need free disk space of twice the project's size.", "快照需要项目两倍大小的磁盘剩余空间，现在不够。");
    case "no_folder": return text("The project folder could not be read for a snapshot.", "无法读取项目文件夹，没有建立快照。");
    case "off": return text("Small files are scanned instead of taking snapshots, as chosen in Settings, Backup.", "按“设置”的“备份”里的选择，只扫描小文件，不建立快照。");
    case "home": return text("This conversation has no project, so its folder gets no snapshots.", "这段对话没有项目，所以它的文件夹没有快照。");
    case "first_copy": return text("The first snapshot of this project was not complete yet.", "当时这个项目的第一份快照还没有完成。");
    default: return text("A snapshot of the project failed.", "有一次项目快照没有成功。");
  }
}

/** Why the changes of commands and other tools may be incomplete, or "". */
export function noSnapshotLine(facts: SnapshotFacts | null | undefined, text: Text): string {
  const reasons = [...new Set(facts?.no_snapshots ?? [])].sort((a, b) => ORDER.indexOf(a) - ORDER.indexOf(b));
  if (!reasons.length) return "";
  const limits = facts?.snapshot_limits;
  const kilobytes = Math.round((limits?.scanned_bytes ?? 512 * 1024) / 1024);
  return [
    ...reasons.map((reason) => noSnapshotReason(reason, limits, text)),
    text(
      `Of what commands and other tools changed, only files up to ${kilobytes} KB have a copy, 64 for each command.`,
      `命令和其他工具改动的文件里，只有不超过 ${kilobytes} KB 的有副本，每条命令最多 64 个。`,
    ),
  ].join(text(" ", ""));
}

/** The folders whose changes no snapshot shows, or "". */
export function leftOutLine(folders: readonly string[] | undefined, text: Text): string {
  return folders?.length
    ? text(
      `Changes in ${folders.join(", ")} are not listed: large folders that Git ignores are left out of the project's snapshots.`,
      `${folders.join("、")} 里的改动没有列出：被 Git 忽略的大文件夹不在项目快照的范围内。`,
    )
    : "";
}

/** The other conversations that worked in the folder at the same time, or "". */
export function besideLine(beside: readonly BesideConversation[] | undefined, text: Text): string {
  if (!beside?.length) return "";
  const named = beside.filter((one) => one.session_id)
    .map((one) => text(`“${one.title || "Untitled"}”`, `“${one.title || "未命名"}”`));
  const others = beside.length - named.length;
  const names = [...named, ...(others
    ? [text(others === 1 ? "one that is private or deleted" : `${others} that are private or deleted`, `${others} 段私密或已删除的对话`)]
    : [])].join(text(", ", "、"));
  return beside.length === 1
    ? text(
      `Another conversation worked in this folder at the same time: ${names}. Some of these changes can be its own.`,
      `同一时间有另一段对话在这个文件夹里工作：${names}。其中一些改动可能是它做的。`,
    )
    : text(
      `Other conversations worked in this folder at the same time: ${names}. Some of these changes can be theirs.`,
      `同一时间有其他对话在这个文件夹里工作：${names}。其中一些改动可能是它们做的。`,
    );
}

/** What the row of a project in Settings says below its folder. */
export function projectLine(
  project: SnapshotProject, limits: SnapshotLimits, format: { bytes: (value: number) => string; date: (seconds: number) => string }, text: Text,
): string {
  const refused = project.refused ? noSnapshotReason(project.refused, limits, text) : "";
  if (!project.bytes) return refused;
  return [
    format.bytes(project.bytes),
    text(`changes of ${project.turns} ${project.turns === 1 ? "turn" : "turns"}`, `${project.turns} 轮的改动`),
    ...(project.last ? [text(`last snapshot ${format.date(project.last)}`, `最近一次快照 ${format.date(project.last)}`)] : []),
    ...(project.left_out?.length
      ? [text(`left out, large and ignored by Git: ${project.left_out.join(", ")}`, `未包含被 Git 忽略的大文件夹：${project.left_out.join("、")}`)]
      : []),
    ...(refused ? [refused] : []),
  ].join(" · ");
}
