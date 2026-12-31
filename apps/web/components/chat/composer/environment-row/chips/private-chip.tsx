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

/** Shown above the composer while this chat is private: turns an unsent draft
 *  back to a regular chat, or ends and deletes a written private chat. When
 *  off, the switch lives in the composer options menu (and the phone settings
 *  popup). */
export function PrivateChip() {
  const { text } = useTranslation();
  const { chatKey, on, written, toggle } = usePrivateChat();
  const phone = useTouchPhone();
  if (!chatKey || !on) return null;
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
    <HoverTip label={<TipBody title={text("This chat is private", "这是私密对话")} detail={<Hint />} />}>
      <Button type="button" variant="elevated" size="sm" className="status-badge" aria-pressed={true}
        aria-label={text("Private chat", "私密对话")} data-private-chip="on" onClick={toggle}>
        <SolarIcon name="ghost" size={16} fit="fill" aria-hidden="true" />
        <span className="badge-short">{text("Private chat", "私密对话")}</span>
      </Button>
    </HoverTip>
  );
}
