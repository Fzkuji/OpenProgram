import { actionFires, type ResolvedBindings } from "../keybindings/core.ts";
import { strokeMatches, type KeyEventLike } from "../keybindings/keyboard-event.ts";

export const BROWSER_MEDIUM_MAX_WIDTH = 719;
export const BROWSER_NARROW_MAX_WIDTH = 519;

export function browserActionPrefix(ownerId: string) {
  return `browsermenu:${ownerId}:`;
}

export function bookmarkFolderActionPrefix(ownerId: string, folderId: string) {
  return `bookmarkfolder:${ownerId}:${folderId}:`;
}

export function ownedActionId(id: string, prefix: string) {
  return id.startsWith(prefix) ? id.slice(prefix.length) : null;
}

export function browserResponsiveMenuItems(
  width: number,
  capabilities: { forward: boolean },
) {
  const medium = width <= BROWSER_MEDIUM_MAX_WIDTH;
  const narrow = width <= BROWSER_NARROW_MAX_WIDTH;
  return {
    home: medium,
    forward: narrow && capabilities.forward,
    openExternal: medium,
  };
}

export type BrowserPageAction = "find" | "zoom-in" | "zoom-out" | "reset-zoom" | "print" | "focus-address" | "back" | "forward";

/** The web page tab's keys: the `webpage.*` actions of the shortcut table.
 *  Reload is left to the App menu, which reloads the active page. */
const PAGE_ACTIONS: ReadonlyArray<[string, BrowserPageAction]> = [
  ["webpage.find", "find"], ["webpage.focusAddress", "focus-address"], ["webpage.back", "back"],
  ["webpage.forward", "forward"], ["webpage.zoomIn", "zoom-in"], ["webpage.zoomOut", "zoom-out"],
  ["webpage.resetZoom", "reset-zoom"], ["webpage.print", "print"],
];

/** The page action a key press fires with `resolved`'s keys, or null. */
export function browserPageShortcut(input: KeyEventLike, resolved: ResolvedBindings): BrowserPageAction | null {
  const test = (stroke: Parameters<typeof strokeMatches>[0]) => strokeMatches(stroke, input);
  for (const [id, action] of PAGE_ACTIONS) if (actionFires(resolved, id, test, null)) return action;
  return null;
}

/** How a resting address field shows a URL: the host stands out and the
 *  scheme is dropped, as in Chrome. null means show the text unchanged. */
export function addressDisplayParts(value: string): { secure: boolean; host: string; rest: string } | null {
  let parsed: URL;
  try {
    parsed = new URL(value.trim());
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
  if (!parsed.host || parsed.username || parsed.password) return null;
  const path = parsed.pathname === "/" ? "" : parsed.pathname;
  return {
    secure: parsed.protocol === "https:",
    host: parsed.host,
    rest: `${path}${parsed.search}${parsed.hash}`,
  };
}
