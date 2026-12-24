"use client";

import { useEffect, useState } from "react";
import { Pin } from "lucide-react";

import { HoverTip } from "@/components/ui/tooltip";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import styles from "./tab-strip.module.css";

/** Keeps this window above the other windows until it is pressed again;
 *  the App keeps the pin across a restart. Shown where the desktop App offers it (Windows). */
export function WindowPin() {
  const { text } = useTranslation();
  const pinWindow = useDesktopBridge()?.pinWindow;
  const [pinned, setPinned] = useState(false);
  useEffect(() => {
    // The window keeps its pin when the page in it is loaded again.
    void pinWindow?.().then(setPinned).catch(() => {});
  }, [pinWindow]);
  if (!pinWindow) return null;
  const label = pinned
    ? text("Stop keeping this window on top", "取消窗口置顶")
    : text("Keep this window on top", "窗口置顶");
  return (
    <HoverTip label={label} side="bottom">
      <button
        type="button"
        className={styles.menuBtn}
        data-window-pin=""
        aria-label={text("Keep this window on top", "窗口置顶")}
        aria-pressed={pinned}
        onClick={() => { void pinWindow(!pinned).then(setPinned).catch(() => {}); }}
      >
        <Pin size={16} />
      </button>
    </HoverTip>
  );
}
