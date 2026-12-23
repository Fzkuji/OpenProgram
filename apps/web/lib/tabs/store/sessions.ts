import { isPrivateChat } from "@/lib/chat/private-chats";
import { sessionTabId } from "@/lib/tabs/center-tab-ids";
import { draftTab, replaceGroupTabId } from "@/lib/tabs/center-tabs-persistence";
import type { StoreApi } from "zustand";
import { mapTabPages, recordTabPage } from "../navigation/page-history";
import { sessionHistory, withSessionHistory } from "../navigation/session-history";
import { commitCenterTabsState, insertNextTo } from "./core";
import type { CenterTab, CenterTabsState } from "./types";

/** A session tab that shows a page (Settings, History…) opened from it
 *  goes back to its conversation; the page stays one Back away. */
function showConversation(tab: CenterTab): CenterTab {
  if (!tab.navigationRoute) return tab;
  const { navigationRoute: _route, ...conversation } = tab;
  return recordTabPage(tab, conversation);
}

export function sessionsActions(set: StoreApi<CenterTabsState>["setState"], get: StoreApi<CenterTabsState>["getState"], closedSessionAckTombstones: Set<string>, sentDraftSessions: Set<string>): Pick<CenterTabsState, "openSessionTab" | "openDraftSessionTab" | "claimDraftSessionTab" | "markSessionReady" | "markSessionSent" | "renameSessionTab"> {
  return {
    openSessionTab: (sessionId, title, options) =>
      set((s) => {
        closedSessionAckTombstones.delete(sessionId);
        const active = s.tabs.find(tab => tab.id === s.activeId);
        const existing = s.tabs.find(tab => tab.kind === "session" && tab.sessionId === sessionId);
        if (existing && existing.id !== active?.id) {
          return commitCenterTabsState(s, {
            activeId: existing.id,
            tabs: s.tabs.map(tab => tab.id === existing.id ? showConversation(tab) : tab),
          });
        }
        // A private chat keeps its tab: it ends when no tab holds it.
        const beside = options?.newTab || isPrivateChat(active?.sessionId);
        if (active?.kind === "session" && !(beside && active.sessionId !== sessionId)) {
          if (active.sessionId === sessionId) {
            if (active.navigationRoute) {
              return commitCenterTabsState(s, {
                tabs: s.tabs.map(tab => tab.id === active.id ? showConversation({ ...tab, title: title || tab.title }) : tab),
              });
            }
            // An empty title is one not known yet (the conversation list
            // has not arrived): the tab keeps the one it has.
            if (!title || active.title === title) return {};
            const history = sessionHistory(active);
            const entries = history.entries.map((entry, index) => index === history.index
              ? { ...entry, title } : entry);
            return commitCenterTabsState(s, {
              tabs: s.tabs.map(tab => tab.id === active.id
                ? { ...tab, title, sessionHistory: { ...history, entries } } : tab)
            });
          }
          if (active.sessionId) closedSessionAckTombstones.add(active.sessionId);
          const history = sessionHistory(active);
          const known = s.tabs.flatMap(tab => tab.kind === "session"
            ? sessionHistory(tab).entries : []).find(entry => entry.sessionId === sessionId);
          const { navigationRoute: _route, ...current } = active;
          const next = recordTabPage(active, withSessionHistory(current, {
            entries: [...history.entries.slice(0, history.index + 1),
            { sessionId, title, draft: !!known?.draft }],
            index: history.index + 1,
          }));
          return commitCenterTabsState(s, { tabs: s.tabs.map(tab => tab.id === active.id ? next : tab) });
        }
        let id = sessionTabId(sessionId);
        if (s.tabs.some(tab => tab.id === id)) id += `:${crypto.randomUUID()}`;
        const tab: CenterTab = { id, kind: "session", title, sessionId };
        const replace = active?.kind === "ntp";
        return commitCenterTabsState(s, {
          tabs: replace ? s.tabs.map(item => item.id === active.id ? recordTabPage(item, tab) : item) : insertNextTo(s.tabs, s.activeId, tab),
          activeId: id,
          groups: replace ? replaceGroupTabId(s.groups, active.id, id) : s.groups,
        });
      }),

    openDraftSessionTab: () => {
      const tab = draftTab();
      set((s) => {
        const activeIdx = s.tabs.findIndex((t) => t.id === s.activeId);
        const replace =
          activeIdx >= 0 &&
          s.tabs[activeIdx].kind === "ntp" &&
          !s.tabs[activeIdx].navigationRoute;
        const tabs = replace
          ? s.tabs.map((item, i) => (i === activeIdx ? recordTabPage(item, tab) : item))
          : [...s.tabs, tab];
        const replacedId = replace ? s.tabs[activeIdx].id : null;
        return commitCenterTabsState(s, {
          tabs,
          activeId: tab.id,
          groups: replacedId
            ? replaceGroupTabId(s.groups, replacedId, tab.id)
            : s.groups,
        });
      });
      return tab.sessionId!;
    },

    claimDraftSessionTab: () => {
      const tab = draftTab();
      set((s) => {
        const activeIdx = s.tabs.findIndex((t) => t.id === s.activeId);
        if (activeIdx < 0) return {};
        const replacedId = s.tabs[activeIdx].id;
        const tabs = s.tabs.map((item, i) => (i === activeIdx ? recordTabPage(item, tab) : item));
        return commitCenterTabsState(s, {
          tabs,
          activeId: tab.id,
          groups: replaceGroupTabId(s.groups, replacedId, tab.id),
        });
      });
      return tab.sessionId!;
    },

    markSessionSent: (sessionId, sent = true) => {
      if (sent) sentDraftSessions.add(sessionId);
      else sentDraftSessions.delete(sessionId);
    },

    markSessionReady: (sessionId) =>
      set((s) => {
        sentDraftSessions.delete(sessionId);
        const tabs = s.tabs.map(original => mapTabPages(original, tab => {
          if (tab.kind !== "session") return tab;
          const history = sessionHistory(tab);
          if (!history.entries.some(entry => entry.sessionId === sessionId && entry.draft)) return tab;
          const entries = history.entries.map(entry => entry.sessionId === sessionId
            ? { ...entry, draft: false } : entry);
          return {
            ...tab, draft: tab.sessionId === sessionId ? false : tab.draft,
            sessionHistory: { ...history, entries }
          };
        }));
        // Every send is acknowledged; only a draft's first one changes a tab.
        if (tabs.every((tab, index) => tab === s.tabs[index])) return s;
        return commitCenterTabsState(s, { tabs });
      }),

    renameSessionTab: (sessionId, title) =>
      set((s) => {
        const tabs = s.tabs.map(original => mapTabPages(original, tab => {
          if (tab.kind !== "session") return tab;
          const history = sessionHistory(tab);
          if (!history.entries.some(entry => entry.sessionId === sessionId && entry.title !== title)) return tab;
          return {
            ...tab, title: tab.sessionId === sessionId ? title : tab.title,
            sessionHistory: {
              ...history, entries: history.entries.map(entry =>
                entry.sessionId === sessionId ? { ...entry, title } : entry)
            }
          };
        }));
        if (tabs.every((tab, index) => tab === s.tabs[index])) return {};
        return commitCenterTabsState(s, { tabs });
      })
  };
}
