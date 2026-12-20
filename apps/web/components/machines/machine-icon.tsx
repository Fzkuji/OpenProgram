"use client";

import type { CSSProperties } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { useTranslation } from "@/lib/i18n";
import {
  LOCAL_ID,
  findMachine,
  machineIconName,
  useMachines,
  type MachineInfo,
  type MachineState,
} from "@/lib/machines/store";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import { SystemLogo } from "./system-logo";

/** The mark of the system the machine runs (Windows, macOS, Linux), or the
 *  icon of how it is reached while it has not said, with its connection state as a small dot at the bottom right: green connected,
 *  grey switched off, a turning ring while the first check runs, red when
 *  it could not be reached. This computer carries no dot: it is always here.
 *  `quiet` leaves the green one out too: in the sidebar green says that a chat
 *  runs, and a computer is marked only when something is wrong with it.
 *  Used by the sidebar's project headers, the project picker and the
 *  composer's machine chip; the composer's own chip and menu pass `fill`,
 *  the composer's icon rule. */
export function MachineIcon({
  machine,
  size = 16,
  fill = false,
  quiet = false,
  className,
  style,
}: {
  machine: MachineInfo | null | undefined;
  size?: number;
  /** Fill the icon box, as the composer's icons do. */
  fill?: boolean;
  /** No dot while it is connected. */
  quiet?: boolean;
  className?: string;
  style?: CSSProperties;
}) {
  const state: MachineState | null =
    machine && machine.id !== LOCAL_ID ? machine.status?.state ?? "connecting" : null;
  const own = useMachines((s) => machine ? undefined : findMachine(s.items, LOCAL_ID)?.system);
  const system = machine ? machine.system : own;
  return (
    <span className={cn("relative inline-flex shrink-0", className)} style={style} aria-hidden="true">
      {system ? <SystemLogo system={system} size={size} />
        : <SolarIcon name={machineIconName(machine)} size={size} fit={fill ? "fill" : undefined} />}
      {state && !(quiet && state === "connected") ? <StateDot state={state} /> : null}
    </span>
  );
}

const DOT_COLOR: Record<Exclude<MachineState, "connecting">, string> = {
  connected: "var(--status-working)",
  disconnected: "var(--text-muted)",
  error: "var(--status-failed)",
};

function StateDot({ state }: { state: MachineState }) {
  if (state === "connecting") {
    return (
      <Spinner
        variant="ring"
        className="absolute -bottom-[1px] -right-[1px] block size-[7px] text-text-muted"
        data-machine-state={state}
      />
    );
  }
  return (
    <span
      className="absolute -bottom-[1px] -right-[1px] block size-[6px] rounded-full"
      style={{ backgroundColor: DOT_COLOR[state] }}
      data-machine-state={state}
    />
  );
}

/** The machine's name as people read it: "This computer" for this one. */
export function useMachineName(): (machine: MachineInfo | null | undefined, fallback?: string) => string {
  const { text } = useTranslation();
  return (machine, fallback = "") =>
    !machine ? fallback : machine.id === LOCAL_ID ? text("This computer", "这台电脑") : machine.name;
}
