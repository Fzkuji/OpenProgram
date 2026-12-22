"use client";

import { useEffect, useState } from "react";
import dynamic from "next/dynamic";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import {
  COMMAND_PALETTE_OPEN_EVENT,
  paletteOpensFrom,
} from "@/lib/command-palette";
import { registerShortcut } from "@/lib/keybindings/registry";

export { categoryShortcutKeys } from "./shortcut-hints";

const CommandPaletteDialog = dynamic(
  () => import("../command-palette").then((m) => m.CommandPaletteDialog),
  { ssr: false },
);

/**
 * Lightweight shortcut & click-event listener mounted immediately at shell
 * boot (independent of `startupSettled`) so Cmd/Ctrl+K and `#navSearch` work
 * from frame 0 while the heavy dialog bundle loads lazily on first open.
 */
export function CommandPalette() {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    // Capture, so a focused editor cannot swallow the shortcut first.
    const offKey = registerShortcut("app.commandPalette", (event) => {
      if (!paletteOpensFrom(event.target)) return false;
      setOpen((value) => !value);
      return true;
    }, { capture: true });
    // A focused native web tab never delivers the key here; the desktop shell
    // forwards it instead.
    const offWebTab = desktopBridge()?.webTab.onCommand?.((command) => {
      if (command.command === "palette") {
        setOpen((value) => !value);
      }
    });
    const onOpenEvent = () => setOpen(true);
    window.addEventListener(COMMAND_PALETTE_OPEN_EVENT, onOpenEvent);
    return () => {
      offKey();
      offWebTab?.();
      window.removeEventListener(COMMAND_PALETTE_OPEN_EVENT, onOpenEvent);
    };
  }, []);

  if (!open) return null;
  return <CommandPaletteDialog onClose={() => setOpen(false)} />;
}
