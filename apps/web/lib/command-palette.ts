// Pure parts of the Cmd/Ctrl+K command palette (components/command-palette.tsx).
import { activityTs } from "@/components/sidebar/sessions/helpers";
import type { ConvSummary } from "@/lib/session-store";
import { parseSessionLink } from "./session-link";

/** Sessions shown by default when no search text is typed. */
export const PALETTE_IDLE_LIMIT = 30;
/** Legacy cap kept for callers without a query argument. */
export const PALETTE_SESSION_LIMIT = 300;
/** Max matching sessions rendered when actively typing a query. */
export const PALETTE_QUERY_LIMIT = 50;

export const PALETTE_TABS = ["all", "sessions", "projects", "programs", "pages"] as const;
export type PaletteTab = (typeof PALETTE_TABS)[number];

/** Cycle across the palette's category tabs (Left/Right arrows). */
export function stepPaletteTab(current: PaletteTab, delta: -1 | 1): PaletteTab {
  const index = PALETTE_TABS.indexOf(current);
  const start = index === -1 ? 0 : index;
  const next = (start + delta + PALETTE_TABS.length) % PALETTE_TABS.length;
  return PALETTE_TABS[next];
}

/** Whitespace-separated case-insensitive AND match. */
export function matchesPaletteTokens(haystack: string, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const hay = haystack.toLowerCase();
  return q.split(/\s+/).filter(Boolean).every((tok) => hay.includes(tok));
}

export interface HighlightSegment {
  text: string;
  match: boolean;
}

/** Split `text` into contiguous match/non-match segments for `query`'s tokens. */
export function splitHighlightTokens(text: string, query: string): HighlightSegment[] {
  if (!text) return [];
  const rawTokens = [...new Set(query.trim().split(/\s+/).filter(Boolean))];
  if (!rawTokens.length) return [{ text, match: false }];
  rawTokens.sort((a, b) => b.length - a.length);
  const pattern = rawTokens
    .map((tok) => tok.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .join("|");
  const re = new RegExp(pattern, "gi");
  const out: HighlightSegment[] = [];
  let last = 0;
  for (const m of text.matchAll(re)) {
    const idx = m.index ?? 0;
    if (idx > last) out.push({ text: text.slice(last, idx), match: false });
    if (m[0]) out.push({ text: m[0], match: true });
    last = idx + m[0].length;
  }
  if (last < text.length) out.push({ text: text.slice(last), match: false });
  return out.length ? out : [{ text, match: false }];
}

/** Replace leading user-home prefix with `~` so paths fit cleanly in rows. */
export function shortenHomePath(path?: string | null): string {
  const raw = (path || "").trim();
  if (!raw) return "";
  return raw.replace(/^(?:\/(?:Users|home)\/[^/]+|[A-Za-z]:\\Users\\[^\\]+)/, "~");
}

export type PaletteSessionTone = "working" | "needs_input" | "failed" | "unread";

/** Highest-priority status indicator for a palette session row. */
export function sessionStatusTone(
  conv: { status?: string; unread?: boolean },
  running: boolean,
): PaletteSessionTone | null {
  if (running) return "working";
  if (conv.status === "needs_input") return "needs_input";
  if (conv.status === "failed") return "failed";
  if (conv.unread) return "unread";
  return null;
}

export const COMMAND_PALETTE_OPEN_EVENT = "openprogram:command-palette";

/** Open the unified floating search / command palette from anywhere (e.g. sidebar search button). */
export function openCommandPalette(): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new Event(COMMAND_PALETTE_OPEN_EVENT));
  }
}

/** The palette's key (`app.commandPalette`, ⌘K / Ctrl+K by default) opens
 *  it anywhere but in a terminal, which keeps the key: Cmd+K clears it. */
export function paletteOpensFrom(target: EventTarget | null): boolean {
  const element = target as { closest?: (selector: string) => unknown } | null;
  return !element?.closest?.(".xterm");
}

/** Unarchived sessions, most recently active first.
 *  When `query` is omitted, returns up to `PALETTE_SESSION_LIMIT`.
 *  When `query` is empty string, returns up to `PALETTE_IDLE_LIMIT`.
 *  When `query` is non-empty, matches all whitespace-separated tokens across ALL loaded unarchived sessions (no 300 cap). */
export function paletteSessions(conversations: ConvSummary[], query?: string): ConvSummary[] {
  const active = conversations
    .filter((conv) => conv && conv.id && !conv.archived)
    .sort((a, b) => activityTs(b) - activityTs(a));
  if (query === undefined) return active.slice(0, PALETTE_SESSION_LIMIT);
  const q = query.trim();
  if (!q) return active.slice(0, PALETTE_IDLE_LIMIT);

  const ref = parseSessionLink(q);
  if (ref?.explicitLink) {
    const target = ref.sessionId;
    const targetLow = target.toLowerCase();
    const allSorted = conversations
      .filter((conv) => conv && conv.id)
      .sort((a, b) => activityTs(b) - activityTs(a));
    const exactMatches = allSorted
      .filter((conv) => conv.id.toLowerCase() === targetLow)
      .sort((a, b) => (a.id === target ? 0 : 1) - (b.id === target ? 0 : 1));
    const seen = new Set(exactMatches.map((conv) => conv.id));
    const tokenMatches = active.filter(
      (conv) =>
        !seen.has(conv.id) &&
        matchesPaletteTokens(
          `${conv.title || ""} ${conv.preview || ""} ${conv.project || ""} ${conv.channel || ""} ${conv.id}`,
          q,
        ),
    );
    return [...exactMatches, ...tokenMatches].slice(0, PALETTE_QUERY_LIMIT);
  }

  const qLow = q.toLowerCase();
  const exactArchived = conversations
    .filter((conv) => conv && conv.id && conv.archived && conv.id.toLowerCase() === qLow)
    .sort((a, b) => activityTs(b) - activityTs(a));
  const matchedActive = active.filter((conv) =>
    matchesPaletteTokens(
      `${conv.title || ""} ${conv.preview || ""} ${conv.project || ""} ${conv.channel || ""} ${conv.id}`,
      q,
    ),
  );
  const combined = [...matchedActive];
  const seen = new Set(combined.map((conv) => conv.id));
  for (const conv of exactArchived) {
    if (!seen.has(conv.id)) {
      seen.add(conv.id);
      combined.push(conv);
    }
  }
  combined.sort((a, b) => {
    const aExact = a.id.toLowerCase() === qLow ? 1 : 0;
    const bExact = b.id.toLowerCase() === qLow ? 1 : 0;
    if (aExact !== bExact) return bExact - aExact;
    const aExactCase = a.id === q ? 1 : 0;
    const bExactCase = b.id === q ? 1 : 0;
    if (aExactCase !== bExactCase) return bExactCase - aExactCase;
    return activityTs(b) - activityTs(a);
  });
  return combined.slice(0, PALETTE_QUERY_LIMIT);
}
