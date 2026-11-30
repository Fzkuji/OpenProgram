/**
 * The person's keybindings.json, through the Worker.
 *
 * `GET /api/keybindings` reads the file (`<state dir>/keybindings.json`, the
 * one the terminal UI reads); `PUT` writes the changed entries and keeps
 * every other one, the terminal's included. The Worker announces a change of
 * the file as `settings`, so an edit by hand, by `/keybindings` or by another
 * window lands here too. In the desktop App the keys of the menu and of web
 * page tabs go to the main process after each change.
 */
import { jsonFetch } from "@/lib/net/fetch-client";
import { onChanged } from "@/lib/net/ws/change-bus";
import { concernsKeybindings, type Overrides } from "./core.ts";
import { keybindingDesktopPayload } from "./desktop.ts";
import { getKeybindings, setBindings, setMenuOwnedByShell, subscribeKeybindings } from "./registry.ts";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";

export const KEYBINDINGS_URL = "/api/keybindings";

interface FileView {
  path: string;
  overrides: Overrides;
}

let started = false;
let inflight: Promise<void> | null = null;
let again = false;
/** Whether the socket closed since the file was last read: only then can a
 *  change notice have been lost (the first connection's catch-up is not one). */
let missed = false;

async function read(): Promise<void> {
  try {
    const view = await jsonFetch<FileView>(KEYBINDINGS_URL);
    setBindings(view.overrides ?? {}, view.path ?? "");
  } catch (error) {
    // The defaults stay in force; the next change notice reads again.
    console.warn("[keybindings] read failed", error);
  }
}

/** One read at a time. A change told while a read runs reads once more after
 *  it; a reconnect while one runs needs nothing, that read answers after it. */
function load(changed: boolean): void {
  if (inflight) {
    if (changed) again = true;
    return;
  }
  inflight = read().finally(() => {
    inflight = null;
    if (again) {
      again = false;
      load(false);
    }
  });
}

function pushToDesktop(): void {
  desktopBridge()?.setKeybindings?.(keybindingDesktopPayload(getKeybindings().resolved));
}

/** Read the file once and follow its changes. Idempotent. */
export function startKeybindings(): void {
  if (started || typeof window === "undefined") return;
  started = true;
  // In the desktop App the menu's accelerators own the menu actions' keys.
  if (desktopBridge()) setMenuOwnedByShell(true);
  subscribeKeybindings(pushToDesktop);
  window.addEventListener("op:browser-connection", (event: Event) => {
    if ((event as CustomEvent<{ connected?: boolean }>).detail?.connected === false) missed = true;
  });
  // A reconnect is told to every topic with no keys: read again when a
  // change may have been lost while the socket was down.
  onChanged("settings", (keys) => {
    if (keys === null) {
      if (!missed) return;
      missed = false;
    }
    if (concernsKeybindings(keys)) load(keys !== null);
  });
  load(false);
}

/** Write changed entries (`null` removes one: back to the default). */
export async function saveKeybindings(changes: Record<string, string | string[] | null>): Promise<void> {
  const view = await jsonFetch<FileView>(KEYBINDINGS_URL, {
    method: "PUT",
    body: JSON.stringify({ changes }),
  });
  setBindings(view.overrides ?? {}, view.path ?? "");
}

/** Remove every entry of these actions. */
export async function resetKeybindings(ids: string[]): Promise<void> {
  await saveKeybindings(Object.fromEntries(ids.map((id) => [id, null])));
}
