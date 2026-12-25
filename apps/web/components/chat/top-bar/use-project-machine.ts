"use client";

import { useCallback, useSyncExternalStore } from "react";

import { findMachine, machineKeepsFiles, projectMachineId, useMachines } from "@/lib/machines/store";
import { peekSessionProjects, subscribeSessionProjects } from "@/lib/projects/list-projects";
import { useSessionStore } from "@/lib/session-store";
import type { ChatProject } from "./use-chat-project";
import { useBoundChat } from "./bound-chat";

interface Listing {
  projects: ChatProject[] | null;
  current_project_id: string | null;
  session_id?: string | null;
}

export interface ProjectMachine {
  /** The machine's id and name. */
  id: string;
  name: string;
  projectId: string;
}

/** The WSL distribution or SSH host that keeps the folder of the shown chat's
 *  project, where its commands and outside agents run; null when that is this
 *  computer. A machine that was removed is named by its id: nothing of the
 *  project runs here in its place. Reads the listing the project chip keeps,
 *  and asks for none. */
export function useProjectMachine(): ProjectMachine | null {
  const { sessionId, chatKey } = useBoundChat();
  const pending = useSessionStore((s) => (!sessionId && chatKey ? s.pendingProjectsByChat[chatKey] ?? null : null));
  const subscribe = useCallback((notify: () => void) => subscribeSessionProjects(sessionId, notify), [sessionId]);
  const listing = useSyncExternalStore(subscribe, () => peekSessionProjects<Listing>(sessionId), () => null);
  const wanted = pending ?? listing?.current_project_id;
  const project = wanted ? listing?.projects?.find((item) => item.id === wanted) : undefined;
  const machineId = project ? projectMachineId(project) : null;
  const machine = useMachines((s) => findMachine(s.items, machineId));
  const loaded = useMachines((s) => s.loaded);
  if (project && machineId && !machine && loaded) return { id: machineId, name: machineId, projectId: project.id };
  if (!project || !machine || !machineKeepsFiles(machine)) return null;
  return { id: machine.id, name: machine.name || machine.id, projectId: project.id };
}
