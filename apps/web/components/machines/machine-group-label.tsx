"use client";

import { useEffect } from "react";

import { GROUP_LABEL } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import { LOCAL_ID, ensureMachines, findMachine, machineOnline, useMachines } from "@/lib/machines/store";
import { MachineIcon, useMachineName } from "./machine-icon";

/** Whether the computer of a group of projects is out of reach. `name` is what
 *  its projects call it (lib/projects/machine-sections.ts): the server lists
 *  such a peer only while it is connected. Before the list of machines arrives
 *  nothing is known, so nothing is called offline. */
export function useMachineOffline(): (id: string, name?: string) => boolean {
  const machines = useMachines((s) => s.items);
  const loaded = useMachines((s) => s.loaded);
  useEffect(() => { void ensureMachines(); }, []);
  return (id, name) => {
    const machine = findMachine(machines, id);
    return loaded && !(machine ? machineOnline(machine) : !!name);
  };
}

/** A menu's label over the projects of one computer: its system's mark, its
 *  name, and that it is offline. This computer has its name alone. */
export function MachineGroupLabel({ id, name }: { id: string; name?: string }) {
  const { text } = useTranslation();
  const machine = useMachines((s) => findMachine(s.items, id));
  const machineName = useMachineName();
  const offline = useMachineOffline()(id, name);
  return (
    <div className={GROUP_LABEL}>
      {id === LOCAL_ID ? null : <MachineIcon machine={machine} fill />}
      <span className="truncate">{machineName(machine, name ?? id)}</span>
      {offline ? <span className="font-normal">{text("offline", "离线")}</span> : null}
    </div>
  );
}
