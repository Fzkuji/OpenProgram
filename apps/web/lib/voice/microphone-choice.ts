/**
 * Which microphone voice input, dictation, voice conversations, Live Control
 * and meetings use. The choice belongs to this browser or App, since each
 * device has microphones of its own. One that is not connected leaves the
 * system's default in use.
 */
import { create } from "zustand";
import { readLocal, removeLocal, writeLocal } from "../storage/local-storage.ts";

const STORAGE_KEY = "openprogram.microphone";

/** The chosen microphone's `deviceId`; "" follows the system's default. */
export const useMicrophoneChoice = create<{ id: string }>(() => ({ id: readLocal(STORAGE_KEY) ?? "" }));

export function chooseMicrophone(id: string): void {
  if (id) writeLocal(STORAGE_KEY, id);
  else removeLocal(STORAGE_KEY);
  useMicrophoneChoice.setState({ id });
}

/** The choice for `getUserMedia`, as it is now: another window, such as the dictation box, was open when it changed. */
export function chosenMicrophone(): { deviceId?: { ideal: string } } {
  const id = readLocal(STORAGE_KEY);
  return id ? { deviceId: { ideal: id } } : {};
}
