/**
 * Parent-folder prefixes that tell same-named projects apart.
 *
 * Two folders called "NeurIPS 2026" are two projects, but a list that
 * shows only names draws them identically. For each name shared by more
 * than one project this returns the shortest run of parent folders that
 * differs between them ("Conferences", "Dropbox"); a name used once gets
 * no prefix. Names compare case-insensitively.
 */
import { LOCAL_ID, projectMachineId } from "../machines/machine-form.ts";

export type NamedProject = { id: string; name: string; path?: string | null };

type PlacedProject = NamedProject & { is_default?: boolean; machine_id?: string | null; machine_name?: string | null };

const MAX_DEPTH = 3;

function parentSegments(path: string | null | undefined): string[] {
  const parts = (path ?? "").split(/[\\/]+/).filter(Boolean);
  return parts.slice(0, -1);
}

export function duplicateNamePrefixes(projects: NamedProject[]): Map<string, string> {
  const groups = new Map<string, NamedProject[]>();
  for (const project of projects) {
    const key = project.name.trim().toLocaleLowerCase();
    groups.set(key, [...(groups.get(key) ?? []), project]);
  }
  const prefixes = new Map<string, string>();
  for (const group of groups.values()) {
    if (group.length < 2) continue;
    const parents = group.map((project) => parentSegments(project.path));
    let depth = 1;
    for (; depth < MAX_DEPTH; depth++) {
      const labels = parents.map((segments) => segments.slice(-depth).join("/"));
      if (new Set(labels).size === labels.length) break;
    }
    group.forEach((project, index) => {
      const label = parents[index].slice(-depth).join("/");
      if (label) prefixes.set(project.id, label);
    });
  }
  return prefixes;
}

/** The other computer a project is on, as Settings names it, else as the
 *  project does (a peer of the mesh); null on this computer. */
export function projectMachineName(project: PlacedProject, machines: readonly { id: string; name: string }[]): string | null {
  const id = projectMachineId(project);
  if (id === LOCAL_ID) return null;
  return machines.find((machine) => machine.id === id)?.name ?? project.machine_name ?? id;
}

/** The prefixes among the projects of each computer: a list that also names
 *  the computer needs none between two of them. */
export function machineNamePrefixes(projects: readonly PlacedProject[]): Map<string, string> {
  const byMachine = new Map<string, PlacedProject[]>();
  for (const project of projects) {
    const id = projectMachineId(project);
    const there = byMachine.get(id);
    if (there) there.push(project);
    else byMachine.set(id, [project]);
  }
  return new Map([...byMachine.values()].flatMap((there) => [...duplicateNamePrefixes(there)]));
}

/** Each project in one line where a list has no other mark for its computer:
 *  "Work / OpenProgram", "OpenProgram · Mac Studio". */
export function projectTitles(projects: readonly PlacedProject[], machines: readonly { id: string; name: string }[]): Map<string, string> {
  const prefixes = machineNamePrefixes(projects);
  return new Map(projects.map((project) => {
    const prefix = prefixes.get(project.id);
    const machine = projectMachineName(project, machines);
    return [project.id, `${prefix ? `${prefix} / ` : ""}${project.name}${machine ? ` · ${machine}` : ""}`];
  }));
}
