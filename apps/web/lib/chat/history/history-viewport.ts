export interface HistoryAnchor { id: string; offset: number }

const followLocks = new Set<string>();

export function setFollowLock(scrollerKey: string, locked: boolean): void {
  if (!scrollerKey) return;
  if (locked) followLocks.add(scrollerKey);
  else followLocks.delete(scrollerKey);
}

export function isFollowLocked(scrollerKey: string): boolean {
  return followLocks.has(scrollerKey);
}

function escapeSelectorValue(value: string): string {
  if (typeof CSS !== "undefined" && typeof CSS.escape === "function") return CSS.escape(value);
  return value.replace(/["\\]/g, "\\$&");
}

function findRowById(area: HTMLElement, id: string): HTMLElement | null {
  const escaped = escapeSelectorValue(id);
  try {
    return area.querySelector<HTMLElement>(`[data-msg-slot="${escaped}"], [data-msg-id="${escaped}"]`);
  } catch {
    return Array.from(area.querySelectorAll<HTMLElement>("[data-msg-slot], [data-msg-id]"))
      .find((el) => (el.dataset.msgSlot || el.dataset.msgId) === id) ?? null;
  }
}

export function captureHistoryAnchor(area: HTMLElement): HistoryAnchor | null {
  if (area.clientHeight <= 0) return null;
  const top = area.getBoundingClientRect().top;
  const rows = area.querySelectorAll<HTMLElement>('[data-msg-slot], [data-msg-id]');
  for (const row of rows) {
    const rect = row.getBoundingClientRect();
    if (rect.height > 0 && rect.bottom > top) {
      const id = row.dataset.msgSlot || row.dataset.msgId;
      if (id) return { id, offset: rect.top - top };
    }
  }
  return null;
}
/** Move the area so the anchor's row stands where it was noted. */
export function placeAnchor(area: HTMLElement, anchor: HistoryAnchor): boolean {
  const row = findRowById(area, anchor.id);
  if (!row) return false;
  const moved = row.getBoundingClientRect().top - area.getBoundingClientRect().top - anchor.offset;
  if (moved) area.scrollTop += moved;
  return true;
}
/** Place the anchor and say the view was moved (use-message-viewport.ts). */
export function restoreHistoryAnchor(area: HTMLElement, anchor: HistoryAnchor): boolean {
  if (!placeAnchor(area, anchor)) return false;
  area.dispatchEvent(new Event('scroll'));
  return true;
}

/** A row wholly above the view changed height on its own (an image loaded,
 *  math was typeset). The chat area has no native scroll anchoring, so the
 *  view moves by the same amount, or what the reader is looking at jumps. A
 *  view at the end after a row shrank was already moved by the browser. */
export function holdViewBelow(row: HTMLElement, grew: number): void {
  const area = row.closest<HTMLElement>('.chat-area');
  if (!area || area.hasAttribute("data-width-settling") || (grew < 0 && area.scrollHeight - area.scrollTop - area.clientHeight < 2)) return;
  if (row.getBoundingClientRect().bottom <= area.getBoundingClientRect().top) area.scrollTop += grew;
}

export interface AreaRestoreState {
  area: HTMLElement;
  chatKey: string;
  anchor: HistoryAnchor | null;
  oldTop: number;
  oldHeight: number;
  /** True when this area was in the session viewport registry at capture. */
  fromRegistry: boolean;
}

export function captureAreaRestoreState(
  area: HTMLElement,
  chatKey: string,
  fromRegistry = false,
): AreaRestoreState {
  return {
    area,
    chatKey,
    anchor: captureHistoryAnchor(area),
    oldTop: area.scrollTop,
    oldHeight: area.scrollHeight,
    fromRegistry,
  };
}

function isCurrentChatArea(area: HTMLElement): boolean {
  return typeof document !== "undefined"
    && typeof document.getElementById === "function"
    && document.getElementById("chatArea") === area;
}

/** Restore only when this area still shows the captured session and chatKey. */
export function historyAreaStillOwned(
  cap: Pick<AreaRestoreState, "area" | "chatKey" | "fromRegistry">,
  liveRegistered: Map<HTMLElement, string> | undefined,
  owner: {
    sessionId: string;
    focusedSessionId: string | null;
    focusedChatKey: string | null;
  },
): boolean {
  const registeredKey = liveRegistered?.get(cap.area);
  if (registeredKey != null) return registeredKey === cap.chatKey;
  if (cap.fromRegistry) return false;
  if (!isCurrentChatArea(cap.area) || !cap.area.isConnected) return false;
  if (owner.focusedSessionId !== owner.sessionId) return false;
  return (owner.focusedChatKey ?? owner.sessionId) === cap.chatKey;
}

export function restoreAreaWindow(
  state: AreaRestoreState,
  direction: string,
  around?: string,
): void {
  const { area, anchor, oldTop, oldHeight, chatKey } = state;
  if (!area.isConnected) return;
  if (isFollowLocked(chatKey)) return;
  if (direction === "around" && around) {
    restoreHistoryAnchor(area, { id: around, offset: 0 });
  } else if (!anchor || !restoreHistoryAnchor(area, anchor)) {
    // Rows were added at one end: keep the reader's distance from the end
    // that stayed. A negative offset means the window no longer holds the
    // rows the reader was on (an expired snapshot renewed it at the newest
    // page, with nothing above them any more); the browser would clamp that
    // to 0 and show the oldest row of the new window, which reads as the
    // transcript jumping to the top. Show the end of what the window holds.
    const top = oldTop + area.scrollHeight - oldHeight;
    area.scrollTop = top < 0 ? area.scrollHeight : top;
    area.dispatchEvent(new Event("scroll"));
  }
}
