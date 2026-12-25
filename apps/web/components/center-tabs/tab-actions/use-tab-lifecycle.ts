"use client";

/**
 * Session ↔ tab synchronisation and the tab open/close animation lifecycle.
 *
 * Session tabs are bookmarks over the singleton chat surface, so every
 * activation path (left sidebar, deep link, chat_ack of a new chat) has to
 * converge here: this hook upserts + focuses the matching tab, renames tabs
 * when their conversation title changes, reaps tabs whose conversation was
 * just deleted, and owns the enter/exit animation bookkeeping
 * (`enteringIds` / `closingIds`) that the strip renders from.
 */
import { preloadSession } from "@/lib/tabs/navigation/preload-session";
import { registerShortcut } from "@/lib/keybindings/registry";
import { useEffect, useRef, useState } from "react";
import { usePathname } from "next/navigation";
import { useAppRouter } from "@/lib/nav/use-app-router";

import { useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { findCenterTabGroup } from "@/lib/tabs/center-tab-groups";
import { openOverview } from "@/lib/tabs/canvas/canvas-overview";
import { captureVisiblePanes } from "@/lib/tabs/canvas/window-snapshots";
import { canvasPaneFrame, captureCanvasTransition } from "@/lib/tabs/canvas/canvas-transition";
import { hideHeldFilePane, holdFilePane, releaseFilePane } from "@/lib/tabs/panes/held-file-panes";
import { useSessionStore } from "@/lib/session-store";
import { conversationChanges, tableVersion, type ConversationTable } from "@/lib/session-store/conversation-table";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { discardFileDraftsBeforeClose, flushFileDocumentsBeforeClose, hasDocumentDraftsForPath } from "@/lib/files/drafts/file-drafts";
import { chooseAction } from "@/components/ui/confirm-dialog";
import { deleteAttachments } from "@/components/chat/composer/attach/attach-idb";
import {
  draftChannelChoiceHost,
  dropDraftChannelChoice,
} from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { pushPath } from "@/lib/nav/shallow-nav";
import { afterNextPaintLatest } from "@/lib/nav/after-paint";
import { navigate } from "@/lib/nav/navigate";
import { mapTabPages } from "@/lib/tabs/navigation/page-history";
import { sessionHistory } from "@/lib/tabs/navigation/session-history";
import { cancelTabRouteNavigation, navigateTabRoute } from "@/lib/tabs/navigation/route";
import { openNewChat, openNewPrivateChat } from "@/lib/tabs/navigation/open-session";
import { useSmallWindowAction } from "@/lib/desktop/small-window";
import { TAB_SHORTCUT_ACTIONS, tabForShortcut, type TabShortcut } from "@/lib/tabs/navigation/tab-shortcuts";
import { useTranslation } from "@/lib/i18n";
import { selectTabsReadyForHumanClose } from "@/lib/browser/control/browser-control";
import { documentControllers } from "@/lib/files/document/document-controller";
import { applicationRequest } from "@/lib/net/applications";
import { showToast } from "@/lib/format-utils/toast";
import { toggleUnread } from "@/lib/prefs/recents-view";

export function isChatRoute(pathname: string) {
  return pathname === "/chat" || pathname.startsWith("/s/");
}

/** The conversations the open tabs show or can go back to. */
function tabConversations(): Set<string> {
  const ids = new Set<string>();
  for (const tab of useCenterTabs.getState().tabs) {
    mapTabPages(tab, (page) => {
      if (page.kind === "session") for (const { sessionId } of sessionHistory(page).entries) if (sessionId) ids.add(sessionId);
      return page;
    });
  }
  return ids;
}

export interface TabLifecycleOptions {
  /** Cancel any in-flight drag before a close mutates the strip. */
  cancelDrag(): void;
  /** Active tab id — a click on the already-active session tab bumps the
   *  activation request so it can recover from another route. */
  activeId: string | null;
  setFocusedTabId(tabId: string | null): void;
  /** Mark a tab as the active one in the strip before it is (null: show the
   *  store's). A click marks its tab in its own frame; the switch follows
   *  once that frame is painted (lib/nav/after-paint.ts). */
  showActive(tabId: string | null): void;
  /** Pin the surviving tabs to their current widths (Chrome's close-with-
   *  the-mouse freeze). Only the mouse close path calls this. */
  freezeWidthsForMouseClose(closeTarget?: EventTarget | null): void;
  /** Drop any width freeze so the strip reflows normally again. */
  releaseFrozenWidths(): void;
}

export function useTabLifecycle({
  cancelDrag,
  activeId,
  setFocusedTabId,
  showActive,
  freezeWidthsForMouseClose,
  releaseFrozenWidths,
}: TabLifecycleOptions) {
  const router = useAppRouter();
  const pathname = usePathname();
  const { text } = useTranslation();

  const tabs = useCenterTabs((s) => s.tabs);
  const setActive = useCenterTabs((s) => s.setActive);
  const openSessionTab = useCenterTabs((s) => s.openSessionTab);
  const openNewTabPage = useCenterTabs((s) => s.openNewTabPage);
  const closeTab = useCenterTabs((s) => s.closeTab);
  const renameSessionTab = useCenterTabs((s) => s.renameSessionTab);

  const activeSession = tabs.find(tab => tab.id === activeId);
  const activeSessionId = activeSession?.sessionId;
  const activeSessionDraft = activeSession?.draft;
  const [sessionActivationRequest, setSessionActivationRequest] = useState(0);
  // A drag or cancellation suppresses its follow-up click once.
  const suppressedClickRef = useRef<string | null>(null);

  // Session activation → upsert/focus its tab. The draft tab morphs
  // into the real session tab in place when chat_ack assigns an id
  // (and, browser-style, an active draft/new-tab page is "navigated"
  // by a sidebar session click).
  useEffect(() => {
    if (!isChatRoute(pathname)) return;
    const currentSessionId = useSessionStore.getState().currentSessionId;
    const centerTabs = useCenterTabs.getState();
    const activeTab = centerTabs.tabs.find((t) => t.id === centerTabs.activeId);
    // Only pathname changes enter this effect. Intermediate session-store
    // updates and ACKs cannot reverse an active tab's navigation.
    // 会话 id 以路由为准：关 tab 后 activateSession 推新路由时，pathname
    // 和 currentSessionId 分两次渲染更新 —— 若用 currentSessionId，中间那
    // 帧会把刚关掉的会话 tab 重新插回来（"关一个弹回一个"）。路由是唯一
    // 不滞后的真值。
    if (pathname.startsWith("/s/")) {
      const sid = decodeURIComponent(pathname.slice("/s/".length));
      const title = useSessionStore.getState().conversations[sid]?.title ?? "";
      openSessionTab(sid, title);
    } else if (currentSessionId && activeTab?.kind === "session" && !activeTab.draft) {
      // /chat 且 chat_ack 已分配 id → 草稿 tab 原地转正。
      const title =
        useSessionStore.getState().conversations[currentSessionId]?.title ?? "";
      openSessionTab(currentSessionId, title);
    } else if (activeTab?.kind === "session" && activeTab.draft && activeTab.sessionId) {
      useSessionStore.getState().setCurrentDraft(activeTab.sessionId);
    }
    // An empty /chat route stays empty until the user opens a tab.
  }, [pathname, openSessionTab]);

  // 退场动画按 id 维持，标题/dirty 等 immutable 更新不能取消关闭；同时
  // 保存开始关闭时的实例，标题/dirty 等 immutable 更新不能取消关闭。
  const closingInstances = useRef<Map<string, CenterTab>>(new Map());
  const [closingIds, setClosingIds] = useState<Set<string>>(new Set());
  useEffect(() => {
    const invalid: string[] = [];
    for (const id of closingInstances.current.keys()) {
      const current = tabs.find((tab) => tab.id === id);
      if (!current) {
        invalid.push(id);
      }
    }
    if (invalid.length === 0) return;
    for (const id of invalid) closingInstances.current.delete(id);
    setClosingIds((prev) => {
      const next = new Set(prev);
      for (const id of invalid) next.delete(id);
      return next;
    });
  }, [tabs]);
  // 入场动画：上一次提交后的 tab id 集合。本次渲染里不在集合中的 = 新增，
  // 挂 .tabEnter 播"从 0 长宽、挤开邻居"的动画；首次渲染（null）不播。
  // tab 总数没变多 = NTP 原地变身（id 换了但位置复用，如空 tab 上点侧栏
  // 会话），不是真追加 —— 也不播，避免原地弹一下。
  const prevTabIds = useRef<Set<string> | null>(null);
  const enteringIds =
    prevTabIds.current === null || tabs.length <= prevTabIds.current.size
      ? new Set<string>()
      : new Set(tabs.filter((t) => !prevTabIds.current!.has(t.id)).map((t) => t.id));
  useEffect(() => {
    prevTabIds.current = new Set(tabs.map((t) => t.id));
  }, [tabs]);
  // Title changes → rename tabs (covers renames + first-message titles).
  // Same pass reaps zombie tabs: a session tab whose conversation was
  // JUST removed from the list (sidebar delete / clear-all) would
  // otherwise linger with a dead navigation target. Reap only ids that
  // were in the table and are gone now — a merely stale localStorage
  // restore or a not-yet-loaded list must not close tabs. The strip draws
  // none of this, so it listens to the table and never renders for it.
  useEffect(() => {
    let table: ConversationTable = {};
    let version = 0;
    let queued = false;
    let left = false;
    const follow = () => {
      queued = false;
      if (left) return;
      const now = useSessionStore.getState().conversations;
      const changes = now === table ? conversationChanges(table, version) : null;
      const gone = changes ? changes.filter((change) => !change.after).map((change) => change.id)
        : Object.keys(table).filter((id) => !(id in now));
      for (const id of gone) if (!(id in now)) useCenterTabs.getState().removeSessionFromHistory(id);
      if (!changes || changes.some(({ before, after }) => after && after.title !== before?.title)) {
        for (const id of tabConversations()) if (now[id]?.title) renameSessionTab(id, now[id].title);
      }
      table = now;
      version = tableVersion(now);
    };
    follow();
    // After the write that called, which may still be moving the tabs itself.
    const off = useSessionStore.subscribe((state) => {
      if (queued || (state.conversations === table && tableVersion(table) === version)) return;
      queued = true;
      queueMicrotask(follow);
    });
    return () => { left = true; off(); };
  }, [renameSessionTab]);

  /** Navigate the live chat to a session tab's conversation — the
   *  exact call path sessions-list uses (router.push on /s/<id>). */
  function activateSession(tab: CenterTab) {
    if (tab.draft && tab.sessionId) {
      newSession(tab.sessionId);
      return;
    }
    if (tab.sessionId) {
      if (pathname !== "/s/" + tab.sessionId) {
        pushPath("/s/" + tab.sessionId);
      }
    } else if (pathname !== "/chat") {
      router.push("/chat"); // draft tab → new-chat route (resets in place)
    }
  }

  // Active center-tab focus is the single session-navigation trigger. Store
  // imports and close fallback converge on activeId; clicking the already
  // active session increments the request so it can recover from another route.
  const activationMounted = useRef(false);
  useEffect(() => {
    if (!activationMounted.current) {
      activationMounted.current = true;
      // Initial mount on a deep link (/skills/x, /settings/…, /s/<id>):
      // the persisted active session tab must NOT hijack the route the
      // user actually opened — /s/<id> deep links included; the
      // pathname-watcher effect adopts that session into a tab instead.
      // Later activeId changes are real user tab switches and navigate
      // as before.
      if (!isChatRoute(pathname) || pathname.startsWith("/s/")) return;
    }
    const route = useCenterTabs.getState().navigationRoute;
    const tab = useCenterTabs.getState().tabs.find(
      (candidate) => candidate.id === activeId,
    );
    cancelTabRouteNavigation(route ?? (tab?.kind === "session" && tab.sessionId && !tab.draft
      ? "/s/" + tab.sessionId : "/chat"));
    if (route) { navigateTabRoute(route); return; }
    if (tab?.kind === "session") activateSession(tab);
    else if (tab?.kind === "ntp") {
      useSessionStore.getState().setCurrentConv(null);
      pushPath("/chat");
    } else if (tab && !isChatRoute(pathname)) {
      pushPath("/chat");
    }
    // Route changes are results of activation, not new activation requests.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeId, activeSessionId, activeSessionDraft, sessionActivationRequest]);

  useEffect(() => {
    setFocusedTabId(activeId);
    // setFocusedTabId is a stable setState setter.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeId]);

  /** Activate on click after release; a completed or cancelled drag consumes it. */
  function onTabClickFromPointer(tab: CenterTab) {
    if (suppressedClickRef.current === tab.id) {
      suppressedClickRef.current = null;
      return;
    }
    suppressedClickRef.current = null;
    onTabClick(tab);
  }

  /** Mark the tab at once and switch to it once that mark is on screen.
   *  Switching draws what the tab shows (a whole conversation, a file
   *  viewer); done in the click's render, the tab lit only after all of it
   *  was drawn. Of quick clicks only the newest is switched to. */
  function onTabClick(tab: CenterTab) {
    showActive(tab.id);
    setFocusedTabId(tab.id);
    afterNextPaintLatest("center-tab-switch", () => {
      switchToTab(tab.id);
      showActive(null);
    });
  }

  function switchToTab(tabId: string) {
    const centerTabs = useCenterTabs.getState();
    const tab = centerTabs.tabs.find((candidate) => candidate.id === tabId);
    if (!tab) return;
    // The transcript read leaves now, not after the route transition commits.
    if (tab.kind === "session" && tab.sessionId && !tab.draft && !tab.navigationRoute) preloadSession(tab.sessionId);
    const reactivateCurrentSession =
      tab.kind === "session" && tab.id === centerTabs.activeId;
    setActive(tab.id);
    if (reactivateCurrentSession) {
      setSessionActivationRequest((request) => request + 1);
    }
    if (tab.navigationRoute) return; // The activation effect owns route navigation.
    if (tab.kind !== "session" && !isChatRoute(window.location.pathname)) router.push("/chat");
  }

  /** The strip button: every window as a card, over the chat area. */
  function onOpenOverview() {
    if (!isChatRoute(pathname)) { router.push("/chat"); openOverview("browse"); return; }
    void captureVisiblePanes().then(() => openOverview("browse"));
  }

  function onOpenNewTab() {
    // A new tab relayouts the whole row anyway, so any close-run freeze
    // ends here rather than fighting the enter animation.
    releaseFrozenWidths();
    openNewTabPage();
    if (!isChatRoute(pathname)) router.push("/chat");
  }

  /** Chrome freezes the surviving tab widths only when the close came from
   *  the MOUSE — a run of × clicks must keep the next × under the cursor.
   *
   * A keyboard activation of the × button also arrives as a click, but with
   * `detail === 0` (no physical click count), so it reflows immediately.
   * Programmatic closes — the context menu (which passes a stub carrying
   * only stopPropagation, hence no nativeEvent), a deleted session, a tab
   * dragged out — never reach a MouseEvent here at all. */
  function isMouseDrivenClose(e: React.SyntheticEvent) {
    const native = e.nativeEvent as Event | undefined;
    return (
      typeof MouseEvent !== "undefined"
      && native instanceof MouseEvent
      && native.detail > 0
    );
  }

  async function onTabsClose(e: React.SyntheticEvent, tabsToClose: CenterTab[]) {
    e.stopPropagation();
    cancelDrag();
    const mouseClose = isMouseDrivenClose(e);
    const closeTarget = e.target;
    const fileKey = (tab: CenterTab) => tab.kind === "file" && tab.path && (tab.projectId || tab.fileSessionId)
      ? tab.readOnly ? `attachment:${tab.fileSessionId}:${tab.path}` : `project:${tab.projectId}:${tab.path}`
      : null;
    const ownedOutside = (key: string, closing: ReadonlySet<string>) =>
      useCenterTabs.getState().tabs.some(owner => !closing.has(owner.id) && fileKey(owner) === key);
    // Edits the file does not hold yet are asked about before anything
    // closes, as a desktop editor asks: Save, Don't Save or Cancel. A file
    // with nothing unsaved closes at once and is never written.
    let choice: "confirm" | "alternate" | "cancel" = "confirm";
    const unsaved: CenterTab[] = [];
    {
      const ready = selectTabsReadyForHumanClose(tabsToClose, useCenterTabs.getState().tabs);
      const closing = new Set([...ready.map(tab => tab.id), ...closingInstances.current.keys()]);
      const candidates = ready.filter((tab) => {
        const key = fileKey(tab);
        return key && !tab.readOnly && tab.projectId && tab.path && !ownedOutside(key, closing);
      });
      for (const tab of candidates) {
        const controller = documentControllers.get(fileKey(tab)!);
        // An open document holds its stored draft; only a file whose pane
        // never opened is looked up in the draft store.
        const dirty = controller ? controller.hasUnsavedChanges() : await hasDocumentDraftsForPath(tab.projectId!, tab.path!);
        if (dirty) unsaved.push(tab);
      }
      if (unsaved.length) {
        const name = (tab: CenterTab) => tab.path!.split("/").pop() || tab.path!;
        choice = await chooseAction({
          title: unsaved.length === 1
            ? text(`Do you want to save the changes you made to "${name(unsaved[0])}"?`, `是否保存对“${name(unsaved[0])}”的更改？`)
            : text(`Do you want to save the changes you made to ${unsaved.length} files?`, `是否保存对 ${unsaved.length} 个文件的更改？`),
          description: unsaved.length === 1
            ? text("Your changes will be lost if you don't save them.", "如果不保存，你的更改将会丢失。")
            : text(`${unsaved.map(name).join(", ")}. Your changes will be lost if you don't save them.`,
              `${unsaved.map(name).join("、")}。如果不保存，你的更改将会丢失。`),
          confirmLabel: text("Save", "保存"),
          alternateLabel: text("Don't Save", "不保存"),
          cancelLabel: text("Cancel", "取消"),
        });
        if (choice === "cancel") return;
      }
    }
    // The tabs may have changed while the question was open.
    const ready = selectTabsReadyForHumanClose(
      tabsToClose.filter(tab => useCenterTabs.getState().tabs.some(current => current.id === tab.id) && !closingInstances.current.has(tab.id)),
      useCenterTabs.getState().tabs);
    if (ready.length === 0) return;
    const fileTabs = ready.filter((tab) => tab.kind === "file");
    const closing = new Set([...ready.map(tab => tab.id), ...closingInstances.current.keys()]);
    // The documents only these tabs show; closing them releases the documents.
    const owned = (key: string) => ownedOutside(key, closing);
    const released = fileTabs.flatMap((tab) => {
      const key = fileKey(tab);
      if (!key || owned(key)) return [];
      const controller = documentControllers.get(key);
      return controller ? [{ key, controller, tab }] : [];
    });
    const discarded = choice === "alternate" ? unsaved.filter(tab => ready.some(r => r.id === tab.id)) : [];
    // The tab goes in the click's frame whatever its document needs: a
    // save, an Office export or a network round trip never holds the close,
    // and a save that fails (the file moved, the disk changed) cannot keep
    // a pane on screen. The document is saved and released afterwards, in
    // its pane, which stays mounted out of sight until then; what could not
    // be saved stays in the draft store and is offered when the file opens.
    const release = async () => {
      // Don't Save: what the file does not hold is dropped, nothing is written.
      if (discarded.length && !(await discardFileDraftsBeforeClose(discarded))) return false;
      if (!(await flushFileDocumentsBeforeClose(fileTabs))) return false;
      let saved = true;
      for (const { key, controller } of released) {
        // Reopened while the tab was going: the new tab keeps the document.
        if (owned(key)) continue;
        try { await controller.close(); } catch { saved = false; }
      }
      return saved;
    };
    // An application window closing releases its chat's hold on the
    // application, so its entries go back to deferred for that chat.
    for (const tab of ready) {
      if (tab.kind !== "application" || !tab.applicationId || !tab.applicationInstanceId || !tab.applicationSessionId) continue;
      void applicationRequest(`/api/applications/${encodeURIComponent(tab.applicationId)}/close`, "POST", {
        instance_id: tab.applicationInstanceId, session_id: tab.applicationSessionId,
      }).catch(() => undefined);
    }
    // Pin the survivors' widths for a mouse close (Chrome), so the next
    // tab's × stays under the cursor; every other close path reflows now.
    // The strip marks the closing row entry BEFORE pinning — React only
    // stamps data-tab-closing on the next render, which is after
    // freezeStripWidths has walked the row, so without the early mark the
    // closing tab gets pinned too and its exit shrink fights the inline
    // width.
    if (mouseClose && !unsaved.length) freezeWidthsForMouseClose(closeTarget);
    else releaseFrozenWidths();
    // 先播退场动画（.tabExit 收缩到 0），animationend 再 finishClose 真正
    // 移除 —— 和新建 tab 的挤压动画成镜像。
    // A pane closed out of a split that stays open has no exit in the strip
    // (the split's tab stays as it is): it leaves the layout at once and
    // folds away on the canvas while the panes beside it grow into its room.
    const { groups } = useCenterTabs.getState();
    const closingIds = new Set(ready.map(tab => tab.id));
    const leavesSplit = (tab: CenterTab) =>
      findCenterTabGroup(groups, tab.id)?.memberIds.some(id => !closingIds.has(id)) ?? false;
    for (const tab of ready) closingInstances.current.set(tab.id, tab);
    const animated = ready.filter(tab => !leavesSplit(tab));
    const folding = ready.filter(leavesSplit);
    const frames = new Map(folding.map(tab => [tab.id, canvasPaneFrame(tab.id)] as const));
    for (const { tab } of released) holdFilePane(tab, frames.get(tab.id) ?? null);
    if (folding.length) captureCanvasTransition({}, { closing: folding.map(tab => tab.id), held: released.map(({ tab }) => tab.id) });
    for (const tab of folding) finishClose(tab);
    if (animated.length) setClosingIds((prev) => {
      const next = new Set(prev);
      for (const tab of animated) next.add(tab.id);
      return next;
    });
    // A fold that never played (the canvas was not on screen) still ends.
    if (folding.length) window.setTimeout(() => { for (const tab of folding) hideHeldFilePane(tab.id); }, 600);
    if (fileTabs.length) {
      void release().then((saved) => {
        if (saved) return;
        const reopen = fileTabs.find(tab => !tab.readOnly && tab.projectId && tab.path);
        showToast(discarded.length
          ? text("Unable to discard the changes to this document. They are kept as a draft.", "无法放弃此文件的更改，改动已保留为草稿。")
          : text("Unable to save this document. Its changes are kept as a draft.", "无法保存此文件，改动已保留为草稿。"), {
          tone: "error",
          duration: 10_000,
          action: reopen ? {
            label: text("Open", "打开"),
            run: () => { useCenterTabs.getState().openFileTab(reopen.projectId!, reopen.path!); },
          } : undefined,
        });
      }).finally(() => { for (const { tab } of released) releaseFilePane(tab.id); });
    }
  }

  const onTabsCloseRef = useRef(onTabsClose);
  onTabsCloseRef.current = onTabsClose;
  const smallWindow = useSmallWindowAction();
  const smallWindowRef = useRef(smallWindow);
  smallWindowRef.current = smallWindow;
  const onTabClickRef = useRef(onTabClick);
  onTabClickRef.current = onTabClick;
  useEffect(() => {
    const onDesktopClose = () => {
      const state = useCenterTabs.getState();
      if (!state.activeId) return;
      const group = findCenterTabGroup(state.groups, state.activeId);
      const ids = group?.memberIds ?? [state.activeId];
      const tabsToClose = ids.flatMap((id) => {
        const tab = state.tabs.find((candidate) => candidate.id === id);
        return tab ? [tab] : [];
      });
      if (tabsToClose.length > 0) {
        onTabsCloseRef.current(
          { stopPropagation: () => {} } as React.SyntheticEvent,
          tabsToClose,
        );
      }
    };
    // A pane's red button closes its tab the same way as the strip's ×.
    const onCloseTabs = (event: Event) => {
      const ids = (event as CustomEvent<{ tabIds?: string[] }>).detail?.tabIds ?? [];
      const tabsToClose = ids.flatMap((id) => useCenterTabs.getState().tabs.filter((tab) => tab.id === id));
      if (tabsToClose.length > 0) onTabsCloseRef.current({ stopPropagation: () => {} } as React.SyntheticEvent, tabsToClose);
    };
    // The App menu's Reload reloads the active web page; only a window
    // without one reloads the App itself (which drops every web view).
    const onDesktopReload = (event: Event) => {
      const hard = Boolean((event as CustomEvent<{ hard?: boolean }>).detail?.hard);
      const state = useCenterTabs.getState();
      const active = state.tabs.find((tab) => tab.id === state.activeId);
      const bridge = desktopBridge();
      if (active?.kind === "web" && bridge) bridge.webTab.reload(active.id, { hard });
      else window.location.reload();
    };
    // Cmd+Shift+T in the desktop App: the last closed window when it closed
    // after this window's last closed tab, or when there is no such tab.
    const reopenClosed = async () => {
      const reopen = desktopBridge()?.reopenClosedWindow;
      const closedWindow = (newerThan: number) => reopen?.(newerThan).catch(() => false) ?? false;
      if (await closedWindow(useCenterTabs.getState().closedTabs.at(-1)?.closedAt ?? 0)) return;
      if (!reopenClosedTab()) await closedWindow(0);
    };
    // The last closed tab comes back where it was. A closed
    // conversation deleted since then is skipped, never reopened empty.
    const reopenClosedTab = (): boolean => {
      const { conversations } = useSessionStore.getState();
      const listed = Object.keys(conversations).length > 0;
      const id = useCenterTabs.getState().reopenClosedTab(
        (sessionId) => listed && !conversations[sessionId],
      );
      const tab = useCenterTabs.getState().tabs.find((candidate) => candidate.id === id);
      if (tab && tab.kind !== "session" && !tab.navigationRoute
        && !isChatRoute(window.location.pathname)) pushPath("/chat");
      return Boolean(id);
    };
    window.addEventListener("op-desktop-close-tab", onDesktopClose);
    window.addEventListener("op-desktop-reload", onDesktopReload);
    window.addEventListener("op-close-center-tabs", onCloseTabs);
    // A card picked in the window overview activates like a tab click.
    const onActivateTab = (event: Event) => {
      const id = (event as CustomEvent<{ tabId?: string }>).detail?.tabId;
      const tab = useCenterTabs.getState().tabs.find((candidate) => candidate.id === id);
      if (tab) onTabClickRef.current(tab);
    };
    window.addEventListener("op-activate-center-tab", onActivateTab);
    // New chat, tab switching, Settings and Activity. The desktop App's menu accelerators send
    // them as op-tab-shortcut (they work while a web page has focus too); a
    // browser gets them from the keyboard where it lets the page have them.
    const runShortcut = (shortcut: TabShortcut) => {
      if (shortcut.action === "new-chat") {
        openNewChat();
        return;
      }
      if (shortcut.action === "new-private-chat") {
        openNewPrivateChat();
        return;
      }
      if (shortcut.action === "reopen-tab") {
        void reopenClosed();
        return;
      }
      if (shortcut.action === "small-window") {
        smallWindowRef.current?.run();
        return;
      }
      if (shortcut.action === "open-settings") {
        navigate("/settings/general");
        return;
      }
      if (shortcut.action === "toggle-activity") {
        toggleUnread();
        return;
      }
      const id = tabForShortcut(useCenterTabs.getState(), shortcut);
      const tab = id ? useCenterTabs.getState().tabs.find((candidate) => candidate.id === id) : undefined;
      if (tab) onTabClickRef.current(tab);
    };
    const onShortcut = (event: Event) => {
      const shortcut = (event as CustomEvent<TabShortcut | null>).detail;
      if (shortcut?.action) runShortcut(shortcut);
    };
    // In the desktop App these are the menu's accelerators, which arrive as
    // `op-tab-shortcut`; the registry leaves them to the menu there.
    const unregister = Object.entries(TAB_SHORTCUT_ACTIONS)
      .map(([id, shortcut]) => registerShortcut(id, () => runShortcut(shortcut)));
    window.addEventListener("op-tab-shortcut", onShortcut);
    return () => {
      for (const off of unregister) off();
      window.removeEventListener("op-tab-shortcut", onShortcut);
      window.removeEventListener("op-desktop-close-tab", onDesktopClose);
      window.removeEventListener("op-desktop-reload", onDesktopReload);
      window.removeEventListener("op-close-center-tabs", onCloseTabs);
      window.removeEventListener("op-activate-center-tab", onActivateTab);
    };
  }, []);

  function onTabClose(e: React.SyntheticEvent, tab: CenterTab) {
    onTabsClose(e, [tab]);
  }

  /** 退场动画播完后的真正关闭：移出 store + 焦点交给邻居。 */
  function finishClose(tab: CenterTab) {
    const closingInstance = closingInstances.current.get(tab.id);
    closingInstances.current.delete(tab.id);
    setClosingIds((prev) => {
      const next = new Set(prev);
      next.delete(tab.id);
      return next;
    });
    if (!closingInstance) return;
    const currentTab = useCenterTabs.getState().tabs.find((x) => x.id === tab.id);
    if (!currentTab) return;
    closeTab(tab.id, { retainSessionResources: true });
    if (useCenterTabs.getState().activeId === null) {
      // Clear the closed conversation before /chat route synchronization.
      useSessionStore.getState().setCurrentConv(null);
      pushPath("/chat");
    }
    if (tab.draft && tab.sessionId) {
      useSessionStore.getState().dropChatDraft(tab.sessionId);
      dropDraftChannelChoice(draftChannelChoiceHost, tab.sessionId);
      void deleteAttachments(tab.sessionId);
    }
  }

  return {
    tabs,
    enteringIds,
    closingIds,
    suppressedClickRef,
    onTabClick,
    onTabClickFromPointer,
    onOpenNewTab,
    onOpenOverview,
    onTabClose,
    onTabsClose,
    finishClose,
  };
}
