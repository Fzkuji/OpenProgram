// Pure parts of the Cmd/Ctrl+K command palette (components/command-palette.tsx).
import { activityTs } from "@/components/sidebar/sessions/helpers";
import type { ConvSummary } from "@/lib/session-store";

/** Sessions shown by default when no search text is typed. */
export const PALETTE_IDLE_LIMIT = 30;
/** Legacy cap kept for callers without a query argument. */
export const PALETTE_SESSION_LIMIT = 300;
/** Max matching sessions rendered when actively typing a query. */
export const PALETTE_QUERY_LIMIT = 50;

/** The palette's key (`app.commandPalette`, ⌘K / Ctrl+K by default) opens
 *  it anywhere but in a terminal, which keeps the key: Cmd+K clears it. */
export function paletteOpensFrom(target: EventTarget | null): boolean {
  const element = target as { closest?: (selector: string) => unknown } | null;
  return !element?.closest?.(".xterm");
}

/** Unarchived sessions, most recently active first.
 *  When `query` is omitted, returns up to `PALETTE_SESSION_LIMIT`.
 *  When `query` is empty string, returns up to `PALETTE_IDLE_LIMIT`.
 *  When `query` is non-empty, searches across ALL loaded unarchived sessions (no 300 cap). */
export function paletteSessions(conversations: ConvSummary[], query?: string): ConvSummary[] {
  const active = conversations
    .filter((conv) => conv && conv.id && !conv.archived)
    .sort((a, b) => activityTs(b) - activityTs(a));
  if (query === undefined) return active.slice(0, PALETTE_SESSION_LIMIT);
  const q = query.trim().toLowerCase();
  if (!q) return active.slice(0, PALETTE_IDLE_LIMIT);
  return active
    .filter((conv) => {
      const hay = `${conv.title || ""} ${conv.preview || ""} ${conv.project || ""} ${conv.channel || ""}`.toLowerCase();
      return hay.includes(q);
    })
    .slice(0, PALETTE_QUERY_LIMIT);
}
