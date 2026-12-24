"use client";

/**
 * Talking with the assistant (lib/voice/conversation.ts): the button before
 * the send button of an empty input box, and the card above the box while a
 * conversation goes on. The card says what is happening and which services
 * write down the user's words and read the replies aloud.
 */
import { useEffect, useLayoutEffect, useMemo, useRef } from "react";
import { AudioLines, VolumeX, X } from "lucide-react";

import { Button, buttonVariants } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { addToDraft } from "@/lib/chat/add-to-draft";
import { openDecisionFor, sendWaitAnswer } from "@/lib/chat/decisions/answer-wait";
import { useDecisionDrafts, type DecisionDraft } from "@/lib/chat/decisions/decision-drafts";
import { useDecisionSubmissions } from "@/lib/chat/decisions/decision-submissions";
import { translateText, useTranslation } from "@/lib/i18n";
import { useShortcut, useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { useSessionStore } from "@/lib/session-store";
import { cn } from "@/lib/utils";
import {
  endVoiceConversation, joinConversation, setOpenRequest, startVoiceConversation, stopSpeaking, useVoiceConversation,
  type ConversationPhase,
} from "@/lib/voice/conversation";
import { useReadAloud } from "@/lib/voice/read-aloud";
import type { RequestInfo, SpokenPick } from "@/lib/voice/spoken-request";
import type { RunningSendMode, SubmitPayload } from "../submit/use-chat-submit";
import { requestInfo } from "./request-info";
import { toggleVoiceConversation } from "./toggle-voice";
import styles from "./voice-conversation.module.css";

/** Whether the voice conversation is with this chat. */
export function useTalking(chat: string | null): boolean {
  return useVoiceConversation((s) => chat !== null && s.chat === chat);
}

const NEW_DRAFT: DecisionDraft = {
  answers: [], stepIndex: 0, collapsed: false, discussionOpen: false, feedback: "", feedbackLocked: false,
};

/** The answers given by voice appear on the card of a group of questions as if they were picked there. */
function showPicks({ decision }: RequestInfo, picks: readonly SpokenPick[]): void {
  const questions = decision.kind === "ask_many" ? decision.questions ?? [] : [];
  if (!questions.length || !picks.length) return;
  const key = JSON.stringify([decision.sessionId, decision.id]);
  const { drafts, setDraft } = useDecisionDrafts.getState();
  const draft = drafts[key] ?? NEW_DRAFT;
  setDraft(key, {
    ...draft,
    stepIndex: Math.min(picks.length, questions.length - 1),
    answers: questions.map((_, at) => picks[at]
      ? { picked: new Set(picks[at].picked), custom: picks[at].custom }
      : draft.answers[at] ?? { picked: new Set<string>(), custom: "" }),
  });
}

/** The shortcut starts and ends a voice conversation with the chat in front. */
export function useVoiceConversationShortcut(chat: string | null, inFront: boolean, enabled: boolean): void {
  useShortcut("chat.voiceConversation", () => {
    if (!chat || !inFront) return false;
    toggleVoiceConversation(chat);
    return true;
  }, Boolean(chat) && enabled);
}

/** Lets the conversation send through this composer while it is with `chat`. */
export function useConversationComposer({ chat, talking, blocked, submit, stop }: {
  chat: string | null;
  talking: boolean;
  /** Something else uses the microphone here. */
  blocked: boolean;
  submit: (mode: RunningSendMode, own: SubmitPayload) => Promise<boolean>;
  /** The composer's Stop. */
  stop: () => void;
}): void {
  const latest = useRef({ submit, stop });
  useLayoutEffect(() => { latest.current = { submit, stop }; });
  useEffect(() => {
    if (!talking || !chat) return;
    return joinConversation({
      send: (text) => latest.current.submit("steer", { text }),
      toDraft: (text) => addToDraft(chat, text),
      stop: () => {
        if (!useSessionStore.getState().runningTasks[chat] && !openDecisionFor(chat)) return false;
        latest.current.stop();
        return true;
      },
      answer: async ({ decision }, action, value) => {
        // The version that can be answered may have moved since the request was read out.
        const { pendingDecisions, dequeueDecision } = useSessionStore.getState();
        const open = pendingDecisions.find((one) => one.id === decision.id);
        return Boolean(open && await sendWaitAnswer(open, action, value, translateText, dequeueDecision));
      },
      showPicks,
    });
  }, [chat, talking]);
  const pending = useSessionStore((s) => s.pendingDecisions);
  const submissions = useDecisionSubmissions((s) => s.submissions);
  const { text } = useTranslation();
  const request = useMemo(() => {
    const open = talking ? openDecisionFor(chat) : null;
    return open ? requestInfo(open, submissions[open.id]?.status === "unknown", text) : null;
    // `openDecisionFor` reads both stores.
  }, [chat, talking, pending, submissions, text]);
  useEffect(() => { if (talking) setOpenRequest(request); }, [talking, request]);
  useEffect(() => { if (talking && blocked) endVoiceConversation(); }, [talking, blocked]);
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

export function VoiceConversationCard() {
  const { text } = useTranslation();
  const { phase, level, recognizer, reader, request, note } = useVoiceConversation();
  const sounding = useReadAloud((s) => s.sounding);
  const phases: Record<ConversationPhase, string> = {
    starting: text("Starting…", "正在启动…"),
    listening: text("Listening. Speak, then pause to send.", "正在听，说完停顿一下即发送。"),
    hearing: text("Hearing you…", "正在听你说…"),
    transcribing: text("Transcribing…", "正在转写…"),
    working: text("Working. Speak to add to this turn.", "正在处理，可以继续说话补充。"),
    speaking: text("Speaking. Speak to interrupt.", "正在朗读，开口即可打断。"),
    deciding: request === "screen"
      ? text("Decide the request above on the screen.", "请在屏幕上处理上方的请求。")
      : text("Answer the request above, by voice or on its card.", "请回答上方的请求，可以说出来，也可以在卡片上点选。"),
    held: text("Waiting while you dictate elsewhere.", "你正在别处听写，对话暂停。"),
  };
  const recognizers: Record<string, string> = {
    openai: "OpenAI", groq: "Groq", local: text("local whisper.cpp", "本机 whisper.cpp"),
  };
  const readers: Record<string, string> = {
    none: text("system voice", "系统语音"), openai: "OpenAI", elevenlabs: "ElevenLabs",
  };
  const heardBy = recognizers[recognizer] ?? recognizer;
  const readBy = readers[reader] ?? reader;
  return (
    <section className={styles.card} aria-label={text("Voice conversation", "语音对话")} data-voice-conversation={phase}>
      <span className={styles.dot} style={{ transform: `scale(${1 + level})` }} aria-hidden="true" />
      <div className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2.5">
        <span className={styles.phase} role="status">{note || phases[phase]}</span>
        {recognizer ? (
          <span className={styles.engines}>
            {text(`Recognition: ${heardBy} · Voice: ${readBy}`, `识别：${heardBy} · 朗读：${readBy}`)}
          </span>
        ) : null}
      </div>
      {phase === "speaking" || (phase === "deciding" && sounding) ? (
        <Button variant="ghost" size="xs" onClick={stopSpeaking}>
          <VolumeX aria-hidden="true" />
          {text("Stop reading", "停止朗读")}
        </Button>
      ) : null}
      <Button variant="ghost" size="xs" onClick={endVoiceConversation}>
        <X aria-hidden="true" />
        {text("End", "结束")}
      </Button>
    </section>
  );
}
