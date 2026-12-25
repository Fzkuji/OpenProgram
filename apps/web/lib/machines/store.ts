"use client";

/**
 * Machines — the computers OpenProgram reaches: this computer, SSH hosts,
 * WSL distributions, Docker machines, virtual machines, another computer's OpenProgram. Each
 * has one connection: how it is reached.
 *
 * The list comes from the worker (`list_machines`) and refreshes on every
 * `machines` broadcast, a machine's connection state changing included.
 * The environment is a role on this list: the machine a conversation's
 * commands and files run on, which the worker marks with `shell`. The conversation's
 * project decides it (`machine_id` on the project); the home project is
 * always this computer.
 */
import { create } from "zustand";

import { rememberMachineNames } from "@/lib/computer-use/computer-use-call";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { renameMachines } from "@/lib/prefs/recents-view";
import {
  LOCAL_ID,
  isRemoteOpenProgram,
  projectMachineId,
  type KindInfo,
  type MachineInfo,
  type MachinesSnapshot,
} from "./machine-form";

export * from "./machine-form";

interface MachinesState {
  items: MachineInfo[];
  kinds: KindInfo[];
  /** Installed WSL distributions no machine reaches yet. */
  wsl: string[];
  loaded: boolean;
  setSnapshot(snapshot: MachinesSnapshot): void;
}

// Until the worker answers: this computer, which always runs commands.
const LOCAL: MachineInfo = {
  id: LOCAL_ID,
  name: "This computer", // one language: the page names this computer by its id (machine-icon.tsx)
  enabled: true,
  status: { state: "connected" },
  // one language: as above
  connection: { kind: "local", label: "This computer", where: "", known: true },
  shell: { remote_files: false, instance_scope: "machine" },
};

export const useMachines = create<MachinesState>((set) => ({
  items: [LOCAL],
  kinds: [],
  wsl: [],
  loaded: false,
  setSnapshot: (snapshot) => {
    const items = snapshot.items?.length ? snapshot.items : [LOCAL];
    // Calls and rules name a machine by its id; this lets them show its name.
    rememberMachineNames(items);
    renameMachines(new Map(items.flatMap((machine) => (machine.also ?? []).map((earlier) => [earlier, machine.id]))));
    set({
      items,
      kinds: snapshot.kinds ?? [],
      wsl: snapshot.wsl ?? [],
      loaded: true,
    });
  },
}));

/** Apply a list / broadcast frame from the worker. */
export function onMachinesMessage(data: unknown): void {
  if (!data || typeof data !== "object") return;
  const d = data as Partial<MachinesSnapshot>;
  if (!Array.isArray(d.items)) return;
  // A list arrived (an answer or a broadcast): a quiet retry is no longer needed.
  stopRetrying();
  useMachines.getState().setSnapshot({
    items: d.items as MachineInfo[],
    kinds: Array.isArray(d.kinds) ? (d.kinds as KindInfo[]) : [],
    wsl: Array.isArray(d.wsl) ? d.wsl.filter((name) => typeof name === "string") : [],
  });
}

const RETRY_FIRST_MS = 1_000;
const RETRY_MAX_MS = 30_000;

let inflight: Promise<void> | null = null;
let failures = 0;
let retry: ReturnType<typeof setTimeout> | undefined;

function stopRetrying(): void {
  clearTimeout(retry);
  retry = undefined;
  failures = 0;
}

/** Load the list once per page (later changes arrive as broadcasts); `force`
 *  reads it again. The list shown stays as it is until an answer arrives. No
 *  answer (socket down, timed out) is tried again quietly, 1 s, 2 s, 4 s … up
 *  to 30 s, until one arrives. An answer the worker refuses or that holds no
 *  list is a fact, not a load problem: it is not asked again. */
export function ensureMachines(force = false): Promise<void> {
  if (!force && useMachines.getState().loaded) return Promise.resolve();
  if (inflight) return inflight;
  clearTimeout(retry);
  retry = undefined;
  inflight = wsRequest<MachinesSnapshot & { status?: unknown }>("list_machines", {}, "machines")
    .then((data) => {
      if (data === null) {
        failures += 1;
        const wait = Math.min(RETRY_FIRST_MS * 2 ** (failures - 1), RETRY_MAX_MS);
        console.warn(`Machines could not be read; trying again quietly in ${wait} ms`);
        retry = setTimeout(() => {
          retry = undefined;
          void ensureMachines(true);
        }, wait);
        return;
      }
      stopRetrying();
      if (data.status === "error" || !Array.isArray(data.items)) {
        console.warn("The worker refused the machine list; keeping the one shown", data);
        return;
      }
      onMachinesMessage(data);
    })
    .finally(() => {
      inflight = null;
    });
  return inflight;
}

/** Tests start from nothing. */
export function resetMachinesForTests(): void {
  stopRetrying();
  inflight = null;
}

export function findMachine(items: MachineInfo[], id: string | null | undefined): MachineInfo | null {
  if (!id) return null;
  return items.find((machine) => machine.id === id) ?? null;
}

/** The machine answered its last check (this computer always does). */
export function machineOnline(machine: MachineInfo | null | undefined): boolean {
  if (!machine) return false;
  if (machine.id === LOCAL_ID) return true;
  return machine.status?.state === "connected";
}

/** A project folder on this machine is on the machine's own disk, chosen there (an SSH host), not on this computer's. */
export function machineKeepsFiles(machine: MachineInfo | null | undefined): boolean {
  if (!machine || machine.id === LOCAL_ID) return false;
  return machine.shell?.remote_files === true;
}

/** The project's folder is on this computer's disk: the home project, a
 *  project on this computer, or one on a machine that mounts this
 *  computer's folders (Docker). False for a machine that keeps its own
 *  files (an SSH host, a WSL distribution), for another computer's
 *  OpenProgram and for a machine no longer configured. The file manager,
 *  code editors and worktrees work only on such a folder. */
export function projectFolderHere(
  project: { is_default?: boolean; machine_id?: string | null } | null | undefined,
  items: MachineInfo[],
): boolean {
  const id = projectMachineId(project);
  if (id === LOCAL_ID) return true;
  const machine = findMachine(items, id);
  return !!machine?.shell && !machineKeepsFiles(machine);
}

/** The worker reads the project's files: on this computer's disk, through
 *  the shell of the machine that keeps them, or by asking the OpenProgram
 *  of the computer the project is on. */
export function projectFilesReadable(
  project: { is_default?: boolean; machine_id?: string | null } | null | undefined,
  items: MachineInfo[],
): boolean {
  const machine = findMachine(items, projectMachineId(project));
  return projectFolderHere(project, items) || machineKeepsFiles(machine) || isRemoteOpenProgram(machine);
}

/** This computer, a machine each conversation gets its own instance of, or any other machine. */
export function machineIconName(machine: MachineInfo | null | undefined): "monitor" | "server-2" | "box" {
  // This computer, or another computer's own OpenProgram.
  if (!machine || machine.id === LOCAL_ID || machine.connection?.kind === "openprogram") return "monitor";
  return machine.shell?.instance_scope === "conversation" ? "box" : "server-2";
}

/** Draws again once the list of machines arrives or one is renamed: what
 *  names a machine in a step (`machineLabel`) reads the name outside React,
 *  and the step and the row around it are memoized. */
export function useMachineNames(): void {
  useMachines((s) => s.items.map((m) => `${m.id}\u0000${m.name ?? ""}`).join("\n"));
}
