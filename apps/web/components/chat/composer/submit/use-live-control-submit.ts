"use client";

/** Send the draft to the running Live Control session as one instruction. */
import { useCallback, useRef } from "react";

import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import { expandPasteTokens, missingPasteIds } from "../paste/paste-store";
import { draftOf } from "./use-chat-submit";

export function useLiveControlSubmit({ owner, input, hasAttachments, sendUtterance }: {
  /** The chat this composer writes to. */
  owner: string | null;
  input: string;
  hasAttachments: boolean;
  /** False when the instruction did not reach the session. */
  sendUtterance: (text: string) => Promise<boolean>;
}): () => Promise<void> {
  const sending = useRef(false);
  return useCallback(async () => {
    const trimmed = input.trim();
    if (sending.current || missingPasteIds(trimmed).size > 0) return;
    if (hasAttachments) {
      showToast(translateText(
        "Live Control takes text only. The attachments stay in the composer.",
        "Live Control 只接收文字，附件留在输入框中。"), { tone: "info" });
    }
    if (!trimmed) return;
    sending.current = true;
    try {
      // The draft stays until the session has it, so a failure loses nothing;
      // text typed meanwhile stays too.
      if (await sendUtterance(expandPasteTokens(trimmed)) && draftOf(owner) === input) {
        useSessionStore.getState().setComposerInputFor(owner, "");
      }
    } finally {
      sending.current = false;
    }
  }, [owner, input, hasAttachments, sendUtterance]);
}
