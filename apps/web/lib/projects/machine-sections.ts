type OnMachine = { is_default?: boolean; machine_id?: string | null };

/** This computer's id among the machines (lib/machines/machine-form.ts). */
const LOCAL_ID = "local";

/** The home project and a project that names no machine are on this computer. */
const projectMachineId = (project: OnMachine): string => (project.is_default ? LOCAL_ID : project.machine_id || LOCAL_ID);

/**
 * The projects of the sidebar's own "Projects" section, by the computer
 * each is on: this computer first, then the others in the order Settings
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
): { machine: string; members: T[] }[] | null {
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
    .map(({ machine, members: run }) => ({ machine, members: run }));
}
