import { useCenterTabs } from '../center-tabs-store';
import { desktopBridge } from '../../desktop/desktop-bridge';
import { jsonFetch } from '../../net/fetch-client';
import { ingestBrowserResource, type BackendResource } from '../../chat/resources/session-resources';
import type { TabDragSubject } from './tab-drag-coordinator';
import { useSessionStore } from '../../session-store';
import { showToast } from '../../format-utils/toast';
import { translateText } from '../../i18n';

/** A split tab can carry its single webpage into Resources without attaching
 * the conversation itself. Multiple webpages require an individual pane drag. */
export function resourceDropTabId(subject: TabDragSubject): string | null {
  const pages = useCenterTabs.getState().tabs.filter(tab =>
    subject.tabIds.includes(tab.id) && tab.kind === 'web');
  return pages.length === 1 ? pages[0].id : null;
}

export type CachedResourceDropTarget = { element: HTMLElement; rect: DOMRect };

export function collectResourceDropTargets(subject: TabDragSubject): CachedResourceDropTarget[] | null {
  if (!desktopBridge() || !resourceDropTabId(subject)) return null;
  const out: CachedResourceDropTarget[] = [];
  for (const el of document.querySelectorAll<HTMLElement>('[data-resource-drop-session]')) {
    if (!el.dataset.resourceDropSession) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) out.push({ element: el, rect });
  }
  return out;
}

export function hitResourceDropTargets(targets: readonly CachedResourceDropTarget[] | null | undefined, x: number, y: number): HTMLElement | null {
  if (!targets?.length) return null;
  for (const { element, rect } of targets) {
    if (element.isConnected && x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom) return element;
  }
  return null;
}

/** Pointer capture keeps event.target on the tab; hit-test the visible target instead. */
export function resourceDropTarget(subject: TabDragSubject, x: number, y: number): HTMLElement | null {
  return hitResourceDropTargets(collectResourceDropTargets(subject), x, y);
}

export async function attachWebTabResource(tabId: string, sessionId: string): Promise<void> {
  const bridge = desktopBridge();
  const tab = useCenterTabs.getState().tabs.find(tab => tab.id === tabId && tab.kind === 'web');
  if (!bridge || !tab) throw new Error('page_unavailable');
  const result = await jsonFetch(`/api/session/${encodeURIComponent(sessionId)}/resources/attach-web`, {
    method: 'POST', body: JSON.stringify({ window_id: bridge.windowId, tab_id: tabId }),
  }) as { items: BackendResource[] };
  if (!Array.isArray(result.items) || !result.items.some(row => row.tab_id === tabId && row.conversation_session_id === sessionId)) {
    throw new Error('attachment_unconfirmed');
  }
  for (const row of result.items) ingestBrowserResource(row, sessionId);
}

/** Both drag entries wait for the native lock and report the actual result. */
export async function dropWebTabResource(tabId: string, sessionId: string, transferToken?: string): Promise<boolean> {
  try {
    if (transferToken && !await desktopBridge()?.tabTransfer.cancel(transferToken)) {
      throw new Error('transfer_unavailable');
    }
    await attachWebTabResource(tabId, sessionId);
    // Do not switch an unrelated conversation's panel if the user navigated
    // elsewhere while the native Page association was pending.
    if ([...document.querySelectorAll<HTMLElement>('[data-resource-drop-session]')]
      .some(el => el.dataset.resourceDropSession === sessionId)) {
      useSessionStore.getState().setRightDockView('resources');
      useSessionStore.getState().setRightDockOpen(true);
    }
    showToast(translateText('Webpage added to Resources', '网页已添加到资源'));
    return true;
  } catch {
    showToast(translateText('Could not attach webpage. Try again.', '网页添加失败，请重试。'), { tone: 'error' });
    return false;
  }
}
