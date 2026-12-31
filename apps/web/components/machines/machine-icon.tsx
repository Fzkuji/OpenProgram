"use client";

import { useId, useLayoutEffect, useRef, type CSSProperties, type ReactNode } from "react";

import { SOLAR_BODIES, SOLAR_VIEWBOXES, SolarIcon, solarFillViewBox, type SolarIconName } from "@/components/solar-icons";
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
import { FillIcon } from "@/components/ui/fill-icon";
import { fade, moveWhileSeen } from "@/lib/motion/while-seen";
import { cn } from "@/lib/utils";
import { SystemLogo } from "./system-logo";

/** The mark of the system the machine runs (Windows, macOS, Linux), or the
 *  icon of how it is reached while it has not said. Connection presence uses
 *  ink contrast and structure rather than colored status dots so green, amber,
 *  blue and red remain exclusive to session activity:
 *    - connected: full-contrast glyph, no dot (quiet online, like macOS menu bar)
 *    - connecting: dimmed glyph with a neutral spinning ring at the bottom right
 *    - disconnected / error (not connected): dimmed glyph with a centered diagonal slash
 *  This computer carries no connection state: it is always here. */
export function MachineIcon({
  machine,
  size = 16,
  fill = false,
  running = false,
  className,
  style,
}: {
  machine: MachineInfo | null | undefined;
  size?: number;
  /** Fill the icon box, as the composer's icons do. */
  fill?: boolean;
  /** Play the platform logo's monochrome running micro-animation (ignored while offline or connecting). */
  running?: boolean;
  /** Retained for call-site compatibility; connected machines stay dot-free everywhere. */
  quiet?: boolean;
  className?: string;
  style?: CSSProperties;
}) {
  const state: MachineState | null =
    machine && machine.id !== LOCAL_ID ? machine.status?.state ?? "connecting" : null;
  const own = useMachines((s) => machine ? undefined : findMachine(s.items, LOCAL_ID)?.system);
  const system = machine ? machine.system : own;
  const offline = state === "disconnected" || state === "error";
  const connecting = state === "connecting";
  const activeRun = running && !offline && !connecting;
  const logo = system ? (
    <SystemLogo
      system={system}
      size={size}
      offline={offline}
      running={activeRun}
      className={connecting ? "opacity-55" : undefined}
    />
  ) : offline ? (
    <FallbackOfflineIcon name={machineIconName(machine)} size={size} fill={fill} />
  ) : null;

  return (
    <span
      className={cn("relative inline-flex shrink-0 items-center justify-center", className)}
      style={style}
      aria-hidden="true"
      data-machine-state={state ?? undefined}
      data-machine-offline={offline ? "" : undefined}
      data-machine-running={activeRun ? "" : undefined}
    >
      {logo ? (
        fill ? <FillIcon crop={false} size={size}>{logo}</FillIcon> : logo
      ) : (
        <Fading active={activeRun}>
          <SolarIcon
            name={machineIconName(machine)}
            size={size}
            fit={fill ? "fill" : undefined}
            className={connecting ? "opacity-55" : undefined}
          />
        </Fading>
      )}
      {connecting ? <ConnectingMark size={size} /> : null}
    </span>
  );
}

/** Down to about a third and back, in 1.5 s. */
const FADE = fade(45, (moment) => 0.675 + 0.325 * Math.cos(2 * Math.PI * moment));

/** Dims and lights what it holds while `active`: a running computer whose
 *  system is not known has no logo to move. */
function Fading({ active, children }: { active: boolean; children: ReactNode }) {
  const mark = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const target = mark.current;
    return active && target ? moveWhileSeen(target, () => [{ target, keyframes: FADE, steps: 45 }]) : undefined;
  }, [active]);
  return <span ref={mark} className="inline-flex">{children}</span>;
}

function FallbackOfflineIcon({ name, size, fill }: { name: SolarIconName; size: number; fill: boolean }) {
  const id = useId();
  const viewBox = fill ? solarFillViewBox(name) : (SOLAR_VIEWBOXES[name] ?? "0 0 24 24");
  const [vx, vy, vw, vh] = viewBox.split(" ").map(Number);
  const padX = vw * 0.1;
  const padY = vh * 0.1;
  const x1 = vx + padX;
  const y1 = vy + padY;
  const x2 = vx + vw - padX;
  const y2 = vy + vh - padY;
  const cutWidth = vw * (3.8 / 24);
  const slashWidth = vw * (1.8 / 24);
  return (
    <svg
      viewBox={viewBox}
      width={size}
      height={size}
      fill="currentColor"
      aria-hidden="true"
      className="block overflow-visible"
    >
      <defs>
        <mask id={`${id}-off`} maskUnits="userSpaceOnUse" x={vx - padX} y={vy - padY} width={vw + padX * 2} height={vh + padY * 2}>
          <rect x={vx - padX} y={vy - padY} width={vw + padX * 2} height={vh + padY * 2} fill="white" />
          <line x1={x1} y1={y1} x2={x2} y2={y2} stroke="black" strokeWidth={cutWidth} strokeLinecap="round" />
        </mask>
      </defs>
      <g mask={`url(#${id}-off)`} opacity="0.42" dangerouslySetInnerHTML={{ __html: SOLAR_BODIES[name] }} />
      <line x1={x1} y1={y1} x2={x2} y2={y2} stroke="currentColor" strokeWidth={slashWidth} strokeLinecap="round" opacity="0.82" />
    </svg>
  );
}

function ConnectingMark({ size }: { size: number }) {
  const ring = size >= 18 ? "size-[9px]" : "size-[7px]";
  return (
    <span className="pointer-events-none absolute -bottom-[2px] -right-[2px] inline-flex items-center justify-center rounded-full bg-[var(--machine-badge-bg,var(--bg-input))] p-[1px]">
      <Spinner variant="ring" className={cn("block text-text-muted", ring)} />
    </span>
  );
}

/** The machine's name as people read it: "This computer" for this one. */
export function useMachineName(): (machine: MachineInfo | null | undefined, fallback?: string) => string {
  const { text } = useTranslation();
  return (machine, fallback = "") =>
    !machine ? fallback : machine.id === LOCAL_ID ? text("This computer", "这台电脑") : machine.name;
}
