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
 * agent works is added to its turn, as Enter does; "stop" said alone ends the
 * turn. A request that waits for the user's decision is read out and takes
 * what is said next as its answer (spoken-request.ts), never as a message.
 *
 * A phrase that could not be transcribed holds the message back: what was
 * understood goes into the input box, since a gap can turn its meaning around.
 *
 * While someone dictates, in any window, the conversation neither listens nor
 * speaks. One that begins in another window ends this one (microphone-use.ts).
 */
import { create } from "zustand";

import { isLive, isSettled } from "@/lib/chat/transcript/model/row-status";
import { showToast, type ToastLink } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import type { WaitCommand } from "@/lib/net/execution/execution-client";
import { useSessionStore, type ChatMsg } from "@/lib/session-store";
import { subscribeRowText } from "@/lib/session-store/row-text";
import { VOICE_STATUS_URL } from "@/lib/settings/settings-urls";

import { BargeIn } from "./barge-in";
import { microphoneErrorText } from "./microphone-error";
import {
  openReading, pauseReading, resumeReading, stopReading, systemVoicesReady, unlockVoices, useReadAloud, type SpokenText,
} from "./read-aloud";
import { dictating, onConversationElsewhere, reportConversation } from "./microphone-use";
import { FRAME_MS, VoiceRecorder } from "./recorder";
import { joinPhrase } from "./segmenter";
import { SpeechFeed } from "./speech-feed";
import { recognizerOf, recognizerProblem, transcribePhrase, VOICE_SETTINGS, type VoiceStatus } from "./speech-service";
import { spokenCommand } from "./spoken-commands";
import { SpokenRequest, type RequestInfo, type SpokenPick } from "./spoken-request";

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

const OFF: VoiceConversationState = {
  chat: null, phase: "starting", level: 0, recognizer: "", reader: "", request: null, note: "",
};

export const useVoiceConversation = create<VoiceConversationState>(() => OFF);

/** The composer of the chat. */
export interface ConversationHost {
  /** Send `text` as a message; false when it was not taken. */
  send(text: string): Promise<boolean>;
  /** Put text that was not sent into the input box. */
  toDraft(text: string): void;
  /** End the running turn; false when none runs. */
  stop(): boolean;
  /** Answer or decline a request; false when that is not confirmed. */
  answer(request: RequestInfo, action: WaitCommand["action"], value: unknown): Promise<boolean>;
  /** Show the answers given so far on the request's card. */
  showPicks(request: RequestInfo, picks: readonly SpokenPick[]): void;
}

/** The pause after which what was said is sent: longer than the one that
 *  ends a phrase, so a breath between two sentences does not send half. */
const SEND_FRAMES = Math.ceil(1200 / FRAME_MS);
/** The pause after which a request that appeared while the user spoke is taken up:
 *  the phrase has ended and belongs to the message, not to the request. */
const REQUEST_FRAMES = Math.ceil(800 / FRAME_MS);
/** How long the card shows a note. */
const NOTE_MS = 6000;
/** Frames of sound in a row that count as talking, not as a click. */
const TALK_FRAMES = 3;
/** Sound kept from before an interruption was noticed. */
const ONSET_MS = 600;
/** Transcriptions failing in a row before the conversation ends. */
const MAX_FAILURES = 3;
/** A microphone that gives no voice for this long after the start may be muted, or the wrong one. */
const UNHEARD_FRAMES = Math.ceil(12_000 / FRAME_MS);
/** The time a chat may be without a composer, as when it is drawn anew. */
const HOST_GAP_MS = 1000;

/** What was said, by phrase; `lost` is why one of them is missing. */
type Phrases = string[] & { lost?: string };

/** Says that a phrase is missing; `kept`: the others are in the input box. */
function sayLost(reason: string, kept: boolean): void {
  showToast(kept
    ? translateText(`A phrase could not be transcribed: ${reason} The rest is in the input box and was not sent.`,
      `有一句话没能转写：${reason} 其余内容已放进输入框，没有发送。`)
    : translateText(`What you said could not be transcribed: ${reason}`, `刚才的话没能转写：${reason}`), { tone: "error", duration: 8000 });
}

let current: Conversation | null = null;
let host: ConversationHost | null = null;

export async function startVoiceConversation(chat: string): Promise<void> {
  endVoiceConversation();
  // Called on the user's own press, the only moment a phone lets a page unlock its voices.
  unlockVoices();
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

/** Tells the conversation which request waits for the user's decision. */
export function setOpenRequest(request: RequestInfo | null): void {
  current?.setRequest(request);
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

function joined(phrases: Phrases): string {
  return phrases.reduce((all, phrase) => all + joinPhrase(all, phrase), "");
}

class Conversation {
  private readonly chat: string;
  private recorder: VoiceRecorder | null = null;
  private readonly barge = new BargeIn();
  private readonly unsubscribe: (() => void)[] = [];

  /** What was said and not sent yet, by phrase. */
  private phrases: Phrases = [];
  private pending = 0;
  /** Set at the end: puts what was said into the input box, once all of it is text. */
  private leave: (() => void) | null = null;
  private failures = 0;
  /** Frames of sound in a row, and frames since the user last talked. */
  private talking = 0;
  private quiet = 0;
  /** The user spoke over the voice, which is held until the words are known. */
  private interrupted = false;
  /** Someone dictates: what is heard is not for the conversation. */
  private held = false;
  /** Frames since the start without a voice; -1 once the user was heard. */
  private unheard = 0;

  /** The reply being read: from which text on, and what was handed over. */
  private reply: { id: string; from: number; feeds: SpeechFeed[]; spoken: SpokenText | null; over: boolean } | null = null;
  /** A message was sent and its reply has not begun. */
  private expecting = false;

  /** The request that waits, as the chat shows it. */
  private waiting: RequestInfo | null = null;
  /** The request being asked by voice; it follows `waiting` once the user pauses. */
  private request: SpokenRequest | null = null;
  /** What was said before the request and is sent after it. */
  private before: Phrases = [];
  /** Words of the request to read as soon as nothing else is read. */
  private toSay = "";
  /** The request's own reading. */
  private asking = false;
  /** An answer is on its way. */
  private answering = false;
  private noteTimer: ReturnType<typeof setTimeout> | null = null;
  private wake: WakeLockSentinel | null = null;

  constructor(chat: string) {
    this.chat = chat;
  }

  async open(): Promise<void> {
    const status = await fetch(VOICE_STATUS_URL).then(async (r) => await r.json() as VoiceStatus).catch(() => null);
    if (current !== this) return;
    if (!status) return this.fail(translateText("Could not reach the worker.", "无法连接后台。"));
    const problem = recognizerProblem(status, translateText);
    if (problem) return this.fail(problem.message, problem.href);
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
    reportConversation();
    this.unsubscribe.push(onConversationElsewhere(() => {
      if (current !== this) return;
      showToast(translateText("The voice conversation ended here: one began in another window.", "语音对话已在另一个窗口开始，这里的已结束。"), { tone: "info" });
      endVoiceConversation();
    }));
    this.unsubscribe.push(
      useSessionStore.subscribe(() => this.follow()),
      subscribeRowText(this.chat, null, () => this.follow()),
    );
    useVoiceConversation.setState({ recognizer: recognizerOf(status)?.id ?? status.resolved_engine ?? "", reader, phase: "listening" });
    void this.stayAwake();
    // The browser takes the lock back each time the page is hidden.
    const visible = () => { if (document.visibilityState === "visible") void this.stayAwake(); };
    globalThis.document?.addEventListener("visibilitychange", visible);
    this.unsubscribe.push(() => globalThis.document?.removeEventListener("visibilitychange", visible));
  }

  close(): void {
    this.recorder?.cancel();
    this.recorder = null;
    for (const stop of this.unsubscribe) stop();
    const read = useReadAloud.getState().id;
    if (read !== null && (read === this.reply?.id || read === this.requestId)) stopReading();
    if (this.noteTimer) clearTimeout(this.noteTimer);
    void this.wake?.release().catch(() => {});
    this.wake = null;
    // Words meant as an answer are no message.
    const phrases = this.request ? this.before : this.phrases;
    // By then the composer takes no part any more.
    const to = host;
    this.leave = () => {
      this.leave = null;
      const said = joined(phrases);
      if (said) to?.toDraft(said);
      if (phrases.lost) sayLost(phrases.lost, Boolean(said));
    };
    if (!this.pending) this.leave();
  }

  /** A phone that locks its screen ends the microphone. */
  private async stayAwake(): Promise<void> {
    const lock = await navigator.wakeLock?.request("screen").catch(() => null);
    if (!lock) return;
    if (current === this) this.wake = lock;
    else void lock.release().catch(() => {});
  }

  /** A word on the card about what just happened. */
  private note(note: string): void {
    if (this.noteTimer) clearTimeout(this.noteTimer);
    useVoiceConversation.setState({ note });
    this.noteTimer = setTimeout(() => { if (current === this) useVoiceConversation.setState({ note: "" }); }, NOTE_MS);
  }

  // ------------------------------------------------------------- requests

  setRequest(waiting: RequestInfo | null): void {
    this.waiting = waiting;
    if (this.request && !this.sameRequest()) this.endRequest();
  }

  private sameRequest(): boolean {
    return this.waiting?.decision.id === this.request?.decision.id
      && Boolean(this.waiting?.unconfirmed) === this.request?.unconfirmed;
  }

  /** The id its reading has in the player. */
  private get requestId(): string | null {
    return this.request ? `request:${this.request.decision.id}` : null;
  }

  /** Ask the request that waits. What was said so far stays a message. */
  private beginRequest(): void {
    this.request = new SpokenRequest(this.waiting!);
    if (this.interrupted) stopReading();
    this.interrupted = false;
    // The reply is read to the end of what is written; what follows the request is a reading of its own.
    this.reply?.spoken?.end();
    if (this.reply) this.reply.spoken = null;
    this.before = this.phrases;
    this.phrases = [];
    this.recorder?.restart();
    this.toSay = this.request.words(translateText);
    useVoiceConversation.setState({ request: this.request.onScreen ? "screen" : "voice" });
  }

  private endRequest(): void {
    if (this.asking) stopReading();
    this.asking = false;
    this.toSay = "";
    this.request = null;
    this.answering = false;
    this.interrupted = false;
    this.phrases = this.before;
    this.before = [];
    this.recorder?.restart();
    useVoiceConversation.setState({ request: null });
  }

  /** Read the request's words once the reply before it has been read. */
  private sayRequest(): void {
    if (!this.toSay || this.interrupted || useReadAloud.getState().id !== null) return;
    const reading = openReading(this.requestId!);
    reading.say(this.toSay);
    reading.end();
    this.asking = true;
    this.toSay = "";
  }

  private async answer(said: string): Promise<void> {
    const request = this.request!;
    const info = this.waiting!;
    const heard = request.hear(said, translateText);
    // The rest of the request's words is not read any more once it was answered or misunderstood.
    if (this.asking) stopReading();
    this.asking = false;
    host?.showPicks(info, request.picks);
    if (heard.kind === "say") this.toSay = heard.words;
    if (heard.kind === "say" || heard.kind === "nothing") {
      this.note(translateText(`Heard: ${said}`, `听到：${said}`));
      return;
    }
    this.answering = true;
    const sent = await (heard.kind === "answer"
      ? host?.answer(info, "execution.wait.answer", heard.value)
      : host?.answer(info, "execution.wait.decline", heard.reason));
    if (current !== this) return;
    this.answering = false;
    if (sent) return;
    this.note(translateText("Your answer is not confirmed. Check the request above.", "回答尚未确认送达，请查看上方的请求。"));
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
    if (dictating() || this.held) {
      this.hold(dictating());
      return this.show(level);
    }
    this.listenForSilence(speaking);
    const wasInAir = this.barge.voiceInAir;
    const over = this.barge.push(level, speaking, useReadAloud.getState().sounding);
    if (over && !this.interrupted) {
      pauseReading();
      this.interrupted = true;
      // A request is read out together with the words that answer it, so nothing of that may be kept.
      this.recorder.restart(this.request ? 0 : ONSET_MS);
    }
    if (this.deaf) {
      this.talking = 0;
    } else {
      // What was heard of the assistant's own voice is not the user's.
      if (wasInAir && !this.interrupted) this.recorder.restart();
      this.talking = speaking ? this.talking + 1 : 0;
      this.quiet = this.talking >= TALK_FRAMES || over ? 0 : this.quiet + 1;
    }
    if (this.waiting && !this.request && (this.deaf || this.quiet >= REQUEST_FRAMES)) this.beginRequest();
    if (!this.deaf) this.sendWhenQuiet();
    // "End conversation" may just have been said.
    if (current !== this) return;
    if (this.request) this.sayRequest();
    this.show(level);
  }

  /** Someone dictates: nothing of that is kept, and the reading waits (read-aloud.ts). */
  private hold(held: boolean): void {
    if (held === this.held) return;
    this.held = held;
    this.talking = 0;
    this.quiet = 0;
    // Words said over the voice just before are still sent; without any the reading goes on.
    if (this.interrupted && !this.phrases.length && !this.pending) {
      this.interrupted = false;
      resumeReading();
    }
    this.recorder?.restart();
  }

  /** Says once that nothing was heard since the start. */
  private listenForSilence(speaking: boolean): void {
    if (this.unheard < 0) return;
    if (speaking) this.unheard = -1;
    else if ((this.unheard += 1) === UNHEARD_FRAMES) {
      this.note(translateText("Nothing heard yet. If you are speaking, check the microphone in Settings → Voice.",
        "还没有听到声音。如果你正在说话，请在 设置 → 语音 里检查麦克风。"));
    }
  }

  /** The microphone hears the assistant, not the user. */
  private get deaf(): boolean {
    return this.barge.voiceInAir && !this.interrupted;
  }

  private async transcribe(wav: Blob): Promise<void> {
    if (current !== this || this.held || this.deaf || this.answering) return;
    const phrases = this.phrases;
    const at = phrases.push("") - 1;
    this.pending += 1;
    try {
      phrases[at] = await transcribePhrase(wav, translateText);
      this.failures = 0;
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      this.failures += 1;
      phrases.lost = reason;
      if (current === this && this.failures >= MAX_FAILURES) {
        // Said here, not again with what is left.
        delete phrases.lost;
        this.fail(reason, VOICE_SETTINGS);
      }
    } finally {
      this.pending -= 1;
      if (!this.pending) this.leave?.();
    }
  }

  private takePhrases(): string {
    const said = joined(this.phrases);
    this.phrases = [];
    return said;
  }

  private sendWhenQuiet(): void {
    if (this.pending || this.answering || this.quiet < SEND_FRAMES) return;
    // An interruption without a phrase yet: one may still be in the recorder.
    if (!this.phrases.length && !(this.interrupted && this.quiet >= 2 * SEND_FRAMES)) return;
    const { lost } = this.phrases;
    const said = this.takePhrases();
    const interrupted = this.interrupted;
    this.interrupted = false;
    if (lost) this.holdBack(said, lost, interrupted);
    else if (said) this.take(said);
    // A cough or a noise: the voice goes on where it stopped.
    else if (interrupted) resumeReading();
  }

  /** What the user said after a pause: a command, the answer to a request, or a message. */
  private take(said: string): void {
    const command = spokenCommand(said);
    if (command === "end") return endVoiceConversation();
    if (command) {
      stopReading();
      this.skipWritten();
      this.asking = false;
      this.toSay = "";
      if (command === "silence") return;
      // A message said before the request does not start the turn anew.
      const kept = joined(this.before);
      this.before = [];
      if (kept) host?.toDraft(kept);
      this.note(host?.stop() ? translateText("Stopped.", "已停止。") : translateText("Nothing is running.", "当前没有正在运行的任务。"));
    } else if (this.request) {
      void this.answer(said);
    } else {
      void this.send(said);
    }
  }

  /** A phrase is missing: the rest is not sent, and an answer is asked for again. */
  private holdBack(said: string, reason: string, interrupted: boolean): void {
    if (this.request || interrupted) stopReading();
    if (this.request) {
      this.asking = false;
      this.toSay = translateText("I could not understand that. Please say it again.", "没有听清，请再说一遍。");
    } else {
      if (interrupted) this.skipWritten();
      if (said) host?.toDraft(said);
    }
    sayLost(reason, !this.request && Boolean(said));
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
    this.reply = row ? { id: row.id, from: replyTexts(row).length, feeds: [], spoken: null, over: isSettled(row.status) } : null;
  }

  private follow(): void {
    const row = newestReply(this.chat);
    if (!row) return;
    if (this.reply?.id !== row.id) {
      this.reply?.spoken?.end();
      // An old reply comes to the end when another version is shown.
      const fresh = this.expecting || isLive(row.status);
      this.expecting = false;
      this.reply = { id: row.id, from: fresh ? 0 : Infinity, feeds: [], spoken: null, over: !fresh };
    }
    const reply = this.reply;
    replyTexts(row).forEach(({ text, closed }, at) => {
      if (at < reply.from) return;
      const words = (reply.feeds[at] ??= new SpeechFeed()).take(text, closed);
      if (words) (reply.spoken ??= openReading(row.id)).say(words);
    });
    if (!isSettled(row.status)) return;
    // Someone who does not look at the screen would wait for the rest.
    if (row.status === "error" && !reply.over) {
      (reply.spoken ??= openReading(row.id)).say(translateText("The reply stopped with an error. The reason is on the screen.", "回复因出错而中断，原因请看屏幕。"));
    }
    reply.over = true;
    reply.spoken?.end();
  }

  private show(level: number): void {
    const phase: ConversationPhase = this.held ? "held"
      : this.interrupted || this.talking >= TALK_FRAMES ? "hearing"
      : this.request ? (this.pending || this.phrases.length ? "transcribing" : "deciding")
      : this.pending || this.phrases.length ? "transcribing"
      : this.barge.voiceInAir ? "speaking"
      : useSessionStore.getState().runningTasks[this.chat] ? "working"
      : "listening";
    const shown = useVoiceConversation.getState();
    const rounded = phase === "hearing" || phase === "listening" ? Math.round(level * 10) / 10 : 0;
    if (shown.phase !== phase || shown.level !== rounded) useVoiceConversation.setState({ phase, level: rounded });
  }
}
