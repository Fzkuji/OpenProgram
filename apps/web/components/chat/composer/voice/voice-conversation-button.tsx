"use client";

/** Beginning a voice conversation: the button before the send button of an
 *  empty input box, and the shortcut. */
import { AudioLines } from "lucide-react";

import { buttonVariants } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { cn } from "@/lib/utils";
import { startVoiceConversation, useVoiceConversation } from "@/lib/voice/on-demand";
import styles from "./voice-conversation.module.css";

/** Whether the voice conversation is with this chat. */
export function useTalking(chat: string | null): boolean {
  return useVoiceConversation((s) => chat !== null && s.chat === chat);
}

export function VoiceConversationButton({ chat }: { chat: string }) {
  const { text } = useTranslation();
  const key = useShortcutLabel("chat.voiceConversation");
  const label = text("Voice conversation", "语音对话");
  return (
    <HoverTip
      label={(
        <TipBody
          title={key ? `${label} (${key})` : label}
          detail={text(
            "Speak and pause: your words are sent and the reply is read aloud. Speak again to interrupt it.",
            "说完停顿一下就会发送，回复会读给你听；再次开口即可打断。",
          )}
        />
      )}
    >
      <button
        type="button"
        className={cn(buttonVariants({ variant: "ghost", size: "icon-sm" }), styles.button)}
        data-composer-conversation=""
        aria-label={label}
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => void startVoiceConversation(chat)}
      >
        <AudioLines aria-hidden="true" />
      </button>
    </HoverTip>
  );
}
