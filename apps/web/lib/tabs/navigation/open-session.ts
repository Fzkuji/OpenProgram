// Open a session or a new chat from outside the sidebar rows: a
// notification click, the command palette or the sidebar's New chat.
import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { displayTitle } from "@/components/sidebar/sessions/helpers";
import { requestSessionDeletion } from "@/lib/chat/session-deletion";
import { hasPendingFirstAck } from "@/lib/chat/send/pending-user-text";
import { forgetBranchList } from "@/lib/chat/branch-lists";
import { forgetConversationDetails } from "@/lib/chat/conversation-details";
import { forgetSessionGoal } from "@/lib/chat/goal-state";
import { forgetSessionResearch } from "@/lib/research/session-research";
import { forgetComparisons } from "@/lib/chat/compare/compare-state";
import { forgetSideQuestions } from "@/lib/chat/side-question-state";
import { forgetQueuedSends, parkQueuedSends } from "@/lib/chat/send/send-queue";
import { forgetWaitingMessages } from "@/lib/chat/send/waiting-messages";
import { releaseSubAgentTranscripts } from "@/lib/chat/transcript/sub-agent-transcripts";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { isPrivateChat, setPrivateChat } from "@/lib/chat/private-chats";
import { privateChatTitle } from "@/lib/session-store/conversation-summary";
import {
  clearChannelRollback, draftChannelChoiceHost, dropDraftChannelChoice,
} from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { dropHistoryWindow } from "@/lib/runtime-bridge/session/session-history-loader";
import { useSessionStore } from "@/lib/session-store";
import { isDraftSession, sessionWasSent, useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import { pushPath } from "@/lib/nav/shallow-nav";
import { preloadSession } from "./preload-session";

/** Mirrors a sidebar row click: the active session tab navigates (a web or
 *  file tab gets a session tab), then the route follows. ``newTab`` keeps
 *  the active tab and opens the session beside it. */
export function openSession(sessionId: string, options?: { newTab?: boolean }): void {
  preloadSession(sessionId);
  const conv = useSessionStore.getState().conversations[sessionId];
  useCenterTabs.getState().openSessionTab(sessionId, (conv && displayTitle(conv)) || "", options);
  pushPath("/s/" + sessionId);
}

/** An empty New chat: a draft whose first message has not left yet and that
 *  is not currently displaying a sidebar page route (e.g. /applications). A
 *  draft waiting for its first acknowledgement already holds a turn. */
export function isReusableDraft(tab: CenterTab | undefined): boolean {
  if (tab?.kind !== "session" || !tab.draft || !tab.sessionId || tab.navigationRoute) return false;
  const id = tab.sessionId;
  return !isPrivateChat(id) && !sessionWasSent(id) && !hasPendingFirstAck(id)
    && !(useSessionStore.getState().messageOrder[id]?.length);
}

/** Focus-or-create, like a browser's address bar: an open unsent draft tab
 *  or New tab page is reused instead of adding another empty tab. Returns
 *  the draft id. The tab strip's + still opens extra empty chats.
 *  ``fresh`` always opens a distinct draft (a project group's +); ``draft``
 *  opens that one while it is unsent (one ``prepareNewChat`` made). */
export function openNewChat(options?: { fresh?: boolean; draft?: string | null }): string {
  const s = useCenterTabs.getState();
  const active = s.tabs.find((t) => t.id === s.activeId);
  const prepared = options?.draft
    ? s.tabs.find((t) => t.sessionId === options.draft && isReusableDraft(t))
    : undefined;
  const existingDraft = prepared ?? (options?.fresh
    ? undefined
    : isReusableDraft(active) ? active : s.tabs.find(isReusableDraft));
  const existingNtp = existingDraft
    ? null
    : active?.kind === "ntp" && !active.navigationRoute
      ? active
      : s.tabs.find((t) => t.kind === "ntp" && !t.navigationRoute);
  let draftId: string;
  if (existingDraft) {
    if (s.activeId !== existingDraft.id) s.setActive(existingDraft.id);
    draftId = existingDraft.sessionId!;
  } else if (existingNtp) {
    // The New tab page becomes the draft, as when New session is clicked on it.
    if (s.activeId !== existingNtp.id) s.setActive(existingNtp.id);
    draftId = useCenterTabs.getState().claimDraftSessionTab();
  } else {
    draftId = s.openDraftSessionTab();
  }
  newSession(draftId);
  return draftId;
}

/** A new private chat, in a tab of its own (lib/chat/private-chats.ts). */
export function openNewPrivateChat(): string {
  const draftId = openNewChat({ fresh: true });
  setPrivateChat(draftId, true);
  useCenterTabs.getState().renameSessionTab(draftId, privateChatTitle());
  return draftId;
}

/** A draft for the next new chat, its settings set before it opens: the
 *  phone's list sets them from its dock without leaving the list. The
 *  draft opens with ``openNewChat({ draft })``. */
export function prepareNewChat(draft?: string | null): string {
  const s = useCenterTabs.getState();
  const kept = draft ? s.tabs.find((t) => t.sessionId === draft && isReusableDraft(t)) : undefined;
  return kept ? draft! : s.openDraftSessionTab();
}

/** /chat under a tab that holds a real conversation (browser Back past the
 *  entry its first acknowledgement replaced) shows that conversation again
 *  instead of an empty chat titled with its name. True when the route was
 *  handed back to the tab's conversation. */
export function reopenActiveSessionRoute(): boolean {
  const s = useCenterTabs.getState();
  const active = s.tabs.find((t) => t.id === s.activeId);
  if (active?.kind !== "session" || active.draft || !active.sessionId || active.navigationRoute) return false;
  // A conversation that just left the list (deleted, cleared) is not reopened.
  if (!useSessionStore.getState().conversations[active.sessionId]) return false;
  if (window.location.pathname === "/chat") {
    window.history.replaceState(null, "", "/s/" + active.sessionId);
  }
  return true;
}

/** What the page read of a conversation and keeps beside the store. */
function forgetViews(sessionId: string): void {
  dropHistoryWindow(sessionId);
  forgetConversationDetails(sessionId);
  forgetBranchList(sessionId);
  forgetSessionGoal(sessionId);
  forgetSessionResearch(sessionId);
  forgetWaitingMessages([sessionId]);
}

/** Drop a conversation that no longer exists from every tab and focus what
 *  remains, as closing its tab would: a tab that showed it goes back to its
 *  previous page or closes with focus on its neighbour. When that closes the
 *  last tab a fresh New chat opens. Tab activation then routes to the focused tab. */
export function forgetSessionAndRefocus(sessionId: string): void {
  // The first whole read can still be in flight before a window or rows exist.
  forgetViews(sessionId);
  // What the user asked and chose in it: no other place has that.
  forgetSideQuestions(sessionId);
  forgetComparisons(sessionId);
  // Before the store changes, so nothing queued is sent to it. The chat may
  // be missing from the loaded part of the list and still have state here.
  forgetQueuedSends([sessionId]);
  useSessionStore.getState().removeConversation(sessionId);
  leaveSession(sessionId);
}

/** Close the views of a conversation and focus what remains. */
function leaveSession(sessionId: string): void {
  releaseSubAgentTranscripts(sessionId);
  const hadTabs = useCenterTabs.getState().tabs.length > 0;
  useCenterTabs.getState().removeSessionFromHistory(sessionId);
  const tabs = useCenterTabs.getState();
  if (hadTabs && !tabs.tabs.length) {
    newSession(tabs.openDraftSessionTab());
    return;
  }
  const active = tabs.tabs.find((t) => t.id === tabs.activeId);
  const shown = useSessionStore.getState();
  // A focused tab that shows no conversation (a web page, files) leaves
  // the chat shell on nothing rather than on the removed conversation.
  if (active?.kind !== "session"
    && (shown.activeChatKey ?? shown.currentSessionId) === sessionId) {
    noteOpened(null);
    shown.setCurrentConv(null);
  }
}

/** The server answered a load with "no such session". A draft's own key
 *  is expected to be unknown until its first message, so it stays. */
export function forgetMissingSession(sessionId: string): void {
  if (isDraftSession(sessionId)) return;
  // Not a deletion: what the user typed, asked and chose for it stays.
  parkQueuedSends(sessionId);
  forgetViews(sessionId);
  const store = useSessionStore.getState();
  const draft = store.composerDrafts[sessionId];
  store.removeConversation(sessionId);
  if (draft) store.setComposerInputFor(sessionId, draft);
  leaveSession(sessionId);
}

/** A deleted conversation loses its own channel choices. A provisional key
 *  still held by a draft cannot be removed by a server broadcast. */
export function forgetDeletedSession(sessionId: string): void {
  if (isDraftSession(sessionId)) return;
  clearChannelRollback(sessionId);
  dropDraftChannelChoice(draftChannelChoiceHost, sessionId, false);
  forgetSessionAndRefocus(sessionId);
}

function currentView() {
  const { tabs, activeId } = useCenterTabs.getState();
  const tab = tabs.find((t) => t.id === activeId);
  return { activeId, sessionId: tab?.sessionId, path: window.location.pathname + window.location.search };
}

/** Menus delete a saved conversation only after confirmation. The phone's
 *  return to its list belongs to the view that asked for the delete. */
export async function deleteSessionAndRefocus(sessionId: string, onDeleted?: () => void): Promise<void> {
  if (!sessionId) return;
  if (isDraftSession(sessionId)) {
    const store = useSessionStore.getState();
    if (sessionWasSent(sessionId) || hasPendingFirstAck(sessionId) || store.messageOrder[sessionId]?.length) {
      showToast(translateText("Wait for the first message to be confirmed.", "请等待首条消息确认。"),
        { tone: "warn", sessionId });
      return;
    }
    store.dropChatDraft(sessionId);
    dropDraftChannelChoice(draftChannelChoiceHost, sessionId, false);
    forgetSessionAndRefocus(sessionId);
    onDeleted?.();
    return;
  }
  const from = currentView();
  return requestSessionDeletion(sessionId, () => {
    const here = currentView();
    forgetDeletedSession(sessionId);
    if (here.activeId === from.activeId && here.sessionId === from.sessionId && here.path === from.path) {
      onDeleted?.();
    }
  });
}
