/**
 * Helpers for resolving relative Memory topic links (e.g. from Timeline
 * entries like `../../topics/career/job-seeking.md#^a75d427a`) into in-app
 * topic navigation instead of triggering a 404 full-page route change.
 */
import type { TopicPage } from "../data/types";

export interface ParsedTopicLink {
  topicPath: string;
  blockId: string | null;
}

function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

/** Parse a relative or root-relative link pointing at `topics/<relpath>.md`.
 *  Returns null for external URLs, `/s/...` chat citations, or non-topic links. */
export function parseTopicLinkHref(href: string | null | undefined): ParsedTopicLink | null {
  if (!href) return null;
  const trimmed = href.trim();
  if (!trimmed || /^(?:https?:|mailto:|tel:|javascript:)/i.test(trimmed)) return null;

  const hashIndex = trimmed.indexOf("#");
  const rawPath = hashIndex >= 0 ? trimmed.slice(0, hashIndex) : trimmed;
  const rawHash = hashIndex >= 0 ? trimmed.slice(hashIndex + 1) : "";

  const cleanPath = rawPath.split("?")[0] ?? "";
  const match = /(?:^|\/)topics\/(.+\.md)$/i.exec(cleanPath);
  if (!match) return null;

  const decodedPath = safeDecode(match[1]).replace(/^\/+/, "");
  if (!decodedPath || decodedPath.split("/").some((segment) => !segment || segment === "." || segment === "..")) {
    return null;
  }

  const blockId = rawHash ? safeDecode(rawHash) : null;
  return { topicPath: decodedPath, blockId: blockId || null };
}

/** Find the loaded TopicPage matching `topicPath`, or build a lightweight
 *  descriptor so the editor can still open the file immediately. */
export function resolveTopicLink(topicPath: string, pages: readonly TopicPage[]): TopicPage {
  const normalized = topicPath.replace(/^\/+/, "");
  const exact = pages.find((page) => page.path === normalized);
  if (exact) return exact;
  const lower = normalized.toLowerCase();
  const folded = pages.find((page) => page.path.toLowerCase() === lower);
  if (folded) return folded;
  const filename = normalized.split("/").pop() ?? normalized;
  return {
    path: normalized,
    title: filename.replace(/\.md$/i, "") || normalized,
    type: "",
    size: 0,
    mtime: 0,
  };
}
