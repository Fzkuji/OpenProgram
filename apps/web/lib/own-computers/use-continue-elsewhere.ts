"use client";

/** The menu row that moves a conversation to another computer of the person, or fetches it
 *  from the one it is on. There is none while no such computer is paired; one of which nobody
 *  has said yet whose it is keeps the row, and the dialog says where that is asked. */
import { useTranslation } from "@/lib/i18n";
import { isRemoteOpenProgram, useMachines } from "@/lib/machines/store";
import { askToContinue } from "./own-computers-state";

export function useContinueElsewhere(
  sessionId: string | null | undefined,
  conversation: { private?: boolean; machine_id?: string | null } | undefined,
): { label: string; run: () => void } | null {
  const { text } = useTranslation();
  const paired = useMachines((s) => s.items.some((machine) => isRemoteOpenProgram(machine) && machine.mine !== false
    && (!conversation?.machine_id || machine.id === conversation.machine_id || machine.also?.includes(conversation.machine_id))));
  if (!sessionId || !paired || conversation?.private) return null;
  return {
    label: conversation?.machine_id ? text("Continue on this computer…", "在这台电脑上继续…") : text("Continue on another computer…", "在另一台电脑上继续…"),
    run: () => askToContinue(sessionId),
  };
}
