/**
 * Which voice of the operating system reads aloud. The choice belongs to this
 * browser or App: each computer and phone has voices of its own. A voice
 * speaks one language, so it reads text in that language and the system's
 * default reads the rest.
 */
import { create } from "zustand";
import { readLocal, removeLocal, writeLocal } from "@/lib/storage/local-storage";

const STORAGE_KEY = "openprogram.systemVoice";

/** The chosen voice's `voiceURI`; "" leaves the choice to the system. */
export const useSystemVoice = create<{ uri: string }>(() => ({ uri: readLocal(STORAGE_KEY) ?? "" }));

export function chooseSystemVoice(uri: string): void {
  if (uri) writeLocal(STORAGE_KEY, uri);
  else removeLocal(STORAGE_KEY);
  useSystemVoice.setState({ uri });
}

const language = (tag: string) => tag.toLowerCase().split(/[-_]/)[0];

/** The chosen voice when it is here and speaks the language `tag`. */
export function systemVoiceFor(tag: string, voices: readonly SpeechSynthesisVoice[]): SpeechSynthesisVoice | null {
  const { uri } = useSystemVoice.getState();
  const chosen = uri ? voices.find((voice) => voice.voiceURI === uri) : undefined;
  return chosen && language(chosen.lang) === language(tag) ? chosen : null;
}
