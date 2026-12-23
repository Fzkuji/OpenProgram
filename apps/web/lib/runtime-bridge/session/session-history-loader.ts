import { applyReadToView } from "@/lib/chat/transcript/apply-read";
import { flushSync } from 'react-dom';
import { rowsOfTurns } from '@/lib/chat/transcript/model/turn-rows';
import { holdsHistoryWindow, isKeptCurrent, registerSessionHistory, useSessionHistory, updateSessionHistory } from '@/lib/chat/history/session-history';
import { HistoryWindow, type HistoryDirection, type TurnWindow, type WireTurn } from '@/lib/chat/transcript/model/history-window';
import { captureHistoryAnchor, captureAreaRestoreState, historyAreaStillOwned, isFollowLocked, restoreAreaWindow } from '@/lib/chat/history/history-viewport';
import { editingIn } from '@/lib/chat/history/rows-in-use';
import { noteTakeLatest } from '@/lib/chat/history/chat-scroll';
import { clearHeights, retainRowHeights } from '@/lib/chat/history/message-window';
import { useSessionStore, type ChatMsg } from '@/lib/session-store';
import { useCenterTabs } from '@/lib/tabs/center-tabs-store';
import { flushTextFrames } from '@/lib/net/ws/text-frames';
import { showConversation } from '@/lib/net/ws/shown-conversations';
import { cancelViewReads, exclusiveSessionRead, requestSessionLoad } from './session-load';
import { wsRequest } from '@/lib/net/ws/ws-request';
import { getSocket } from "@/lib/net/ws/socket";
import { isLive } from "../../chat/transcript/model/row-status.ts";

const windows = new Map<string, HistoryWindow>();
const viewports = new Map<string, Map<HTMLElement, string>>();
// Fewer than the views the server keeps for a socket (MAX_SOCKET_VIEWS,
// transcript/publisher.py), so every retained window can keep paging. A
// conversation open in a tab is the one a reader comes back to: up to
// MAX_TAB_SESSIONS of those keep their window, so going back to one draws
// what was read and asks only for what is new. Others keep MAX_CACHED_SESSIONS.
const MAX_CACHED_SESSIONS = 4;
const MAX_TAB_SESSIONS = 10;

function sessionsInTabs(): Set<string> {
  const ids = new Set<string>();
  for (const tab of useCenterTabs.getState().tabs) {
    if (tab.kind === 'session' && tab.sessionId && !tab.draft) ids.add(tab.sessionId);
  }
  return ids;
}

export function registerHistoryViewport(id: string, area: HTMLElement, chatKey: string): () => void {
  const areas = viewports.get(id) ?? new Map<HTMLElement, string>();
  areas.set(area,chatKey); viewports.set(id,areas);
  const leave = showConversation(id);
  return () => { areas.delete(area); if (!areas.size) viewports.delete(id); leave(); trimHistoryWindows(); };
}

/** A split-view pane shows this session through its own windowed read. */
export function peerPresentsSession(id: string): boolean {
  for (const chatKey of viewports.get(id)?.values() ?? []) {
    if (chatKey.startsWith('peer:')) return true;
  }
  return false;
}

function trimHistoryWindows(protectedId?: string): void {
  if (windows.size <= MAX_CACHED_SESSIONS) return;
  const inTabs = sessionsInTabs();
  // Least recently read first; a conversation in no tab gives way before one in a tab.
  const order = [...windows.keys()];
  const candidates = [...order.filter(id => !inTabs.has(id)), ...order.filter(id => inTabs.has(id))];
  for (const id of candidates) {
    if (windows.size <= (inTabs.has(id) ? MAX_TAB_SESSIONS : MAX_CACHED_SESSIONS)) continue;
    if (id===protectedId || viewports.has(id) || id===useSessionStore.getState().currentSessionId
        || useSessionHistory.getState().pages[id]?.loading) continue;
    dropHistoryWindow(id);
    sendCloseView(id);
    applyReadToView(id,storeRows(id).filter(m=>isLive(m.status)),false);
    clearHeights(id);clearHeights(`peer:${id}`);
  }
}

// Removing a conversation or clearing the store releases every retained page.
useSessionStore.subscribe((state,previous)=>{
  for(const id of windows.keys()){
    if(previous.messageOrder[id] && !state.messageOrder[id]){
      dropHistoryWindow(id);
      clearHeights(id);clearHeights(`peer:${id}`);
    }
  }
});
function sendCloseView(id: string): void {
  const socket = getSocket();
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ action: 'close_view', session_id: id, view: id }));
  }
}

export function historyWindowOf(id: string): HistoryWindow | undefined {
  return windows.get(id);
}

/** Whether a viewport is showing this session, so losing its window needs a read. */
export function isViewShown(id: string): boolean {
  return viewports.has(id) || useSessionStore.getState().currentSessionId === id;
}

/** Retire this view's page reads before another visit can reuse its key. */
export function dropHistoryWindow(id: string): void {
  cancelViewReads(id);
  windows.delete(id);
  if (!useSessionHistory.getState().pages[id]) return;
  useSessionHistory.setState(s=>{const pages={...s.pages};delete pages[id];return {pages};});
}

/** A whole read of a view's newest page. A view this client still holds
 *  keeps the older pages it read before (HistoryWindow.renewLatest) while
 *  nothing of them can have changed unseen, so
 *  opening a conversation again does not page them in again; true then,
 *  and the view's rows are the window's, not only the page's. */
export function seedTurnWindow(id: string, turns: WireTurn[], window: TurnWindow): boolean {
  const held = windows.get(id);
  windows.delete(id);
  const renewed = !!held && holdsHistoryWindow(useSessionHistory.getState().pages[id])
    && (window.joins || isKeptCurrent(id)) && held.renewLatest(turns, window);
  const historyWindow = renewed ? held! : new HistoryWindow();
  if (!renewed) historyWindow.addTurns(turns, window, 'latest');
  windows.set(id, historyWindow);
  trimHistoryWindows(id);
  return renewed;
}

/** Seed a view from a whole read of its newest page and register its
 *  history; returns the rows the view shows: the read's own, and on a
 *  renewed window also the held rows of its older pages. */
export function seedWholeRead(id: string, turns: WireTurn[], window: TurnWindow): ChatMsg[] {
  const served = rowsOfTurns(turns);
  if (!seedTurnWindow(id, turns, window)) {
    const { first, last } = windows.get(id)?.history ?? {};
    registerSessionHistory(id, { ...window, first, last });
    return served;
  }
  const historyWindow = windows.get(id)!;
  const held = historyWindow.history;
  registerSessionHistory(id, { ...window, ...held });
  const incoming = new Map(served.map(row => [row.id, row]));
  const current = useSessionStore.getState().rowsByView[id] ?? {};
  return historyWindow.rowIds.flatMap(rowId => {
    const row = incoming.get(rowId) ?? current[rowId];
    return row ? [row] : [];
  });
}
export async function loadOlderSessionHistory(id: string): Promise<void> {
  await loadSessionHistoryWindow(id, 'older');
}

function readingAnchor(id: string): string | undefined {
  const area = viewports.get(id)?.keys().next().value
    ?? (useSessionStore.getState().currentSessionId === id ? document.getElementById('chatArea') : null);
  return area ? captureHistoryAnchor(area)?.id : undefined;
}
/** Re-read around what the reader sees, or the newest page when no transcript is on screen. */
export async function retrySessionHistory(id: string): Promise<boolean> {
  const anchor = readingAnchor(id);
  return anchor ? loadSessionHistoryWindow(id, 'around', anchor) : loadSessionHistoryWindow(id, 'latest');
}

/** Network and data coordination. All viewport operations live in history-viewport. */
export async function loadSessionHistoryWindow(id: string, direction: HistoryDirection, around?: string, options?: { isCurrent: () => boolean }): Promise<boolean> {
  if (options && !options.isCurrent()) return false;
  const expected = useSessionHistory.getState().pages[id];
  const navigating = direction === 'latest' || direction === 'around';
  if (!expected || (expected.loading && !navigating)
      || (direction === 'older' && !expected.before) || (direction === 'newer' && !expected.after)) return false;
  const socket = getSocket();
  if (!socket || socket.readyState !== WebSocket.OPEN) {
    updateSessionHistory(id, expected.generation, {error: true});
    return false;
  }
  // Keep exactly one pending navigation with the connection that received it.
  // Re-read the cursor at dispatch, but never cross a reload or a reconnect.
  return exclusiveSessionRead(id, async (signal) => {
    const current = useSessionHistory.getState().pages[id];
    if (!current || current.generation !== expected.generation || current.loading
      || socket !== getSocket() || socket.readyState !== WebSocket.OPEN
      || (options && !options.isCurrent())) return false;
    return loadTurnPage(id, direction, around, options, current, socket, signal);
  }, false, navigating);
}

function restoreViewports(id: string, direction: HistoryDirection, around: string | undefined, captures: ReturnType<typeof captureAreaRestoreState>[], liveIds: Set<string>): void {
  const liveRegistered = viewports.get(id);
  for (const cap of captures) {
    retainRowHeights(cap.chatKey, liveIds);
    if (direction === 'latest') {
      // The newest page replaced this viewport's window. A Jump or a send
      // that asked for it holds the follow lock and places the view itself;
      // a renewal or a retry did not, so hand the placement to the stick
      // hook as a take-latest note (the loader never pins the view), or the
      // reader is left wherever the browser clamped the old offset.
      if (!isFollowLocked(cap.chatKey)) noteTakeLatest({ sessionId: id, scrollerKey: cap.chatKey, turnSeed: '' });
      continue;
    }
    if (historyAreaStillOwned(cap, liveRegistered, {
      sessionId: id,
      focusedSessionId: useSessionStore.getState().currentSessionId,
      focusedChatKey: useSessionStore.getState().activeChatKey,
    })) {
      restoreAreaWindow(cap, direction, around);
    }
  }
}

function storeRows(id: string): ChatMsg[] {
  const store = useSessionStore.getState();
  const rows = store.rowsByView[id] ?? {};
  return (store.messageOrder[id] ?? []).map(mid => rows[mid]).filter(Boolean);
}

function restoreCaptures(id: string) {
  const registered = viewports.get(id);
  const captures = registered
    ? [...registered.entries()].map(([area, chatKey]) => captureAreaRestoreState(area, chatKey, true))
    : [];
  if (!captures.length && useSessionStore.getState().currentSessionId === id) {
    const area = document.getElementById('chatArea');
    if (area) captures.push(captureAreaRestoreState(area, useSessionStore.getState().activeChatKey ?? id, false));
  }
  return captures;
}

/** One page of turns on protocol 3. The server parks a session's updates while
 *  the reply is sent, so the page's rows are current; rows outside it stay. */
async function loadTurnPage(
  id: string, direction: HistoryDirection, around: string | undefined, options: { isCurrent: () => boolean } | undefined,
  expected: ReturnType<typeof useSessionHistory.getState>['pages'][string], socket: WebSocket, signal: AbortSignal,
): Promise<boolean> {
  updateSessionHistory(id, expected.generation, { loading: true, loadingDirection: direction, error: false });
  const field = direction === 'older' ? {history_before: expected.before}
    : direction === 'newer' ? {history_after: expected.after}
    : direction === 'around' ? {history_around: around} : {history_latest: true};
  type TurnReply = {id: string; turns?: WireTurn[]; window?: TurnWindow; error_code?: string};
  const page = await wsRequest<TurnReply>('load_session', {session_id:id, ...field}, 'session_history_page', {requestId:true, signal}, 15000);
  if (useSessionHistory.getState().pages[id]?.generation !== expected.generation) return false;
  if (signal.aborted) {
    // Its view was closed or shows another branch: nothing failed.
    updateSessionHistory(id, expected.generation, {loading:false, loadingDirection:null});
    return false;
  }
  if (getSocket() !== socket) {
    updateSessionHistory(id, expected.generation, {loading:false, loadingDirection:null, error:true});
    return false;
  }
  if (page?.error_code === 'cursor_not_on_branch') {
    // The branch moved away from this cursor: read the chat again, once.
    updateSessionHistory(id, expected.generation, {loading:false, loadingDirection:null});
    requestSessionLoad({action:'load_session', session_id:id}, true);
    return false;
  }
  if (!page || page.id !== id || !page.window || !Array.isArray(page.turns)) {
    updateSessionHistory(id, expected.generation, {loading:false, loadingDirection:null, error:true});
    return false;
  }
  if (options && !options.isCurrent()) {
    updateSessionHistory(id, expected.generation, {loading:false, loadingDirection:null});
    return false;
  }
  const captures = restoreCaptures(id);
  const historyWindow = windows.get(id) ?? new HistoryWindow();
  const known = new Set(historyWindow.rowIds);
  if (!historyWindow.addTurns(page.turns, page.window, direction, direction === 'around' ? around : captures[0]?.anchor?.id)) {
    updateSessionHistory(id, expected.generation, {loading:false, loadingDirection:null});
    return false;
  }
  windows.delete(id); windows.set(id, historyWindow);
  flushTextFrames();
  showWindow(id, expected.generation, { historyWindow, known, captures, direction, around, incoming: rowsOfTurns(page.turns) });
  trimHistoryWindows(id);
  return true;
}

/** The view's rows after its window changed: the window's own, and the rows
 *  beside them it does not name, each on the side it was on. Those are rows
 *  it never named (a send not answered yet) and running ones whose turn it
 *  let go; a running row it let go leaves once it has finished. */
function rowsOfWindow(id: string, historyWindow: HistoryWindow, known: ReadonlySet<string>, incoming: ChatMsg[]): ChatMsg[] {
  const current = storeRows(id);
  const byId = new Map([...current, ...incoming].map(row => [row.id, row]));
  const named = historyWindow.rowIds;
  const inWindow = new Set(named);
  const leftBefore = (row: ChatMsg) => known.has(row.id) || historyWindow.outlived.has(row.id);
  const first = current.findIndex(row => inWindow.has(row.id));
  const beside = current
    .map((row, at) => ({ row, before: at < first }))
    .filter(({ row }) => !inWindow.has(row.id) && (isLive(row.status) || !leftBefore(row)))
    .slice(-50);
  historyWindow.outlived = new Set(beside.filter(({ row }) => leftBefore(row)).map(({ row }) => row.id));
  return [
    ...beside.filter(({ before }) => before).map(({ row }) => row),
    ...named.flatMap(rowId => byId.get(rowId) ?? []),
    ...beside.filter(({ before }) => !before).map(({ row }) => row),
  ];
}

/** Draw a window that gained or lost pages in one commit, and put each
 *  viewport back on the row it was on. */
function showWindow(id: string, generation: number, change: {
  historyWindow: HistoryWindow; known: ReadonlySet<string>; captures: ReturnType<typeof captureAreaRestoreState>[];
  direction: HistoryDirection; around?: string; incoming?: ChatMsg[];
}): void {
  const { historyWindow, direction } = change;
  const rows = rowsOfWindow(id, historyWindow, change.known, change.incoming ?? []);
  const whole = direction === 'around' || direction === 'latest';
  const { revision, stamp, ...history } = historyWindow.history ?? { head_id: null, before: null };
  // Only a full window replacement moves the view's cursor.
  const cursor = whole ? { revision, stamp, isBehind: false } : {};
  flushSync(() => {
    applyReadToView(id, rows, whole);
    updateSessionHistory(id, generation, {...history, ...cursor, loading:false, loadingDirection:null, error:false});
  });
  restoreViewports(id, direction, change.around, change.captures, new Set(rows.map(row => row.id)));
}

const trimming = new Set<string>();

/** Turns that arrive live fill the window as turns that are read do, and it
 *  gives up the same pages (HistoryWindow.evict). It does so in a task of
 *  its own, when the update that filled it is drawn: the view then stands
 *  where the reader or the following left it, and what goes is off screen. */
export function trimGrownWindow(id: string): void {
  if (!windows.get(id)?.isOver || trimming.has(id)) return;
  trimming.add(id);
  setTimeout(() => {
    trimming.delete(id);
    const historyWindow = windows.get(id);
    const page = useSessionHistory.getState().pages[id];
    // A page being read lands in this window and trims it.
    if (!historyWindow?.isOver || !page || page.loading) return;
    flushTextFrames();
    const captures = restoreCaptures(id);
    // What the reader is writing in an old message would go with its row.
    if (captures.some(({ area }) => editingIn(area))) return;
    const known = new Set(historyWindow.rowIds);
    historyWindow.evict('newer', captures.flatMap(cap => cap.anchor ? [cap.anchor.id] : []));
    showWindow(id, page.generation, { historyWindow, known, captures, direction: 'newer' });
  }, 0);
}
