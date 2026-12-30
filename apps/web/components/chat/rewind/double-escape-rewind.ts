/**
 * Double-Escape (`Esc Esc` within 400 ms) shortcut for opening RewindPicker.
 * Synchronous guards run directly inside keydown; `rewind-actions` is loaded
 * on demand only when the second Escape actually triggers.
 */
import { useRewindStore } from "@/lib/chat/rewind/rewind-store";
import { useSessionStore } from "@/lib/session-store";

type RewindActionsModule = Pick<typeof import("@/lib/chat/rewind/rewind-actions"), "openRewindPicker">;
let rewindActionsLoad: Promise<RewindActionsModule> | null = null;

/** Load `rewind-actions` on demand, clearing the cached promise on error so a
 *  transient chunk-load failure never permanently disables `Esc Esc`. */
export function loadRewindActions(
  importer: () => Promise<RewindActionsModule> = () => import("@/lib/chat/rewind/rewind-actions"),
): Promise<RewindActionsModule> {
  if (!rewindActionsLoad) {
    rewindActionsLoad = Promise.resolve().then(importer).catch((error) => {
      rewindActionsLoad = null;
      throw error;
    });
  }
  return rewindActionsLoad;
}

const REWIND_LAYER = [
  "dialog[open]",
  "[role='dialog']",
  "[role='alertdialog']",
  "[role='menu']",
  "[role='listbox']",
  "[data-radix-popper-content-wrapper]",
  "[data-slot$='-content']",
  "[data-question-card]",
  "[data-decision]",
].join(",");

/** Two bare Escape presses within this window open RewindPicker. */
export const DOUBLE_ESCAPE_WINDOW_MS = 400;

export interface DoubleEscapeState {
  lastAt: number;
}

export type EscapeKeyLike = Pick<
  KeyboardEvent,
  "key" | "code" | "metaKey" | "ctrlKey" | "altKey" | "shiftKey" | "repeat" | "defaultPrevented"
> & { isComposing?: boolean };

const visibleLayer = (el: Element): boolean =>
  el.getClientRects().length > 0
  && el.getAttribute("data-state") !== "closed"
  && !el.closest("[aria-hidden='true'],[inert],[data-state='closed']");

function isEditableElement(el: Element): boolean {
  if (el.matches("input,textarea,select")) return true;
  const host = el.closest("[contenteditable]");
  if (host) {
    const raw = host.getAttribute("contenteditable");
    return raw !== null && raw.toLowerCase() !== "false";
  }
  return Boolean((el as HTMLElement).isContentEditable);
}

/** Whether `Esc Esc` rewind may observe a bare Escape key: yields whenever any
 *  modal, popover, menu, listbox, slash menu, approval/question card, voice
 *  session, or non-composer editable input is open/focused. */
export function rewindEscapeKeyFree(page: Document = document): boolean {
  if (
    page.body?.classList?.contains("slash-menu-open")
    || page.querySelector("[data-composer-box][data-voice]")
    || [...page.querySelectorAll(REWIND_LAYER)].some(visibleLayer)
  ) {
    return false;
  }
  const at = page.activeElement;
  return !(
    at
    && at !== page.body
    && !at.closest("[data-composer-input]")
    && isEditableElement(at)
  );
}

/** Full state + DOM readiness check for double-Escape rewind. */
export function canTriggerDoubleEscapeRewind(options: {
  sessionId: string | null;
  chat: string | null;
  active: boolean;
  talks: boolean;
  page?: Document;
}): boolean {
  const { sessionId, chat, active, talks, page = document } = options;
  if (!active || !talks || !sessionId) return false;
  const s = useSessionStore.getState();
  const rw = useRewindStore.getState();
  const key = chat ?? sessionId;
  if (
    s.wsStatus === "closed"
    || s.runningTasks?.[sessionId]
    || (chat && s.runningTasks?.[chat])
    || s.conversations?.[sessionId]?.archived
    || rw.picker
    || rw.flow
    || rw.uploading?.[sessionId]
    || (s.composerDrafts?.[key] ?? "").trim()
    || (s.pendingDecisions ?? []).some((d) => d.sessionId === sessionId || d.sessionId === chat)
  ) {
    return false;
  }
  const at = page.activeElement;
  const box = at?.closest?.("[data-composer-input]")
    ?? (page.querySelector("[data-composer-key]")
      ? [...page.querySelectorAll<HTMLElement>("[data-composer-key]")]
        .find((n) => n.dataset.composerKey === key)
        ?.querySelector("[data-composer-input]")
      : page.querySelector("[data-composer-input]"));
  if (box && ((box as HTMLTextAreaElement).value ?? box.textContent ?? "").trim()) return false;
  return rewindEscapeKeyFree(page);
}

/** State machine for double-Escape (`Esc Esc` within `windowMs`). Any non-Esc
 *  key, prevented Esc, modifier Esc, repeat Esc, or guarded state resets the
 *  pending first tap so stream cancel / dialog dismissal never pairs with a
 *  subsequent Esc. */
export function evaluateDoubleEscape(
  state: DoubleEscapeState,
  event: EscapeKeyLike,
  canTrigger: () => boolean,
  now: number = Date.now(),
  windowMs: number = DOUBLE_ESCAPE_WINDOW_MS,
): boolean {
  if (
    (event.key !== "Escape" && event.code !== "Escape")
    || event.defaultPrevented
    || event.repeat
    || event.isComposing
    || event.metaKey
    || event.ctrlKey
    || event.altKey
    || event.shiftKey
    || !canTrigger()
  ) {
    state.lastAt = 0;
    return false;
  }
  if (state.lastAt > 0 && now - state.lastAt <= windowMs) {
    state.lastAt = 0;
    return true;
  }
  state.lastAt = now;
  return false;
}

/** Open RewindPicker on double-Escape, loading `rewind-actions` lazily and
 *  clearing the cached promise if chunk loading fails so a retry recovers. */
export function triggerDoubleEscapeRewindOpen(
  sessionId: string,
  onOpenRewind?: (sessionId: string) => void,
  loader: () => Promise<RewindActionsModule> = loadRewindActions,
): Promise<boolean> {
  if (onOpenRewind) {
    onOpenRewind(sessionId);
    return Promise.resolve(true);
  }
  return loader().then(
    (m) => {
      m.openRewindPicker(sessionId);
      return true;
    },
    () => false,
  );
}

/** Handle a window keydown event for double-Escape rewind synchronously. */
export function handleDoubleEscapeKeydown(
  state: DoubleEscapeState,
  event: KeyboardEvent,
  options: {
    sessionId: string;
    chat: string | null;
    active: boolean;
    talks: boolean;
    onOpenRewind?: (sessionId: string) => void;
    loadActions?: () => Promise<RewindActionsModule>;
    now?: number;
  },
): boolean {
  if (!evaluateDoubleEscape(state, event, () => canTriggerDoubleEscapeRewind(options), options.now)) {
    return false;
  }
  event.preventDefault();
  void triggerDoubleEscapeRewindOpen(options.sessionId, options.onOpenRewind, options.loadActions);
  return true;
}
