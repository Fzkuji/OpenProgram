import type { MachineSystem } from "@/lib/machines/store";

/** The mark of the system a computer runs, in the text's colour like every icon. */
const MARKS: Record<MachineSystem, string> = {
  windows: "M1 1h10v10H1zM13 1h10v10H13zM1 13h10v10H1zM13 13h10v10H13z",
  macos: "M12.152 6.896c-.948 0-2.415-1.078-3.96-1.04-2.04.027-3.91 1.183-4.961 3.014-2.117 3.675-.546 9.103 1.519 12.09 1.013 1.454 2.208 3.09 3.792 3.039 1.52-.065 2.09-.987 3.935-.987 1.831 0 2.35.987 3.96.948 1.637-.026 2.676-1.48 3.676-2.948 1.156-1.688 1.636-3.325 1.662-3.415-.039-.013-3.182-1.221-3.22-4.857-.026-3.04 2.48-4.494 2.597-4.559-1.429-2.09-3.623-2.324-4.39-2.376-2-.156-3.675 1.09-4.61 1.09zM15.53 3.83c.843-1.012 1.4-2.427 1.245-3.83-1.207.052-2.662.805-3.532 1.818-.78.896-1.454 2.338-1.273 3.714 1.338.104 2.715-.688 3.559-1.701",
  // A penguin: head and back, the white belly and face left open, two feet.
  linux: "M12 .6c-2.9 0-4.6 2.1-4.6 5 0 1.4.2 2.4-.1 3.5-.4 1.5-1.8 2.9-2.7 4.9-.8 1.7-.9 3.2-.6 4.4-.9.6-2 1.2-2 2.2 0 1.6 2.9 1.5 4.7 2.4.9.4 1.8.4 2.4-.3.9.2 1.9.3 2.9.3s2-.1 2.9-.3c.6.7 1.5.7 2.4.3 1.8-.9 4.700-.8 4.700-2.400 0-1-1.100-1.600-2-2.200.3-1.200.2-2.700-.6-4.400-.9-2-2.300-3.400-2.700-4.900-.3-1.100-.1-2.100-.1-3.500 0-2.900-1.700-5-4.600-5zM10.100 4.700c.7 0 1.200.7 1.200 1.600h1.400c0-.9.5-1.600 1.200-1.600s1.200.7 1.200 1.600c0 .5-.1.9-.4 1.200L12 9.200 9.300 7.500c-.3-.3-.4-.7-.4-1.200 0-.9.5-1.600 1.200-1.600zM9.300 9.400 12 11l2.700-1.600c.5 1.800 2.500 4.200 2.500 7 0 1-.2 1.900-.6 2.700-.3.6-.5 1.200-.5 1.800-1.200.5-2.600.7-4.100.7s-2.900-.2-4.100-.7c0-.6-.2-1.200-.5-1.800-.4-.8-.6-1.700-.6-2.700 0-2.800 2-5.200 2.500-7z",
};

/** How much of its box each fills, to look as large as the icons beside it:
 *  four full panes read larger than an apple, which is narrow. */
const FILLS: Record<MachineSystem, number> = { windows: 0.8, macos: 1, linux: 0.94 };

export function SystemLogo({ system, size = 16, className }: { system: MachineSystem; size?: number; className?: string }) {
  // The same whole pixels left on each side: on half a pixel its edges blur.
  const drawn = size - 2 * Math.round(size * (1 - FILLS[system]) / 2);
  return (
    <span className={className} data-machine-system={system}
      style={{ display: "inline-flex", width: size, height: size, alignItems: "center", justifyContent: "center" }}>
      <svg viewBox="0 0 24 24" width={drawn} height={drawn} fill="currentColor" fillRule="evenodd" aria-hidden="true">
        <path d={MARKS[system]} />
      </svg>
    </span>
  );
}
