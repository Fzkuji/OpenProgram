import { LOCAL_ID, projectMachineId } from "../machines/machine-form.ts";

type OnMachine = { is_default?: boolean; machine_id?: string | null; machine_name?: string | null };

/** One computer's projects. `name` is what the projects call it, for a computer
 *  Settings does not list (a peer of the mesh). */
export type MachineSection<T> = { machine: string; name?: string; members: T[] };

/** The computer whose OpenProgram keeps a project and its chats, "" for this
 *  one: the server names such a project `@machine/id` (remote_machines/links.py).
 *  A project on an SSH host is kept here. A chat moves only between projects
 *  kept by the same one. */
export const projectKeeper = (projectId: string): string => /^@([^/]+)\//.exec(projectId)?.[1] ?? "";

/** The same for a chat. `home` is the project that lists it; a chat no project
 *  lists has only the computer on its row, which also names an SSH host. */
export function chatKeeper(home: string | undefined, machineId: string | undefined, projects: readonly { id: string }[]): string {
  if (home) return projectKeeper(home);
  return machineId && projects.some(({ id }) => projectKeeper(id) === machineId) ? machineId : "";
}

/**
 * Projects by the computer each is on, in the sidebar and in every list that
 * chooses a project: this computer first, then the others in the order Settings
 * lists them (one that is no longer configured comes last, where it first
 * appears). Each run keeps the order the projects came in.
 *
 * `null` while every project is on this computer: the list then has no
 * computer level at all, and reads as it always has. `all` are the projects
 * that decide it: a filter that leaves only this computer's takes no level away.
 */
export function machineSections<T extends OnMachine>(
  members: readonly T[],
  machineOrder: readonly string[],
  all: readonly OnMachine[] = members,
): MachineSection<T>[] | null {
  if (!all.some((project) => projectMachineId(project) !== LOCAL_ID)) return null;
  const runs = new Map<string, T[]>();
  for (const project of members) {
    const machine = projectMachineId(project);
    const run = runs.get(machine);
    if (run) run.push(project);
    else runs.set(machine, [project]);
  }
  const rank = (machine: string) => {
    if (machine === LOCAL_ID) return -1;
    const at = machineOrder.indexOf(machine);
    return at < 0 ? machineOrder.length : at;
  };
  return [...runs]
    .map(([machine, run], seen) => ({ machine, members: run, seen }))
    .sort((a, b) => rank(a.machine) - rank(b.machine) || a.seen - b.seen)
    .map(({ machine, members: run }) => ({
      machine, name: run.find((project) => project.machine_name)?.machine_name ?? undefined, members: run,
    }));
}
