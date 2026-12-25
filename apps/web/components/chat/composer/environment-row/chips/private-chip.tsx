"use client";

import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useTouchPhone } from "@/lib/layout/phone";
import { useTranslation } from "@/lib/i18n";
import { deleteSessionAndRefocus } from "@/lib/tabs/navigation/open-session";
import { usePrivateChat, usePrivateChatHint } from "../../state/use-private-chat";

function Hint() {
  return usePrivateChatHint();
}

/** In a new chat, turns it into a private one and back. In a private chat it
 *  is the mark that says so, and ends the chat. */
export function PrivateChip() {
  const { text } = useTranslation();
  const { chatKey, on, written, toggle } = usePrivateChat();
  // On a touch phone the switch is a row of the chat's settings (phone-composer-bar.tsx).
  const phone = useTouchPhone();
  if (!chatKey || (!on && (written || phone))) return null;
  const key = chatKey;
  if (written) {
    return (
      <HoverTip label={<TipBody title={text("End this private chat and delete it", "结束并删除这个私密对话")} detail={<Hint />} />}>
        <Button type="button" variant="elevated" size="sm" className="status-badge" data-private-chip="on"
          aria-label={text("Private chat. End and delete it", "私密对话。结束并删除")}
          onClick={() => {
            // The phone goes back to its list, not to another chat.
            void deleteSessionAndRefocus(key, phone ? () => { setTimeout(() => window.history.replaceState(null, "", "/chats"), 0); } : undefined);
          }}>
          <SolarIcon name="ghost" size={16} fit="fill" aria-hidden="true" />
          <span className="badge-short">{text("Private chat", "私密对话")}</span>
          <SolarIcon name="close-circle" size={16} fit="fill" className="text-text-muted" aria-hidden="true" />
        </Button>
      </HoverTip>
    );
  }
  return (
    <HoverTip label={<TipBody title={on ? text("This chat is private", "这是私密对话") : text("Make this chat private", "设为私密对话")} detail={<Hint />} />}>
      <Button type="button" variant="elevated" size="sm" className="status-badge" aria-pressed={on}
        aria-label={text("Private chat", "私密对话")} data-private-chip={on ? "on" : "off"} onClick={toggle}>
        <SolarIcon name="ghost" size={16} fit="fill" aria-hidden="true" className={on ? undefined : "opacity-70"} />
        {on ? <span className="badge-short">{text("Private chat", "私密对话")}</span> : null}
      </Button>
    </HoverTip>
  );
}
