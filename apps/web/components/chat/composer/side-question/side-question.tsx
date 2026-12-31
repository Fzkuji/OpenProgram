"use client";

/**
 * Asking on the side: a button left of Stop while a turn runs, which stays
 * left of Send after a question was asked. The shortcut is in
 * ../chat-shortcuts.tsx, the card above the input box in
 * side-question-panel.tsx. On a touch phone the button is a row of the
 * conversation's settings (controls/phone-composer-bar.tsx).
 */
import { MessageCircleQuestion } from "lucide-react";

import { buttonVariants } from "@/components/ui/button";
import { FillIcon } from "@/components/ui/fill-icon";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { toggleSideQuestions, useSideQuestions } from "@/lib/chat/side-question-state";
import { useTranslation } from "@/lib/i18n";
import { useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { cn } from "@/lib/utils";
import styles from "./side-question.module.css";

/** Whether something was asked on the side of this conversation and can be opened again. */
export function useSideQuestionsAsked(sessionId: string | null): boolean {
  return useSideQuestions((s) => Boolean(sessionId && s.asked[sessionId]?.length));
}

/** `sessionId` is null for a chat with no message yet: there is nothing to ask about. */
export function SideQuestionButton({ sessionId }: { sessionId: string | null }) {
  const { text } = useTranslation();
  const key = useShortcutLabel("chat.sideQuestion");
  const open = useSideQuestions((s) => Boolean(sessionId && s.open[sessionId]));
  const count = useSideQuestions((s) => (sessionId && s.asked[sessionId]?.length) || 0);
  if (!sessionId) return null;
  const label = count
    ? text(`Side questions (${count})`, `旁支提问（${count}）`)
    : text("Ask on the side", "旁支提问");
  return (
    <HoverTip
      label={(
        <TipBody
          title={key ? `${label} (${key})` : label}
          detail={text(
            "The running task goes on and does not see the question or the answer.",
            "正在运行的任务不会停下，也看不到这个问题和回答。",
          )}
        />
      )}
    >
      <button
        type="button"
        className={cn(buttonVariants({ variant: "ghost", size: "icon-sm" }), styles.button)}
        data-side-question-button=""
        aria-label={label}
        aria-expanded={open}
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => toggleSideQuestions(sessionId)}
      >
        <FillIcon><MessageCircleQuestion aria-hidden="true" /></FillIcon>
      </button>
    </HoverTip>
  );
}
