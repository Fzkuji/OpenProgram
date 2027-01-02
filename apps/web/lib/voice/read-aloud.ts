/**
 * Reads an answer aloud, one at a time across the window.
 *
 * With no text-to-speech engine chosen (Settings → Voice) the operating
 * system's voices speak through the Web Speech API, so nothing leaves the
 * computer. With an engine chosen the Worker makes the audio
 * (`POST /api/voice/speak`), piece by piece: the first piece plays while the
 * next one is made.
 *
 * A voice conversation (lib/voice/conversation.ts) reads through the same
 * player: `openReading` takes text that is still being written, and
 * `pauseReading` holds the voice while the user may be speaking. A dictation
 * in any window holds it as well: the microphone would hear it.
 *
 * The page loads this with the first use (on-demand.ts).
 */
import { cachedFetch } from "@/lib/prefs/settings-cache";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { VOICE_STATUS_URL } from "@/lib/settings/settings-urls";

import { dictating, onDictating } from "./microphone-use";
import { player as voicePlayer, useReadAloud } from "./on-demand";
import { speakableText, speechLanguage, splitForSpeech } from "./speakable-text";
import { readerFailureText, unapprovedServices, type VoiceStatus } from "./speech-service";
import { systemVoiceFor } from "./system-voice";

/** Longer texts of a system voice stop by themselves in Chromium. */
const SYSTEM_CHARS = 220;
/** Short enough for the first audio to come soon; the Worker takes 4000. */
const ENGINE_CHARS = 1200;

/** The reading under way; a later one or Stop makes it stale. */
let reading = 0;
let audio: HTMLAudioElement | null = null;
/** The address of the piece it plays now; "" while it plays none. */
let playing = "";
let request: AbortController | null = null;
/** The text still to be read. */
let source: TextSource | null = null;
/** Set while the reading is paused; it settles when the reading goes on. */
let pause: { over: Promise<void>; end: () => void } | null = null;
/** Why it is paused: the user speaks in the voice conversation, or someone dictates. */
type Holder = "speaker" | "dictation";
const holders = new Set<Holder>();
let watching = false;
/** Ends the system voice's current utterance where it is. */
let cutUtterance: (() => void) | null = null;

/** Text to read, which may still be growing. */
class TextSource {
  private text = "";
  private ended = false;
  private wake: (() => void) | null = null;

  add(text: string): void {
    if (this.ended) return;
    this.text += this.text ? `\n${text}` : text;
    this.wake?.();
  }

  end(): void {
    this.ended = true;
    this.wake?.();
  }

  /** The next piece of at most `limit` characters; null after the last one. */
  async next(limit: number): Promise<string | null> {
    for (;;) {
      this.text = this.text.trimStart();
      if (this.text) break;
      if (this.ended) return null;
      await new Promise<void>((resolve) => { this.wake = resolve; });
    }
    const piece = splitForSpeech(this.text.slice(0, limit + 1), limit)[0]!;
    this.text = this.text.slice(piece.length);
    return piece;
  }
}

/** Text that is read while it is written. */
export interface SpokenText {
  /** Read `text` after what was given before. */
  say(text: string): void;
  /** Nothing follows: the reading ends with the last word given. */
  end(): void;
}

/** Start reading text that is still being written; it takes the place of
 *  any other reading. After Stop, what is still given is not read. */
export function openReading(id: string): SpokenText {
  stopReading();
  const text = source = new TextSource();
  void read(id, text);
  return { say: (more) => text.add(more), end: () => text.end() };
}

/** Hold the voice at once; `resumeReading` goes on where it stopped. */
export function pauseReading(by: Holder = "speaker"): void {
  if (useReadAloud.getState().id === null) return;
  holders.add(by);
  if (pause) return;
  let end = () => {};
  const over = new Promise<void>((resolve) => { end = resolve; });
  pause = { over, end };
  audio?.pause();
  // Not speechSynthesis.pause(): Android ends the utterance and Linux voices
  // ignore it. The rest of the piece is spoken anew instead.
  cutUtterance?.();
  useReadAloud.setState({ sounding: false });
}

export function resumeReading(by: Holder = "speaker"): void {
  holders.delete(by);
  if (!pause || holders.size) return;
  pause.end();
  pause = null;
  if (!audio) return;
  const player = audio;
  useReadAloud.setState({ sounding: true });
  player.play().catch(() => player.dispatchEvent(new Event("error")));
}

export function stopReading(): void {
  reading += 1;
  source?.end();
  source = null;
  pause?.end();
  pause = null;
  holders.clear();
  cutUtterance = null;
  request?.abort();
  request = null;
  if (audio) {
    audio.pause();
    audio.dispatchEvent(new Event("stopped"));
    audio = null;
    playing = "";
  }
  if (typeof window !== "undefined") window.speechSynthesis?.cancel();
  useReadAloud.setState({ id: null, sounding: false });
}

/** Read `markdown` aloud, or stop when it is the one being read. A page calls it through on-demand.ts. */
export async function toggleReading(id: string, markdown: string): Promise<void> {
  const wasReading = useReadAloud.getState().id === id;
  stopReading();
  if (wasReading) return;
  const text = speakableText(markdown);
  if (!text) {
    showToast(translateText("There is no text to read aloud.", "没有可以朗读的文字。"), { tone: "info" });
    return;
  }
  const whole = source = new TextSource();
  whole.add(text);
  whole.end();
  await read(id, whole);
}

async function read(id: string, text: TextSource): Promise<void> {
  const mine = reading;
  useReadAloud.setState({ id });
  if (!watching) {
    watching = true;
    onDictating((on) => { if (on) pauseReading("dictation"); else resumeReading("dictation"); });
  }
  if (dictating()) pauseReading("dictation");
  try {
    const status = await cachedFetch<VoiceStatus>(VOICE_STATUS_URL).catch(() => null);
    const engine = status?.speech?.provider ?? "none";
    const unapproved = unapprovedServices(status, engine);
    if (unapproved.length) {
      const allowed = await (await import("./cloud-consent")).askForCloud(unapproved, translateText);
      if (mine !== reading) return;
      if (!allowed) return stopReading();
    }
    if (engine !== "none") await playEngine(text, mine);
    else await speakSystem(text, mine);
  } catch (error) {
    if (mine !== reading) return;
    const reason = error instanceof Error ? error.message : String(error);
    showToast(translateText(`Could not read aloud: ${reason}`, `未能朗读：${reason}`), {
      tone: "error",
      link: { label: translateText("Voice settings", "语音设置"), href: "/settings/voice" },
    });
  }
  if (mine === reading) stopReading();
}

/** Whether the browser has a system voice; its list can arrive late. */
export async function systemVoicesReady(waitMs = 1500): Promise<boolean> {
  const synthesis = typeof window === "undefined" ? undefined : window.speechSynthesis;
  if (!synthesis || typeof SpeechSynthesisUtterance === "undefined") return false;
  if (synthesis.getVoices().length) return true;
  await new Promise<void>((resolve) => {
    const timer = setTimeout(resolve, waitMs);
    synthesis.addEventListener?.("voiceschanged", () => { clearTimeout(timer); resolve(); }, { once: true });
  });
  return synthesis.getVoices().length > 0;
}

async function speakSystem(text: TextSource, mine: number): Promise<void> {
  if (!window.speechSynthesis || typeof SpeechSynthesisUtterance === "undefined") {
    throw new Error(translateText(
      "this browser has no voices; choose an engine in Settings → Voice",
      "这个浏览器没有可用的语音，请在 设置 → 语音 里选择服务",
    ));
  }
  for (;;) {
    let piece = await text.next(SYSTEM_CHARS);
    while (piece) {
      if (pause) await pause.over;
      if (mine !== reading) return;
      useReadAloud.setState({ sounding: true });
      piece = piece.slice(await utter(piece, mine)).trim();
    }
    if (mine !== reading) return;
    if (!pause) useReadAloud.setState({ sounding: false });
    if (piece === null) return;
  }
}

/** Speak `piece`; how many of its characters were said, fewer when paused. */
function utter(piece: string, mine: number): Promise<number> {
  const synthesis = window.speechSynthesis;
  return new Promise<number>((resolve, reject) => {
    const utterance = new SpeechSynthesisUtterance(piece);
    let said = 0;
    const cut = () => {
      resolve(said);
      synthesis.cancel();
    };
    cutUtterance = cut;
    utterance.lang = speechLanguage(piece, navigator.language);
    const voice = systemVoiceFor(utterance.lang, synthesis.getVoices?.() ?? []);
    if (voice) utterance.voice = voice;
    utterance.onboundary = (event) => { said = event.charIndex; };
    utterance.onend = () => resolve(piece.length);
    // A reading that was stopped ends with "canceled" or "interrupted".
    utterance.onerror = (event) => mine === reading ? reject(new Error(event.error)) : resolve(piece.length);
    synthesis.speak(utterance);
  }).finally(() => { if (mine === reading) cutUtterance = null; });
}

async function pieceAudio(text: string, signal: AbortSignal): Promise<Blob> {
  const response = await fetch("/api/voice/speak", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
    signal,
  });
  if (response.ok) return response.blob();
  const body = await response.json().catch(() => ({})) as {
    error?: unknown; detail?: unknown; code?: unknown; service?: unknown;
  };
  throw new Error(readerFailureText(body, `HTTP ${response.status}`, translateText));
}

async function playEngine(text: TextSource, mine: number): Promise<void> {
  const controller = new AbortController();
  request = controller;
  const load = () => text.next(ENGINE_CHARS).then((piece) => piece === null ? null : pieceAudio(piece, controller.signal));
  let next = load();
  for (;;) {
    const blob = await next;
    if (!blob || mine !== reading) return;
    next = load();
    // A failure of the next piece is reported when its turn comes.
    next.catch(() => {});
    if (pause) await pause.over;
    if (mine !== reading) return;
    useReadAloud.setState({ sounding: true });
    await play(blob);
    if (mine === reading) useReadAloud.setState({ sounding: false });
  }
}

function play(blob: Blob): Promise<void> {
  const url = URL.createObjectURL(blob);
  const player = voicePlayer();
  const over = new AbortController();
  const heard = { signal: over.signal };
  audio = player;
  playing = url;
  player.src = url;
  return new Promise<void>((resolve, reject) => {
    player.addEventListener("ended", () => resolve(), heard);
    player.addEventListener("stopped", () => resolve(), heard);
    player.addEventListener("error", () => reject(new Error(translateText("the audio could not be played", "音频无法播放"))), heard);
    player.play().catch((error: unknown) => {
      // Stopped, or already on the next piece.
      if (playing !== url) resolve();
      // A pause before the audio began: resumeReading plays it.
      else if (!pause) reject(error);
    });
  }).finally(() => {
    over.abort();
    URL.revokeObjectURL(url);
    if (playing !== url) return;
    playing = "";
    audio = null;
  });
}
