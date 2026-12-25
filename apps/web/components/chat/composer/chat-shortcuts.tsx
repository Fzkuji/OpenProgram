"use client";

import { memo } from "react";

import { toggleCompare } from "@/lib/chat/compare/compare-state";
import { toggleSideQuestions } from "@/lib/chat/side-question-state";
import { useShortcut } from "@/lib/keybindings/use-keybindings";
import { useSessionStore } from "@/lib/session-store";
import { toggleVoiceConversation } from "./voice/toggle-voice";

/** The shortcuts of a chat's composer that belong to the chat in front: a
 *  question on the side, comparing models and a voice conversation. A
 *  component of its own, so that a typed letter does not register them again.
 *  `bound` is a pane's composer; `talks` is false under a function's form. */
export const ChatShortcuts = memo(function ChatShortcuts({ sessionId, chat, bound, talks }: {
  sessionId: string | null;
  chat: string | null;
  bound: boolean;
  talks: boolean;
}) {
  const sessionInFront = useSessionStore((s) => !bound || s.currentSessionId === sessionId);
  const chatInFront = useSessionStore((s) => !bound || (s.activeChatKey ?? s.currentSessionId) === chat);
  useShortcut("chat.sideQuestion", () => {
    if (!sessionId || !sessionInFront) return false;
    toggleSideQuestions(sessionId);
    return true;
  }, Boolean(sessionId));
  useShortcut("chat.compareModels", () => {
    if (!chat || !chatInFront) return false;
    toggleCompare(chat);
    return true;
  }, Boolean(chat));
  useShortcut("chat.voiceConversation", () => {
    if (!chat || !chatInFront) return false;
    toggleVoiceConversation(chat);
    return true;
  }, Boolean(chat) && talks);
  return null;
});
