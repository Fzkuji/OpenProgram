/**
 * How the paired devices stand on the Devices page: one line per device.
 *
 * A device that says who it is (``member``, and a computer its ``profile``) is
 * one line, however many credentials it holds. A computer this one also opens (a machine whose
 * ``host_id`` is that id, or that the list of my devices knows to be it) has no line of its own: its machine's line stands for
 * both ways. A browser has no permanent id, so browsers stand apart and those
 * of the same name share a line. Every other device keeps its own line: two
 * devices are never taken for one because of their names.
 */
import type { MachineInfo } from "@/lib/machines/store";
import type { MyDevice } from "@/lib/my-devices/store";
import type { PairedDevice } from "./device-requests";

/** The credentials one line stands for, the last used first; never empty. */
export type PairedLine = PairedDevice[];

export interface PairedLines {
  /** By machine id: what lets that computer open this one. */
  machines: Map<string, PairedLine>;
  devices: PairedLine[];
  browsers: PairedLine[];
}

function grouped(devices: readonly PairedDevice[], key: (device: PairedDevice) => string): PairedLine[] {
  const lines = new Map<string, PairedLine>();
  for (const device of devices) lines.set(key(device), [...(lines.get(key(device)) ?? []), device]);
  return [...lines.values()].map((line) => line.sort((a, b) => b.last_used_at - a.last_used_at));
}

export function pairedLines(
  devices: readonly PairedDevice[], machines: readonly MachineInfo[], known: readonly MyDevice[] = [],
): PairedLines {
  const browsers = devices.filter((device) => device.kind === "browser");
  const lines = grouped(
    devices.filter((device) => device.kind !== "browser"),
    (device) => (device.member ? `member:${device.member}:${device.profile ?? ""}` : `row:${device.id}`),
  );
  const both = new Map<string, PairedLine>();
  for (const machine of machines) {
    const rows = known.find((device) => device.machine_id === machine.id)?.row_ids ?? [];
    const line = lines.find((held) => held.some((device) => rows.includes(device.id))) ?? (machine.host_id
      ? lines.find(([device]) => device.member === machine.host_id && (device.profile ?? "") === (machine.host_profile ?? ""))
      : undefined);
    if (line) both.set(machine.id, line);
  }
  const shown = new Set(both.values());
  return {
    machines: both,
    devices: lines.filter((line) => !shown.has(line)),
    browsers: grouped(browsers, (device) => device.label),
  };
}
