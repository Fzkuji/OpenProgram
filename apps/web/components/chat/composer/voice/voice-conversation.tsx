"use client";

/**
 * The card above the input box while a voice conversation goes on
 * (lib/voice/conversation.ts), loaded with the first one. It says what is
 * happening and which services write down the user's words and read the
 * replies aloud, and lets the conversation send through the composer. The
 * button that begins one is in voice-conversation-button.tsx.
 */
import { useEffect, useLayoutEffect, useMemo, useRef } from "react";
import { VolumeX, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { addToDraft } from "@/lib/chat/add-to-draft";
import { openDecisionFor, sendWaitAnswer } from "@/lib/chat/decisions/answer-wait";
import { useDecisionDrafts, type DecisionDraft } from "@/lib/chat/decisions/decision-drafts";
import { useDecisionSubmissions } from "@/lib/chat/decisions/decision-submissions";
import { translateText, useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import { joinConversation, setOpenRequest } from "@/lib/voice/conversation";
import { endVoiceConversation, stopSpeaking, useReadAloud, useVoiceConversation, type ConversationPhase } from "@/lib/voice/on-demand";
import type { RequestInfo, SpokenPick } from "@/lib/voice/spoken-request";
import type { RunningSendMode, SubmitPayload } from "../submit/use-chat-submit";
import { requestInfo } from "./request-info";
import styles from "./voice-conversation.module.css";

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

interface ComposerPart {
  /** Something else uses the microphone here. */
  blocked: boolean;
  submit: (mode: RunningSendMode, own: SubmitPayload) => Promise<boolean>;
  /** The composer's Stop. */
  stop: () => void;
}

/** Lets the conversation send through this composer while it is with `chat`. */
export function useConversationComposer({ chat, talking, blocked, submit, stop }: {
  chat: string | null;
  talking: boolean;
} & ComposerPart): void {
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
  useEffect(() => { if (talking && blocked) void endVoiceConversation(); }, [talking, blocked]);
}

/** The conversation of the composer's chat: its card, and its part in the composer. */
export function VoiceConversation({ chat, ...composer }: { chat: string | null } & ComposerPart) {
  useConversationComposer({ chat, talking: true, ...composer });
  return <VoiceConversationCard />;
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
        <Button variant="ghost" size="xs" onClick={() => void stopSpeaking()}>
          <VolumeX aria-hidden="true" />
          {text("Stop reading", "停止朗读")}
        </Button>
      ) : null}
      <Button variant="ghost" size="xs" onClick={() => void endVoiceConversation()}>
        <X aria-hidden="true" />
        {text("End", "结束")}
      </Button>
    </section>
  );
}
