/**
 * Reading aloud and talking with a chat, as far as every window needs them:
 * what goes on now, and beginning or ending it. The player (read-aloud.ts)
 * and the conversation (conversation.ts) are loaded by the first use.
 */
import { create } from "zustand";

import { encodeWav } from "./segmenter";

interface ReadAloudState {
  /** The message being read; null when none is. */
  id: string | null;
  /** Whether a voice is heard now, not while the next piece is awaited. */
  sounding: boolean;
}

export const useReadAloud = create<ReadAloudState>(() => ({ id: null, sounding: false }));

export type ConversationPhase =
  | "starting"
  /** Waits for the user to speak. */
  | "listening"
  /** The user speaks. */
  | "hearing"
  /** What was said is turned into text. */
  | "transcribing"
  /** The agent works and says nothing. */
  | "working"
  | "speaking"
  /** A request in the chat waits for the user's decision. */
  | "deciding"
  /** Someone dictates, here or in another window. */
  | "held";

interface VoiceConversationState {
  /** The chat talked with; null while there is no conversation. */
  chat: string | null;
  phase: ConversationPhase;
  /** The microphone's loudness, 0..1 in tenths. */
  level: number;
  /** The engine that writes down the user's words: openai, groq or local. */
  recognizer: string;
  /** The service that reads replies aloud; "none" is the system voice. */
  reader: string;
  /** How the request that waits is decided: by voice, or on the screen only. */
  request: "voice" | "screen" | null;
  /** What just happened and is worth a word on the card; "" most of the time. */
  note: string;
}

export const NOT_TALKING: VoiceConversationState = {
  chat: null, phase: "starting", level: 0, recognizer: "", reader: "", request: null, note: "",
};

export const useVoiceConversation = create<VoiceConversationState>(() => NOT_TALKING);

/** The one element that plays: a phone's browser lets it play later once it has played during a press. */
let element: HTMLAudioElement | null = null;

export function player(): HTMLAudioElement {
  element ??= new Audio();
  return element;
}

/** Lets a phone's browser read aloud later without another press: it allows
 *  speech and audio only after a first use made during one. */
export function unlockVoices(): void {
  if (typeof window === "undefined" || !navigator.maxTouchPoints) return;
  if (!element && typeof Audio !== "undefined") {
    element = new Audio(URL.createObjectURL(new Blob([encodeWav(new Float32Array(160), 16_000)], { type: "audio/wav" })));
    void element.play().catch(() => {});
  }
  if (!window.speechSynthesis || typeof SpeechSynthesisUtterance === "undefined" || window.speechSynthesis.speaking) return;
  const silent = new SpeechSynthesisUtterance(" ");
  silent.volume = 0;
  window.speechSynthesis.speak(silent);
}

/** Read `markdown` aloud, or stop when it is the one being read. Called on the user's press,
 *  the only moment a phone lets a page unlock its voices. */
export async function toggleReading(id: string, markdown: string): Promise<void> {
  if (useReadAloud.getState().id !== id) unlockVoices();
  await (await import("./read-aloud")).toggleReading(id, markdown);
}

/** Stop the voice; the rest of this reply is not read. */
export async function stopSpeaking(): Promise<void> {
  (await import("./read-aloud")).stopReading();
}

/** Talk with `chat`; also called on the user's press. */
export async function startVoiceConversation(chat: string): Promise<void> {
  unlockVoices();
  await (await import("./conversation")).startVoiceConversation(chat);
}

export async function endVoiceConversation(): Promise<void> {
  (await import("./conversation")).endVoiceConversation();
}
