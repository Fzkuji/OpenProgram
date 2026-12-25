/**
 * Who uses the microphone, across the windows of the App or browser. While
 * someone dictates, in the input box or into another program, what they say is
 * not for a voice conversation or Live Control, and nothing is read aloud over
 * them. A second voice conversation ends the first one in another window.
 *
 * A dictation is reported once a second while it records, so a window that was
 * closed or reloaded meanwhile does not keep the others waiting.
 */

const CHANNEL = "openprogram.microphone";
const REPORT_MS = 1000;
const GONE_MS = 2500;

type Message = { kind: "dictating"; on: boolean } | { kind: "conversation" };

let channel: BroadcastChannel | null = null;
let reported = 0;
let busy = false;
let expiry: ReturnType<typeof setTimeout> | undefined;
const busyListeners = new Set<(busy: boolean) => void>();
const conversationListeners = new Set<() => void>();

function windows(): BroadcastChannel | null {
  if (channel || typeof window === "undefined" || typeof BroadcastChannel === "undefined") return channel;
  channel = new BroadcastChannel(CHANNEL);
  // Node, which runs the tests, would wait for it.
  (channel as { unref?(): void }).unref?.();
  channel.onmessage = ({ data }: MessageEvent<Message>) => {
    if (data?.kind === "dictating") setBusy(data.on);
    else if (data?.kind === "conversation") for (const tell of [...conversationListeners]) tell();
  };
  return channel;
}

function setBusy(on: boolean): void {
  clearTimeout(expiry);
  if (on) expiry = setTimeout(() => setBusy(false), GONE_MS);
  if (busy === on) return;
  busy = on;
  for (const tell of [...busyListeners]) tell(on);
}

/** Called for every frame a dictation records. */
export function reportDictating(): void {
  const now = Date.now();
  if (busy && now - reported < REPORT_MS) return;
  reported = now;
  windows()?.postMessage({ kind: "dictating", on: true } satisfies Message);
  setBusy(true);
}

export function reportDictationEnded(): void {
  reported = 0;
  windows()?.postMessage({ kind: "dictating", on: false } satisfies Message);
  setBusy(false);
}

/** Whether someone dictates now, in any window. */
export function dictating(): boolean {
  windows();
  return busy;
}

/** Tells when a dictation begins and ends, in any window. */
export function onDictating(listener: (busy: boolean) => void): () => void {
  windows();
  busyListeners.add(listener);
  return () => { busyListeners.delete(listener); };
}

/** A voice conversation begins here; those in other windows end. */
export function reportConversation(): void {
  windows()?.postMessage({ kind: "conversation" } satisfies Message);
}

/** Tells when a voice conversation begins in another window. */
export function onConversationElsewhere(listener: () => void): () => void {
  windows();
  conversationListeners.add(listener);
  return () => { conversationListeners.delete(listener); };
}
