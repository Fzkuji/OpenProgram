"use client";

/** The menu row that moves a conversation to a paired computer, or fetches it
 *  from the one it is on. There is none while no other computer is paired. */
import { useTranslation } from "@/lib/i18n";
import { isRemoteOpenProgram, useMachines } from "@/lib/machines/store";
import { askToContinue } from "./own-computers";

export function useContinueElsewhere(
  sessionId: string | null | undefined,
  conversation: { private?: boolean; machine_id?: string | null } | undefined,
): { label: string; run: () => void } | null {
  const { text } = useTranslation();
  const paired = useMachines((s) => s.items.some((machine) => isRemoteOpenProgram(machine)));
  if (!sessionId || !paired || conversation?.private) return null;
  return {
    label: conversation?.machine_id ? text("Continue on this computer…", "在这台电脑上继续…") : text("Continue on another computer…", "在另一台电脑上继续…"),
    run: () => askToContinue(sessionId),
  };
}
