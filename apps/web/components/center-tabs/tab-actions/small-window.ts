"use client";

/**
 * A conversation in a small window that stays above other programs (desktop
 * App; apps/desktop/main/windows/small-window.js).
 *
 * A tab of this window moves there, with its draft and attachments, by the
 * same transfer as a tab dragged out of the strip; a conversation without a
 * tab here opens there. A small window that already shows the conversation
 * comes to the front instead. "Move to the main window" is the way back.
 */
import { buildTransferPayload } from "@/lib/desktop/desktop-bridge";
import type { DesktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { isSmallWindow } from "@/lib/desktop/small-window";
import { smallWindowsWith } from "@/lib/desktop/small-window-holders";
import { showToast } from "@/lib/format-utils/toast";
import { dragCoordinator, type TabDragSubject } from "@/lib/tabs/transfer/tab-drag-coordinator";
import { useSessionStore } from "@/lib/session-store";
import { findCenterTabGroup } from "@/lib/tabs/center-tab-groups";
import { useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import { openNewChat } from "@/lib/tabs/navigation/open-session";
import { cancelCoordinator, removeReleaseListener, snapshotTabDragSubject } from "./tab-drag-subject";

type Text = (en: string, zh: string) => string;

/** Prepare a tab's move to another window: the token main knows it by, or null when it cannot move now. */
export function prepareTabMove(subject: TabDragSubject, bridge: DesktopBridge): string | null {
  removeReleaseListener();
  cancelCoordinator();
  const payload = buildTransferPayload(subject, bridge.windowId);
  const token = (payload && bridge.tabTransfer.prepare(payload)) || null;
  if (!token) return null;
  dragCoordinator.prepare({ subject, transferToken: token, started: false, cancelled: false, committed: false });
  dragCoordinator.start();
  dragCoordinator.clear();
  return token;
}

/** The tab alone; its other panes stay together. */
function tabSubject(tab: CenterTab): TabDragSubject {
  const sourceGroup = findCenterTabGroup(useCenterTabs.getState().groups, tab.id);
  if (!sourceGroup) return { kind: "tab", tabIds: [tab.id] };
  return snapshotTabDragSubject({
    kind: "segment", tabIds: [tab.id], sourceGroup, memberIndex: sourceGroup.memberIds.indexOf(tab.id),
  });
}

/** Show a conversation in a small window. */
export async function openInSmallWindow(sessionId: string, bridge: DesktopBridge, text: Text): Promise<void> {
  const failed = () => showToast(text("The small window could not be opened.", "无法打开小窗口。"), { tone: "error" });
  try {
    const holders = smallWindowsWith(sessionId);
    if (holders.length && await bridge.openSmallWindow?.(sessionId, holders, true)) return;
    const state = useCenterTabs.getState();
    const tab = state.tabs.find((candidate) => candidate.kind === "session" && candidate.sessionId === sessionId);
    if (!tab) {
      if (!await bridge.openSmallWindow?.(sessionId, [])) failed();
      return;
    }
    const token = prepareTabMove(tabSubject(tab), bridge);
    if (!token) return failed();
    // A window that loses its last tab closes; this one stays, with a new chat.
    if (state.tabs.length === 1) openNewChat({ fresh: true });
    if (await bridge.tabTransfer.detach(token, true)) return;
    if (useCenterTabs.getState().tabs.some((candidate) => candidate.id === tab.id)) useCenterTabs.getState().setActive(tab.id);
    failed();
  } catch {
    failed();
  }
}

/** Move this small window's conversation into the main window; the window closes with its last one. */
export async function moveToMainWindow(bridge: DesktopBridge, text: Text): Promise<void> {
  const failed = () => showToast(text("The conversation could not be moved.", "无法移动此对话。"), { tone: "error" });
  const state = useCenterTabs.getState();
  const tab = state.tabs.find((candidate) => candidate.id === state.activeId);
  const token = tab && prepareTabMove(tabSubject(tab), bridge);
  if (!token) return failed();
  const onRejected = (event: Event) => {
    const detail = (event as CustomEvent<{ token?: string; reason?: string }>).detail;
    if (detail?.token !== token) return;
    stop();
    if (detail.reason !== "duplicate") return failed();
    // The main window has a tab of this conversation and shows it.
    if (tab.sessionId && useSessionStore.getState().composerDrafts[tab.sessionId]?.trim()) {
      showToast(text(
        "The main window already shows this conversation. Your unsent text stays in this window.",
        "主窗口中已打开此对话。你未发送的文字保留在此窗口中。",
      ));
      return;
    }
    const left = useCenterTabs.getState();
    if (left.tabs.length > 1) left.closeTab(tab.id);
    else bridge.closeWindow?.();
  };
  const stop = () => {
    window.removeEventListener("op-tab-transfer-rejected", onRejected);
    clearTimeout(timer);
  };
  window.addEventListener("op-tab-transfer-rejected", onRejected);
  // The move itself ends sooner: main gives up on it after 15 seconds.
  const timer = setTimeout(stop, 30_000);
  const handed = await bridge.tabTransfer.deliverToMain?.(token).catch(() => false);
  if (handed) return;
  stop();
  void bridge.tabTransfer.cancel(token);
  failed();
}

/** When the move under way began. A window takes a moment to appear, in which the shortcut can be pressed again. */
let movingSince = 0;

/** The action of the menus and the shortcut: open the conversation, or the open one, in a small window; in a small
 *  window, move the open one back. */
export async function runSmallWindowAction(bridge: DesktopBridge, sessionId: string | null, text: Text): Promise<void> {
  if (Date.now() - movingSince < 15_000) return;
  movingSince = Date.now();
  try {
    await act(bridge, sessionId, text);
  } finally {
    movingSince = 0;
  }
}

async function act(bridge: DesktopBridge, sessionId: string | null, text: Text): Promise<void> {
  if (isSmallWindow(bridge)) return moveToMainWindow(bridge, text);
  const state = useCenterTabs.getState();
  const active = state.tabs.find((tab) => tab.id === state.activeId);
  const id = sessionId ?? (active?.kind === "session" ? active.sessionId : null);
  if (id) return openInSmallWindow(id, bridge, text);
  showToast(text("Open a conversation first.", "请先打开一个对话。"));
}
