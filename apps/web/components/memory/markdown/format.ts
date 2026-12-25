/**
 * Small formatting + grouping helpers for the Memory page.
 */
import type { TimelineDay, TimelineYearGroup, TopicPage } from "../data/types";
import { dateText, type Text } from "../../../lib/i18n/format.ts";

/** Human-readable byte size: 512 B / 12.3 KB / 1.4 MB. */
export function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** Line count for document footers: empty content has 0 lines, not 1. */
export function countTextLines(content: string): number {
  return content ? content.split("\n").length : 0;
}

/** One folder of the Topic tree: its subfolders and its own pages. */
export interface TopicFolder {
  name: string;
  /** Workspace-relative folder path; "" for the root. */
  path: string;
  folders: TopicFolder[];
  pages: TopicPage[];
  /** Pages in this folder and every folder under it. */
  count: number;
}

/** The Topic pages as the folders they are filed in, at every depth.
 *  Folders come before pages, each sorted by name. */
export function buildTopicTree(pages: TopicPage[]): TopicFolder {
  const root: TopicFolder = { name: "", path: "", folders: [], pages: [], count: 0 };
  for (const page of pages) {
    const parts = page.path.split("/");
    let node = root;
    node.count += 1;
    for (const part of parts.slice(0, -1)) {
      let next = node.folders.find((folder) => folder.name === part);
      if (!next) {
        next = { name: part, path: node.path ? `${node.path}/${part}` : part, folders: [], pages: [], count: 0 };
        node.folders.push(next);
      }
      node = next;
      node.count += 1;
    }
    node.pages.push(page);
  }
  const sort = (node: TopicFolder) => {
    node.folders.sort((a, b) => a.name.localeCompare(b.name));
    node.pages.sort((a, b) => a.path.localeCompare(b.path));
    node.folders.forEach(sort);
  };
  sort(root);
  return root;
}

/** Group derived Timeline files by calendar year and month. The filename date
 * is the semantic event date; the file mtime is only the last rebuild time. */
export function groupTimelineDays(
  days: TimelineDay[],
  text: Text,
): TimelineYearGroup[] {
  const years = new Map<string, {
    entries: TimelineYearGroup["entries"];
    months: Map<string, TimelineYearGroup["months"][number]>;
  }>();

  for (const day of [...days].sort((a, b) => b.date.localeCompare(a.date))) {
    const match = /^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$/.exec(day.date);
    if (!match) continue;
    const [, year, month, dayLabel] = match;
    const yearNumber = Number(year);
    if (yearNumber < 1) continue;
    const yearGroup: {
      entries: TimelineYearGroup["entries"];
      months: Map<string, TimelineYearGroup["months"][number]>;
    } = years.get(year) ?? { entries: [], months: new Map() };
    if (month === undefined) {
      yearGroup.entries.push({ ...day, label: text("Year overview", "全年记录") });
      years.set(year, yearGroup);
      continue;
    }
    const monthNumber = Number(month);
    if (monthNumber < 1 || monthNumber > 12) continue;
    const monthKey = `${year}-${month}`;
    const group: TimelineYearGroup["months"][number] = yearGroup.months.get(monthKey) ?? {
      key: monthKey,
      label: dateText(text, monthKey, "month"),
      entries: [],
      days: [],
    };
    if (dayLabel === undefined) {
      group.entries.push({ ...day, label: text("Month overview", "月度记录") });
      yearGroup.months.set(monthKey, group);
      years.set(year, yearGroup);
      continue;
    }
    // A day that the month does not have.
    const date = new Date(day.date);
    if (Number.isNaN(date.getTime()) || date.toISOString().slice(0, 10) !== day.date) continue;
    group.days.push({
      ...day,
      dayLabel,
      weekday: dateText(text, day.date, "weekdayName"),
    });
    yearGroup.months.set(monthKey, group);
    years.set(year, yearGroup);
  }

  return Array.from(years, ([year, group]) => {
    const groupedMonths = Array.from(group.months.values());
    return {
      year,
      entryCount: group.entries.length + groupedMonths.reduce(
        (total, month) => total + month.entries.length + month.days.length,
        0,
      ),
      entries: group.entries,
      months: groupedMonths,
    };
  });
}
