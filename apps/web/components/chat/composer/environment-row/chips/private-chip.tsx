"use client";

import { useSyncExternalStore } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { deleteAttachments } from "@/components/chat/composer/attach/attach-idb";
import { privateChats, setPrivateChat, subscribePrivateChats } from "@/lib/chat/private-chats";
import { updateSessionDraftState } from "@/lib/chat/send/session-draft-persistence";
import { useTouchPhone } from "@/lib/layout/phone";
import { useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import { privateChatTitle } from "@/lib/session-store/conversation-summary";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { deleteSessionAndRefocus } from "@/lib/tabs/navigation/open-session";
import { useBoundChat } from "../../../top-bar/bound-chat";

const NO_CHATS: ReadonlySet<string> = new Set();

/** In a new chat, turns it into a private one and back. In a private chat it
 *  is the mark that says so, and ends the chat. */
export function PrivateChip() {
  const { text } = useTranslation();
  const { sessionId, chatKey } = useBoundChat();
  const on = useSyncExternalStore(subscribePrivateChats, privateChats, () => NO_CHATS).has(chatKey ?? "");
  const written = useSessionStore((s) => !!sessionId || (!!chatKey && (s.messageOrder[chatKey]?.length ?? 0) > 0));
  // A phone shows one chat at a time and has no tab to close it with.
  const phone = useTouchPhone();
  if (!chatKey || (!on && (written || phone))) return null;
  const key = chatKey;

  function toggle() {
    setPrivateChat(key, !on);
    useCenterTabs.getState().renameSessionTab(key, on ? "" : privateChatTitle());
    if (on) return;
    // What the browser kept of the unsent message.
    updateSessionDraftState((state) => state);
    void deleteAttachments(key);
  }

  const what = text(
    "Not in the list, search, memory, titles, exports or backups. Closing it deletes the conversation and its files.",
    "不进入会话列表、搜索、记忆、标题、导出和备份。关闭后删除这个会话和它的文件。",
  );
  if (written) {
    return (
      <HoverTip label={<TipBody title={text("End this private chat and delete it", "结束并删除这个私密对话")} detail={what} />}>
        <Button type="button" variant="elevated" size="sm" className="status-badge" data-private-chip="on"
          aria-label={text("Private chat. End and delete it", "私密对话。结束并删除")}
          onClick={() => { void deleteSessionAndRefocus(key); }}>
          <SolarIcon name="ghost" size={16} fit="fill" aria-hidden="true" />
          <span className="badge-short">{text("Private chat", "私密对话")}</span>
          <SolarIcon name="close-circle" size={16} fit="fill" className="text-text-muted" aria-hidden="true" />
        </Button>
      </HoverTip>
    );
  }
  return (
    <HoverTip label={<TipBody title={on ? text("This chat is private", "这是私密对话") : text("Make this chat private", "设为私密对话")} detail={what} />}>
      <Button type="button" variant="elevated" size="sm" className="status-badge" aria-pressed={on}
        aria-label={text("Private chat", "私密对话")} data-private-chip={on ? "on" : "off"} onClick={toggle}>
        <SolarIcon name="ghost" size={16} fit="fill" aria-hidden="true" className={on ? undefined : "opacity-70"} />
        {on ? <span className="badge-short">{text("Private chat", "私密对话")}</span> : null}
      </Button>
    </HoverTip>
  );
}
