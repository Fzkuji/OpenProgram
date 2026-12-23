"use client";

/**
 * Talking with the assistant (lib/voice/conversation.ts): the button before
 * the send button of an empty input box, and the card above the box while a
 * conversation goes on. The card says what is happening and which services
 * write down the user's words and read the replies aloud.
 */
import { useEffect, useLayoutEffect, useRef } from "react";
import { AudioLines, VolumeX, X } from "lucide-react";

import { Button, buttonVariants } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useAwaitingAnswer } from "@/lib/chat/decisions/answer-wait";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import {
  endVoiceConversation, joinConversation, setDecisionOpen, startVoiceConversation, stopSpeaking, useVoiceConversation,
  type ConversationPhase,
} from "@/lib/voice/conversation";
import { addToDraft, type RunningSendMode, type SubmitPayload } from "../submit/use-chat-submit";
import styles from "./voice-conversation.module.css";

/** Whether the voice conversation is with this chat. */
export function useTalking(chat: string | null): boolean {
  return useVoiceConversation((s) => chat !== null && s.chat === chat);
}

/** Lets the conversation send through this composer while it is with `chat`. */
export function useConversationComposer({ chat, talking, blocked, submit }: {
  chat: string | null;
  talking: boolean;
  /** Something else uses the microphone here. */
  blocked: boolean;
  submit: (mode: RunningSendMode, own: SubmitPayload) => Promise<boolean>;
}): void {
  const latest = useRef(submit);
  useLayoutEffect(() => { latest.current = submit; });
  useEffect(() => {
    if (!talking) return;
    return joinConversation({
      send: (text) => latest.current("steer", { text }),
      toDraft: (text) => addToDraft(chat, text),
    });
  }, [chat, talking]);
  const deciding = useAwaitingAnswer(talking ? chat : null);
  useEffect(() => { if (talking) setDecisionOpen(deciding); }, [talking, deciding]);
  useEffect(() => { if (talking && blocked) endVoiceConversation(); }, [talking, blocked]);
}

export function VoiceConversationButton({ chat }: { chat: string }) {
  const { text } = useTranslation();
  const label = text("Voice conversation", "语音对话");
  return (
    <HoverTip
      label={(
        <TipBody
          title={label}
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
  const { phase, level, recognizer, reader } = useVoiceConversation();
  const phases: Record<ConversationPhase, string> = {
    starting: text("Starting…", "正在启动…"),
    listening: text("Listening. Speak, then pause to send.", "正在听，说完停顿一下即发送。"),
    hearing: text("Hearing you…", "正在听你说…"),
    transcribing: text("Transcribing…", "正在转写…"),
    working: text("Working. Speak to add to this turn.", "正在处理，可以继续说话补充。"),
    speaking: text("Speaking. Speak to interrupt.", "正在朗读，开口即可打断。"),
    deciding: text("Answer the request above first. Nothing you say is sent.", "请先处理上方的请求，此时说的话不会发送。"),
  };
  const recognizers: Record<string, string> = {
    openai: "OpenAI", groq: "Groq", local: text("local whisper.cpp", "本机 whisper.cpp"),
  };
  const readers: Record<string, string> = {
    none: text("system voice", "系统语音"), openai: "OpenAI", elevenlabs: "ElevenLabs", "edge-tts": "Microsoft Edge",
  };
  const heardBy = recognizers[recognizer] ?? recognizer;
  const readBy = readers[reader] ?? reader;
  return (
    <section className={styles.card} aria-label={text("Voice conversation", "语音对话")} data-voice-conversation={phase}>
      <span className={styles.dot} style={{ transform: `scale(${1 + level})` }} aria-hidden="true" />
      <div className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2.5">
        <span className={styles.phase} role="status">{phases[phase]}</span>
        {recognizer ? (
          <span className={styles.engines}>
            {text(`Recognition: ${heardBy} · Voice: ${readBy}`, `识别：${heardBy} · 朗读：${readBy}`)}
          </span>
        ) : null}
      </div>
      {phase === "speaking" ? (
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
