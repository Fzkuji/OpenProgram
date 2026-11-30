// Pure parts of the Cmd/Ctrl+K command palette (components/command-palette.tsx).
import { activityTs } from "@/components/sidebar/sessions/helpers";
import type { ConvSummary } from "@/lib/session-store";

/** Sessions listed at most; enough for months of history, few enough to filter instantly. */
export const PALETTE_SESSION_LIMIT = 300;

/** The palette's key (`app.commandPalette`, ⌘K / Ctrl+K by default) opens
 *  it anywhere but in a terminal, which keeps the key: Cmd+K clears it. */
export function paletteOpensFrom(target: EventTarget | null): boolean {
  const element = target as { closest?: (selector: string) => unknown } | null;
  return !element?.closest?.(".xterm");
}

/** Unarchived sessions, most recently active first. */
export function paletteSessions(conversations: ConvSummary[]): ConvSummary[] {
  return conversations
    .filter((conv) => conv && conv.id && !conv.archived)
    .sort((a, b) => activityTs(b) - activityTs(a))
    .slice(0, PALETTE_SESSION_LIMIT);
}
