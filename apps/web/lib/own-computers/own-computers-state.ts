/** What the page last read of the person's own paired computers, and the
 *  conversation somebody asked to continue on one. The requests and the words
 *  are in own-computers.ts. */
import { create } from "zustand";

import type { OwnComputersState } from "./own-computers.ts";

interface Store {
  state: OwnComputersState | null;
  /** Why the last read had no answer. */
  failure: string;
  /** The conversation somebody asked to continue on another computer. */
  asked: { sessionId: string; machineId?: string } | null;
  /** The moves on their way whose dialog was closed: how each ended is said in a notice. */
  followed: string[];
}

export const useOwnComputers = create<Store>(() => ({ state: null, failure: "", asked: null, followed: [] }));

export function askToContinue(sessionId: string, machineId?: string): void {
  useOwnComputers.setState({ asked: { sessionId, machineId } });
}
