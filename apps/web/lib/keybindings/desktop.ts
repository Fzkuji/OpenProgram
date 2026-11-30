/**
 * What the desktop App's main process needs of the keys in force: an
 * Electron accelerator for each menu action (the App menu is rebuilt with
 * them, and the screenshot key is registered with the system), and the
 * strokes of the web page actions, which it matches itself while a native
 * page has the keyboard (apps/desktop/main/web-views/web-views.js).
 */
import { ACTIONS, type KeyStroke, type ResolvedBindings } from "./core.ts";
import { electronAccelerator } from "./keyboard-event.ts";

export interface DesktopKeybindings {
  /** Menu action id → accelerator, or null when switched off. */
  accelerators: Record<string, string | null>;
  /** Web page action id → the strokes that fire it (palette included). */
  pageKeys: Record<string, KeyStroke[]>;
}

const PAGE_ACTIONS = ACTIONS.filter((a) => a.context === "webpage").map((a) => a.id).concat("app.commandPalette");

export function keybindingDesktopPayload(resolved: ResolvedBindings): DesktopKeybindings {
  const accelerators: Record<string, string | null> = {};
  for (const action of ACTIONS) {
    if (!action.menu || !(action.id in resolved.byAction)) continue;
    const single = (resolved.byAction[action.id] ?? []).find((s) => s.length === 1);
    accelerators[action.id] = single ? electronAccelerator(single[0]!, resolved.primary) : null;
  }
  const pageKeys: Record<string, KeyStroke[]> = {};
  for (const id of PAGE_ACTIONS) {
    pageKeys[id] = (resolved.byAction[id] ?? []).filter((s) => s.length === 1).map((s) => s[0]!);
  }
  return { accelerators, pageKeys };
}
