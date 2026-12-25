"use client";

/**
 * Prompts that arrive for this composer's chat from outside it (the Quick
 * Entry window, lib/chat/composer-inbox.ts). An auto-send prompt is sent
 * with its own text and pictures only, one after another; the draft, attachments and
 * recording in the composer stay. Any other prompt is added to the draft, and
 * so is one that could not be sent (no enabled model). While a function form
 * covers the composer they wait in the inbox.
 */
import { useEffect, useRef, useState, type RefObject } from "react";

import { addToDraft } from "@/lib/chat/add-to-draft";
import { onComposerPrompts, queueComposerFiles, takeComposerPrompt } from "@/lib/chat/composer-inbox";
import { isDraftSession } from "@/lib/tabs/center-tabs-store";
import { readImageFile } from "../attach/image/image-attach";
import type { RunningSendMode, SubmitPayload } from "./use-chat-submit";

export function useQuickPrompts({ activeChatKey, owner, blocked, submit, textareaRef }: {
  activeChatKey: string | null;
  /** The chat this composer writes to. */
  owner: string | null;
  blocked: boolean;
  submit: (mode: RunningSendMode, own: SubmitPayload) => Promise<boolean>;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
}): void {
  // Bumped when a prompt arrives and when one is done: the next one is sent
  // from a later render, whose `submit` knows the run the last one started.
  const [turn, setTurn] = useState(0);
  const sending = useRef(false);
  useEffect(() => onComposerPrompts(() => setTurn((n) => n + 1)), []);
  useEffect(() => {
    if (sending.current || blocked) return;
    const prompt = takeComposerPrompt(activeChatKey, !activeChatKey || isDraftSession(activeChatKey));
    if (!prompt) return;
    const files = prompt.files ?? [];
    const toDraft = () => {
      addToDraft(owner, prompt.text);
      queueComposerFiles(activeChatKey, files);
      requestAnimationFrame(() => textareaRef.current?.focus());
    };
    const next = () => setTurn((n) => n + 1);
    if (!prompt.autoSend) {
      toDraft();
      next();
      return;
    }
    sending.current = true;
    const own = async (): Promise<SubmitPayload> => files.length
      ? { text: prompt.text, images: await Promise.all(files.map((file) => readImageFile(file, file.name))) }
      : { text: prompt.text };
    void own()
      .then((payload) => submit("steer", payload))
      .catch(() => false)
      .then((sent) => {
        if (!sent) toDraft();
        sending.current = false;
        next();
      });
  }, [turn, activeChatKey, owner, blocked, submit, textareaRef]);
}
