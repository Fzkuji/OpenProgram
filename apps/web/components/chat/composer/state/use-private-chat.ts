"use client";

import { useSyncExternalStore } from "react";

import { forgetStoredAttachments } from "@/components/chat/composer/attach/attach-idb";
import { pasteStore, referencedPasteIds } from "@/components/chat/composer/paste/paste-store";
import { useHarness } from "@/components/chat/top-bar/menus/harness-menu";
import { privateChats, setPrivateChat, subscribePrivateChats } from "@/lib/chat/private-chats";
import { updateSessionDraftState } from "@/lib/chat/send/session-draft-persistence";
import { translateText, useTranslation } from "@/lib/i18n";
import type { Harness } from "@/lib/models/harnesses";
import { useSessionStore } from "@/lib/session-store";
import { privateChatTitle } from "@/lib/session-store/conversation-summary";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { useBoundChat } from "../../top-bar/bound-chat";

const NO_CHATS: ReadonlySet<string> = new Set();

/** The agents that keep their own copy of a private chat: the one this chat
 *  runs in, or every installed one while none is chosen. "" when none does. */
export function keptCopies(
  harness: string | null, harnesses: readonly Harness[] | undefined, text: typeof translateText,
): string {
  const keepers = (harnesses ?? []).filter((h) => h.installed && h.keepsPrivateCopy && (!harness || h.id === harness));
  if (!keepers.length) return "";
  const names = keepers.map((h) => h.label);
  if (harness) {
    return text(
      `${names[0]} has no way to delete its own copy of this chat, so that copy stays in it.`,
      `${names[0]} 没有提供删除自身副本的方法，它保存的那一份会留下。`,
    );
  }
  return text(
    `A chat that runs in ${names.length > 1 ? `${names.slice(0, -1).join(", ")} or ${names.at(-1)}` : names[0]} leaves that agent's own copy.`,
    `在 ${names.join("、")} 里运行的对话，会留下该 Agent 自己保存的副本。`,
  );
}

/** Whether the chat of this pane is private, and the switch while it has no message yet. */
export function usePrivateChat() {
  const { sessionId, chatKey } = useBoundChat();
  const on = useSyncExternalStore(subscribePrivateChats, privateChats, () => NO_CHATS).has(chatKey ?? "");
  const written = useSessionStore((s) => !!sessionId || (!!chatKey && (s.messageOrder[chatKey]?.length ?? 0) > 0));

  function toggle() {
    if (!chatKey) return;
    setPrivateChat(chatKey, !on);
    useCenterTabs.getState().renameSessionTab(chatKey, on ? "" : privateChatTitle());
    const draft = useSessionStore.getState().composerDrafts[chatKey] ?? "";
    pasteStore.keepInMemory(referencedPasteIds(draft), !on);
    if (on) return;
    // What the browser kept of the unsent message.
    updateSessionDraftState((state) => state);
    void forgetStoredAttachments(chatKey);
  }
  return { sessionId, chatKey, on, written, toggle };
}

/** What a private chat leaves behind. The agents are named as a Harness menu last read
 *  them, looked up where the words are shown: this choice starts none. */
export function usePrivateChatHint(): string {
  const { text } = useTranslation();
  const { harness, harnesses, entry } = useHarness();
  const what = text(
    "Not in the list, search, memory, titles, exports or backups. Closing it deletes the conversation and its files.",
    "不进入会话列表、搜索、记忆、标题、导出和备份。关闭后删除这个会话和它的文件。",
  );
  const copies = keptCopies(harness, harness && entry ? [entry] : harnesses, text);
  return copies ? text(`${what} ${copies}`, `${what}${copies}`) : what;
}
