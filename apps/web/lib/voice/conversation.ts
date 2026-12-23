/**
 * Voice conversation with a chat: the microphone stays open, what the user
 * says is sent when they pause, the reply is read aloud while it is written,
 * and the voice stops as soon as the user speaks over it.
 *
 * Speech becomes text through the engine of voice input
 * (`/api/voice/transcribe`), the reply becomes speech through the player of
 * Read aloud (read-aloud.ts), so both follow Settings → Voice. Nothing is
 * downloaded: a local model that is not here yet is named instead.
 *
 * One conversation per window. It belongs to the chat it was started in and
 * ends when no composer shows that chat any more. A message said while the
 * agent works is added to its turn, as Enter does. While a request waits for
 * the user's decision nothing is sent: a spoken word would decline it.
 */
import { create } from "zustand";

import { isLive, isSettled } from "@/lib/chat/transcript/model/row-status";
import { showToast, type ToastLink } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { useSessionStore, type ChatMsg } from "@/lib/session-store";
import { subscribeRowText } from "@/lib/session-store/row-text";
import { VOICE_STATUS_URL } from "@/lib/settings/settings-urls";

import { BargeIn } from "./barge-in";
import { microphoneErrorText } from "./microphone-error";
import {
  openReading, pauseReading, resumeReading, stopReading, systemVoicesReady, useReadAloud, type SpokenText,
} from "./read-aloud";
import { FRAME_MS, VoiceRecorder } from "./recorder";
import { joinPhrase } from "./segmenter";
import { SpeechFeed } from "./speech-feed";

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
  | "deciding";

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
}

const OFF: VoiceConversationState = { chat: null, phase: "starting", level: 0, recognizer: "", reader: "" };

export const useVoiceConversation = create<VoiceConversationState>(() => OFF);

/** The composer of the chat. */
export interface ConversationHost {
  /** Send `text` as a message; false when it was not taken. */
  send(text: string): Promise<boolean>;
  /** Put text that was not sent into the input box. */
  toDraft(text: string): void;
}

/** GET /api/voice/status, as far as a conversation needs it. */
interface VoiceStatus {
  resolved_engine?: string | null;
  engines?: { id: string; available: boolean; model_ready?: boolean }[];
  speech?: { provider?: string; engines?: { id: string; available: boolean }[] };
}

/** The pause after which what was said is sent: longer than the one that
 *  ends a phrase, so a breath between two sentences does not send half. */
const SEND_FRAMES = Math.ceil(1200 / FRAME_MS);
/** Frames of sound in a row that count as talking, not as a click. */
const TALK_FRAMES = 3;
/** Sound kept from before an interruption was noticed. */
const ONSET_MS = 600;
/** Transcriptions failing in a row before the conversation ends. */
const MAX_FAILURES = 3;
/** The time a chat may be without a composer, as when it is drawn anew. */
const HOST_GAP_MS = 1000;

const VOICE_SETTINGS = "/settings/voice";
/** Whisper's words for sound without speech: "[BLANK_AUDIO]", "(music)". */
const NO_SPEECH = /^(?:\s*[[(（【*♪][^\])）】*♪]*[\])）】*♪])+\s*$/;

let current: Conversation | null = null;
let host: ConversationHost | null = null;

export async function startVoiceConversation(chat: string): Promise<void> {
  endVoiceConversation();
  const conversation = current = new Conversation(chat);
  useVoiceConversation.setState({ ...OFF, chat });
  await conversation.open();
}

export function endVoiceConversation(): void {
  const ending = current;
  current = null;
  ending?.close();
  if (ending) useVoiceConversation.setState(OFF);
}

/** Stop the voice; the rest of this reply is not read. */
export function stopSpeaking(): void {
  stopReading();
}

/** Tells the conversation that a request waits for the user's decision. */
export function setDecisionOpen(open: boolean): void {
  if (current) current.deciding = open;
}

/** The composer showing the chat takes part until the returned call. */
export function joinConversation(next: ConversationHost): () => void {
  host = next;
  return () => {
    if (host !== next) return;
    host = null;
    setTimeout(() => { if (!host) endVoiceConversation(); }, HOST_GAP_MS);
  };
}

/** The newest reply of the chat; notices and cards are no replies. */
function newestReply(chat: string): ChatMsg | undefined {
  const { messageOrder, rowsByView } = useSessionStore.getState();
  const order = messageOrder[chat] ?? [];
  for (let at = order.length - 1; at >= 0; at--) {
    const row = rowsByView[chat]?.[order[at]!];
    if (row?.role === "assistant" && row.rowKind === "assistant") return row;
  }
  return undefined;
}

/** The parts of a reply that are read: its text, not its thinking or tools. */
function replyTexts(row: ChatMsg): { text: string; closed: boolean }[] {
  const settled = isSettled(row.status);
  const blocks = row.blocks ?? [];
  const texts = blocks.flatMap((block, at) =>
    block.type === "text" ? [{ text: block.text ?? "", closed: settled || at < blocks.length - 1 }] : []);
  if (texts.length || (blocks.length && !settled)) return texts;
  return row.content ? [{ text: row.content, closed: settled }] : [];
}

class Conversation {
  deciding = false;

  private readonly chat: string;
  private recorder: VoiceRecorder | null = null;
  private readonly barge = new BargeIn();
  private readonly unsubscribe: (() => void)[] = [];

  /** What was said and not sent yet, by phrase. */
  private phrases: string[] = [];
  private pending = 0;
  private failures = 0;
  /** Frames of sound in a row, and frames since the user last talked. */
  private talking = 0;
  private quiet = 0;
  /** The user spoke over the voice, which is held until the words are known. */
  private interrupted = false;

  /** The reply being read: from which text on, and what was handed over. */
  private reply: { id: string; from: number; feeds: SpeechFeed[]; spoken: SpokenText | null } | null = null;
  /** A message was sent and its reply has not begun. */
  private expecting = false;

  constructor(chat: string) {
    this.chat = chat;
  }

  async open(): Promise<void> {
    const status = await fetch(VOICE_STATUS_URL).then(async (r) => await r.json() as VoiceStatus).catch(() => null);
    if (current !== this) return;
    if (!status) return this.fail(translateText("Could not reach the worker.", "无法连接后台。"));
    const recognizer = status.engines?.find((row) => row.id === status.resolved_engine);
    if (!recognizer?.available) {
      return this.fail(translateText(
        "No speech engine is set up. Choose one in Settings → Voice.",
        "还没有可用的语音识别服务，请在 设置 → 语音 里选择。",
      ), VOICE_SETTINGS);
    }
    if (recognizer.id === "local" && recognizer.model_ready === false) {
      return this.fail(translateText(
        "The speech model for this computer is not downloaded yet. Download it in Settings → Features, or choose another engine in Settings → Voice.",
        "本机的语音识别模型还没有下载。请在 设置 → 功能 里下载，或在 设置 → 语音 里换一个服务。",
      ), "/settings/features");
    }
    const reader = status.speech?.provider ?? "none";
    const usable = reader === "none"
      ? await systemVoicesReady()
      : Boolean(status.speech?.engines?.find((row) => row.id === reader)?.available);
    if (current !== this) return;
    if (!usable) {
      return this.fail(reader === "none"
        ? translateText("This computer offers the page no voice. Choose a voice service in Settings → Voice.",
          "这台电脑没有可供页面使用的语音，请在 设置 → 语音 里选择朗读服务。")
        : translateText("The voice service chosen in Settings → Voice is not usable here.",
          "设置 → 语音 里选择的朗读服务在这里无法使用。"), VOICE_SETTINGS);
    }
    const recorder = new VoiceRecorder({
      onLevel: (level, speaking) => this.frame(level, speaking),
      onPhrase: (wav) => void this.transcribe(wav),
      onEnded: () => this.fail(translateText("The microphone was disconnected.", "麦克风已断开。")),
    });
    try {
      await recorder.start();
    } catch (error) {
      // A half-opened recorder may hold the stream.
      recorder.cancel();
      if (current === this) this.fail(microphoneErrorText(error, translateText));
      return;
    }
    if (current !== this) return recorder.cancel();
    stopReading();
    this.recorder = recorder;
    this.skipWritten();
    this.unsubscribe.push(
      useSessionStore.subscribe(() => this.follow()),
      subscribeRowText(this.chat, null, () => this.follow()),
    );
    useVoiceConversation.setState({ recognizer: recognizer.id, reader, phase: "listening" });
  }

  close(): void {
    this.recorder?.cancel();
    this.recorder = null;
    for (const stop of this.unsubscribe) stop();
    if (this.reply?.spoken) stopReading();
    const left = this.takePhrases();
    if (left) host?.toDraft(left);
  }

  private fail(message: string, settings?: string): void {
    if (current !== this) return;
    const link: ToastLink | undefined = settings
      ? { label: translateText("Settings", "设置"), href: settings } : undefined;
    showToast(message, { tone: "error", duration: 8000, link });
    endVoiceConversation();
  }

  // ------------------------------------------------------------ listening

  private frame(level: number, speaking: boolean): void {
    if (current !== this || !this.recorder) return;
    const wasInAir = this.barge.voiceInAir;
    const over = this.barge.push(level, speaking, useReadAloud.getState().sounding);
    if (this.deciding) {
      this.recorder.restart();
      this.talking = 0;
    } else {
      if (over && !this.interrupted) {
        pauseReading();
        this.interrupted = true;
        this.recorder.restart(ONSET_MS);
      }
      if (this.deaf) {
        this.talking = 0;
      } else {
        // What was heard of the assistant's own voice is not the user's.
        if (wasInAir && !this.interrupted) this.recorder.restart();
        this.talking = speaking ? this.talking + 1 : 0;
        this.quiet = this.talking >= TALK_FRAMES || over ? 0 : this.quiet + 1;
        this.sendWhenQuiet();
      }
    }
    this.show(level);
  }

  /** The microphone hears the assistant, not the user. */
  private get deaf(): boolean {
    return this.barge.voiceInAir && !this.interrupted;
  }

  private async transcribe(wav: Blob): Promise<void> {
    if (current !== this || this.deaf || this.deciding) return;
    const phrases = this.phrases;
    const at = phrases.push("") - 1;
    this.pending += 1;
    try {
      const response = await fetch("/api/voice/transcribe", {
        method: "POST", headers: { "Content-Type": "audio/wav" }, body: wav,
      });
      const body = await response.json().catch(() => ({})) as { text?: unknown; error?: unknown; detail?: unknown };
      if (!response.ok || body.error) {
        throw new Error(errorDetailText(body.error ?? body.detail, translateText("Transcription failed.", "转写失败。")));
      }
      const text = typeof body.text === "string" ? body.text.trim() : "";
      phrases[at] = NO_SPEECH.test(text) ? "" : text;
      this.failures = 0;
    } catch (error) {
      if (current !== this) return;
      const reason = error instanceof Error ? error.message : String(error);
      this.failures += 1;
      if (this.failures >= MAX_FAILURES) this.fail(reason, VOICE_SETTINGS);
      else showToast(reason, { tone: "error" });
    } finally {
      this.pending -= 1;
    }
  }

  private takePhrases(): string {
    const said = this.phrases.reduce((all, phrase) => all + joinPhrase(all, phrase), "");
    this.phrases = [];
    return said;
  }

  private sendWhenQuiet(): void {
    if (this.pending || this.quiet < SEND_FRAMES) return;
    // An interruption without a phrase yet: one may still be in the recorder.
    if (!this.phrases.length && !(this.interrupted && this.quiet >= 2 * SEND_FRAMES)) return;
    const said = this.takePhrases();
    const interrupted = this.interrupted;
    this.interrupted = false;
    if (said) void this.send(said);
    // A cough or a noise: the voice goes on where it stopped.
    else if (interrupted) resumeReading();
  }

  private async send(said: string): Promise<void> {
    // What was written before this message is not read any more.
    stopReading();
    this.skipWritten();
    this.expecting = true;
    const to = host;
    const sent = to ? await to.send(said).catch(() => false) : false;
    if (sent) return;
    to?.toDraft(said);
    this.fail(translateText("The message was not sent. It is in the input box.", "消息没有发出，已放进输入框。"));
  }

  // ------------------------------------------------------------- speaking

  /** Read only what is written from now on. */
  private skipWritten(): void {
    const row = newestReply(this.chat);
    this.reply = row ? { id: row.id, from: replyTexts(row).length, feeds: [], spoken: null } : null;
  }

  private follow(): void {
    const row = newestReply(this.chat);
    if (!row) return;
    if (this.reply?.id !== row.id) {
      this.reply?.spoken?.end();
      // An old reply comes to the end when another version is shown.
      const fresh = this.expecting || isLive(row.status);
      this.expecting = false;
      this.reply = { id: row.id, from: fresh ? 0 : Infinity, feeds: [], spoken: null };
    }
    const reply = this.reply;
    replyTexts(row).forEach(({ text, closed }, at) => {
      if (at < reply.from) return;
      const words = (reply.feeds[at] ??= new SpeechFeed()).take(text, closed);
      if (words) (reply.spoken ??= openReading(row.id)).say(words);
    });
    if (isSettled(row.status)) reply.spoken?.end();
  }

  private show(level: number): void {
    const phase: ConversationPhase = this.deciding ? "deciding"
      : this.interrupted || this.talking >= TALK_FRAMES ? "hearing"
      : this.pending || this.phrases.length ? "transcribing"
      : this.barge.voiceInAir ? "speaking"
      : useSessionStore.getState().runningTasks[this.chat] ? "working"
      : "listening";
    const shown = useVoiceConversation.getState();
    const rounded = phase === "hearing" || phase === "listening" ? Math.round(level * 10) / 10 : 0;
    if (shown.phase !== phase || shown.level !== rounded) useVoiceConversation.setState({ phase, level: rounded });
  }
}
