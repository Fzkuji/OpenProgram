/**
 * Settings > Versions: what the page shows, in the words it shows it, and the
 * two notices about versions. No React here, so each sentence is testable.
 */
import { queryOptions } from "@tanstack/react-query";

import { jsonFetch } from "@/lib/net/fetch-client";
import { QUIET_QUERY, warnOnFailure } from "./quiet-query";

type Text = (en: string, zh: string) => string;

export interface KeptVersion {
  id: string;
  number: number | null;
  /** "1.6.0" for a release; "1.6.0.001" for one made here on top of it. */
  name?: string | null;
  /** Made here on top of a release: listed only when the owner asks. */
  local?: boolean;
  summary: string;
  built_at: number | null;
  commit?: string;
  current: boolean;
  can_undo_change: boolean;
}

export interface SavedEdits {
  stamp: string;
  files: number;
  found_at: number | null;
}

export interface VersionsOverview {
  managed: boolean;
  current?: {
    id: string;
    number: number | null;
    name?: string | null;
    since: number | null;
    on_probation: boolean;
    returned_from: { id: string; number: number | null; name?: string | null; at: number } | null;
  };
  fallback?: { id: string; number: number | null; name?: string | null } | null;
  versions: KeptVersion[];
  unapplied: SavedEdits[];
}

export const versionsQuery = queryOptions({
  queryKey: ["settings", "versions"] as const,
  queryFn: warnOnFailure("/api/versions", () => jsonFetch<VersionsOverview>("/api/versions")),
  staleTime: 30_000,
  refetchOnWindowFocus: true,
  ...QUIET_QUERY,
});

export function versionName(
  version: { number?: number | null; name?: string | null } | null | undefined, text: Text,
): string {
  if (version?.name) return version.name;
  return version?.number ? text(`Version ${version.number}`, `版本 ${version.number}`) : text("This version", "这个版本");
}

/** The rows the page lists: releases, and the one in use; every version when ``showLocal``. */
export function listedVersions(versions: KeptVersion[], showLocal: boolean): KeptVersion[] {
  const listed = showLocal ? versions : versions.filter((version) => !version.local || version.current);
  return listed;
}

/** "Nov 8, 10:42" in the reader's language; empty when the time is unknown. */
export function versionDate(seconds: number | null | undefined, text: Text): string {
  if (!seconds) return "";
  return new Intl.DateTimeFormat(text("en-US", "zh-CN"), {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
  }).format(new Date(seconds * 1000));
}

export function savedEditsTitle(edits: SavedEdits, text: Text): string {
  const when = versionDate(edits.found_at, text);
  const files = text(edits.files === 1 ? "1 file" : `${edits.files} files`, `${edits.files} 个文件`);
  return when ? text(`${files}, found ${when}`, `${files}，发现于 ${when}`) : files;
}

export interface VersionNotice {
  id: string;
  kind: "returned" | "direct_edits";
  at: number;
  number?: number | null;
  name?: string | null;
  session_id?: string | null;
  files?: number;
}

/** How long a notice stays up: long enough to read and reach its link. */
export const NOTICE_DURATION_MS = 12000;
const NOTICE_GAP_MS = 400;

export function noticeToast(notice: VersionNotice, text: Text): { message: string; link: { label: string; href: string } } {
  if (notice.kind === "direct_edits") {
    const count = notice.files ?? 0;
    return {
      message: text(
        `Your direct edits to ${count === 1 ? "1 file" : `${count} files`} are saved, but not in use.`,
        `你直接改动的 ${count} 个文件已经保存，但没有生效。`,
      ),
      link: { label: text("Open Versions", "打开版本页"), href: "/settings/versions" },
    };
  }
  const failed = notice.name
    ? text(notice.name, `${notice.name} `)
    : notice.number
    ? text(`Version ${notice.number}`, `版本 ${notice.number} `)
    : text("The newest version", "最新版本");
  return {
    message: text(
      `${failed} didn't work, so OpenProgram went back to the last good version.`,
      `${failed}没有正常工作，OpenProgram 已回到上一个可用版本。`,
    ),
    link: {
      label: text("See why", "查看原因"),
      href: notice.session_id ? `/s/${encodeURIComponent(notice.session_id)}` : "/settings/versions",
    },
  };
}

export interface NoticeRunnerOptions {
  fetchNotices: () => Promise<VersionNotice[]>;
  acknowledge: (ids: string[]) => Promise<unknown>;
  show: (notice: VersionNotice) => void;
  wait?: (ms: number) => Promise<void>;
}

/** Shows pending notices strictly one at a time, each once per page load. */
export function createNoticeRunner({ fetchNotices, acknowledge, show, wait }: NoticeRunnerOptions): () => Promise<void> {
  const pause = wait ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  const shown = new Set<string>();
  let running = false;
  let again = false;
  return async function poll() {
    if (running) {
      again = true;
      return;
    }
    running = true;
    try {
      do {
        again = false;
        for (const notice of await fetchNotices()) {
          if (shown.has(notice.id)) continue;
          shown.add(notice.id);
          show(notice);
          void acknowledge([notice.id]).catch(() => undefined);
          await pause(NOTICE_DURATION_MS + NOTICE_GAP_MS);
        }
      } while (again);
    } catch {
      // The worker is restarting; the next connection reads the notices again.
    } finally {
      running = false;
    }
  };
}
