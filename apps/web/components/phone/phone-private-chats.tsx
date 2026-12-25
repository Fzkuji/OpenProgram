"use client";

/**
 * The private chats this phone has open, at the top of Projects. No list of
 * conversations has them, and a phone shows no tabs: without these rows a
 * chat that Back left could neither be opened nor ended. Ending one deletes
 * it, as closing its tab does on the desktop (lib/chat/private-chat-end.ts).
 */

import { useMemo, useSyncExternalStore } from "react";
import { Link, List, ListItem, BlockTitle } from "framework7-react";

import { SolarIcon } from "@/components/solar-icons";
import { openPrivateChats } from "@/lib/chat/private-chat-end";
import { privateChats, subscribePrivateChats } from "@/lib/chat/private-chats";
import { useRunningConversations } from "@/lib/chat/run/running-conversations";
import { useTranslation } from "@/lib/i18n";
import { haptic } from "@/lib/mobile/bridge";
import { stateWords } from "@/lib/session-store/conversation-state";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { deleteSessionAndRefocus } from "@/lib/tabs/navigation/open-session";

import { openSessionWhenReady } from "./phone-nav";

const NO_CHATS: ReadonlySet<string> = new Set();

function PrivateChatRow({ id }: { id: string }) {
  const { text } = useTranslation();
  const running = useRunningConversations().has(id);
  function end() {
    haptic("medium");
    const here = window.location.pathname + window.location.search;
    // Its end must not leave this page for another chat.
    void deleteSessionAndRefocus(id, () => {
      setTimeout(() => { if (window.location.pathname + window.location.search !== here) window.history.replaceState(null, "", here); }, 0);
    });
  }
  return (
    <ListItem
      link="#"
      noChevron
      title={text("Private chat", "私密对话")}
      footer={running ? stateWords("working", text) : text("In no list. Ending it deletes it.", "不在任何列表里。结束后会删除。")}
      onClick={() => openSessionWhenReady(id)}
    >
      <span slot="media"><SolarIcon name="ghost" size={22} aria-hidden="true" /></span>
      <span slot="after">
        <Link
          aria-label={text("End this private chat and delete it", "结束并删除这个私密对话")}
          onClick={(event: MouseEvent) => { event.preventDefault(); event.stopPropagation(); end(); }}
        >
          {text("End", "结束")}
        </Link>
      </span>
    </ListItem>
  );
}

// Framework7's List puts its rows in its <ul> by their component's name.
PrivateChatRow.displayName = "f7-list-item-private-chat";

export function PhonePrivateChats() {
  const { text } = useTranslation();
  const tabs = useCenterTabs((s) => s.tabs);
  const ids = useSyncExternalStore(subscribePrivateChats, privateChats, () => NO_CHATS);
  const open = useMemo(() => openPrivateChats(tabs, ids), [tabs, ids]);
  if (!open.length) return null;
  return (
    <>
      <BlockTitle>{text("Open private chats", "打开的私密对话")}</BlockTitle>
      <List strong inset dividersIos>
        {open.map((id) => <PrivateChatRow key={id} id={id} />)}
      </List>
    </>
  );
}
