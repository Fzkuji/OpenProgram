import { create } from "zustand";

/** The agent whose commands for the chat's machine are shown, and the chat (its draft key) that shows them. */
export const useHarnessSetup = create<{ open: { chatKey: string | null; harness: string } | null }>(() => ({ open: null }));

export function openHarnessSetup(chatKey: string | null, harness: string): void {
  useHarnessSetup.setState({ open: { chatKey, harness } });
}

export function closeHarnessSetup(): void {
  useHarnessSetup.setState({ open: null });
}
