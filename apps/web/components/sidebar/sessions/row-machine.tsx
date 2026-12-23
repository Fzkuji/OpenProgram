"use client";

import { useEffect } from "react";

import { MachineIcon } from "@/components/machines/machine-icon";
import { ensureMachines, findMachine, useMachines } from "@/lib/machines/store";

/**
 * The computer a chat is on, where the list around the row does not say it:
 * a list by date or by state, a plain list, Activity. Only a chat on another
 * computer carries one. The icon has the connection dot; the name is small
 * and muted, and gives way before the chat's title does not.
 *
 * `inline` is the form inside an Activity row's second line.
 */
export function RowMachine({ id, name: called, inline, className, style }: {
  id: string;
  /** What to call it where Settings does not list it. */
  name?: string;
  inline?: boolean;
  className?: string;
  style?: React.CSSProperties;
}) {
  const machines = useMachines((s) => s.items);
  const machine = findMachine(machines, id);
  useEffect(() => { void ensureMachines(); }, []);
  const name = machine?.name ?? called ?? id;
  if (inline) {
    return (
      <span className="inline-flex max-w-full items-center gap-[3px] align-bottom" data-row-machine={id} data-tip={name}>
        <MachineIcon machine={machine} size={12} />
        <span className="truncate">{name}</span>
      </span>
    );
  }
  return (
    <span
      className={"flex min-w-0 max-w-[34%] shrink-0 items-center gap-[4px] text-fs-xs leading-[16px] text-text-muted"
        + (className ? " " + className : "")}
      style={style}
      data-row-machine={id}
      data-tip={name}
    >
      <MachineIcon machine={machine} size={12} />
      <span className="truncate">{name}</span>
    </span>
  );
}
