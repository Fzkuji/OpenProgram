/** Which files are on this computer. A code editor, the file manager, the
 *  default app and a page opened from disk take paths of this computer
 *  only; a project or a chat can be on another one, where the same path
 *  names another file or none. */
import { useCallback, useEffect, useSyncExternalStore } from "react";

import {
  LOCAL_ID,
  ensureMachines,
  findMachine,
  isRemoteOpenProgram,
  projectFolderHere,
  projectMachineId,
  useMachines,
  type MachineInfo,
} from "@/lib/machines/store";
import { peekSessionProjects, subscribeSessionProjects } from "@/lib/projects/list-projects";
import { useSessionStore } from "@/lib/session-store";

interface FolderOwner { is_default?: boolean; machine_id?: string | null }

interface Listing {
  session_id?: string | null;
  projects?: ({ id: string } & FolderOwner)[] | null;
}

/** Whether the folder of this project is on this computer's disk. */
export function useFolderHere(project: FolderOwner | null | undefined): boolean {
  const elsewhere = projectMachineId(project) !== LOCAL_ID;
  useEffect(() => { if (elsewhere) void ensureMachines(); }, [elsewhere]);
  return useMachines((s) => !project || projectFolderHere(project, s.items));
}

/** Whether the project's folder is on this computer's disk. True for a
 *  project no list has named yet. */
export function useProjectFolderHere(projectId: string): boolean {
  const sessionId = useSessionStore((s) => s.currentSessionId);
  const subscribe = useCallback((notify: () => void) => subscribeSessionProjects(sessionId, notify), [sessionId]);
  const listing = useSyncExternalStore(subscribe, () => peekSessionProjects<Listing>(sessionId), () => null);
  return useFolderHere(listing?.projects?.find((each) => each.id === projectId));
}

/** The files a chat names are here unless another computer's OpenProgram
 *  keeps the chat. One on an SSH host or in WSL is kept here, and only
 *  files of this computer become links and cards in it. */
function keptHere(machineId: string | null | undefined, items: MachineInfo[]): boolean {
  if (!machineId || machineId === LOCAL_ID) return true;
  const machine = findMachine(items, machineId);
  return !!machine && !isRemoteOpenProgram(machine);
}

export function chatFilesHere(sessionId: string | null | undefined): boolean {
  const machineId = sessionId ? useSessionStore.getState().conversations?.[sessionId]?.machine_id : null;
  return keptHere(machineId, useMachines.getState().items);
}

export function useChatFilesHere(sessionId: string | null | undefined): boolean {
  const machineId = useSessionStore((s) => (sessionId ? s.conversations?.[sessionId]?.machine_id : null));
  return useMachines((s) => keptHere(machineId, s.items));
}
